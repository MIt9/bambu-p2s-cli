import pytest

from bambu_mcp.supervisor.print_workflow import (Draft, ModelEntry, PrintBackend,
                                                WorkflowError, selected_trays)
from tests.test_telegram_print_workflow import workflow, upload, receive, click, button, ready


@pytest.fixture
def multi(workflow):
    workflow.backend.trays[1]["material"] = "PETG"
    original = workflow.backend.slice
    def slice_model(draft):
        result = original(draft)
        result["slot_mapping"] = [{"slot": t["label"], "color": t["color"], "filament_id": t["filament_id"]}
                                  for t in selected_trays(draft)]
        return result
    workflow.backend.slice = slice_model
    return workflow


def add_second(ctx):
    upload(ctx, name="second.stl")
    ctx.executor.drain()


def test_sequential_uploads_add_to_same_plate(multi):
    receive(multi)
    draft = multi.flow._drafts[111]
    identity = draft.id
    add_second(multi)
    assert draft.id == identity
    assert len(draft.models) == 2
    assert [m.title for m in draft.models] == ["model.stl", "second.stl"]
    assert draft.active_model == 1
    assert draft.models[0].filename != draft.models[1].filename
    assert all((draft.directory / m.filename).is_file() for m in draft.models)


def test_album_uploads_are_bounded_and_queued(multi):
    for n in range(9):
        upload(multi, name=f"model-{n}.stl")
    assert not multi.downloads
    multi.executor.drain()
    draft = multi.flow._drafts[111]
    assert len(draft.models) == 8
    assert len(multi.downloads) == 8
    assert draft.state == "options"
    assert not draft.pending_documents


def test_each_model_keeps_its_own_slot_copies_and_orientation(multi):
    receive(multi)
    click(multi, button(multi, "copies", "2"))
    multi.executor.drain()
    click(multi, button(multi, "orientation", "original"))
    multi.executor.drain()
    add_second(multi)
    click(multi, button(multi, "slot", "1"))
    multi.executor.drain()
    click(multi, button(multi, "model", "0"))
    multi.executor.drain()
    draft = multi.flow._drafts[111]
    assert draft.tray["label"] == "A1" and draft.copies == 2 and draft.orientation == "original"
    assert draft.models[1].tray["label"] == "A4"
    assert draft.models[1].copies == 1


def test_adding_model_invalidates_ready_confirmation(multi):
    ready(multi)
    draft = multi.flow._drafts[111]
    old_start = button(multi, "start")
    upload(multi, name="second.stl")
    assert not draft.result and not draft.digest
    click(multi, old_start)
    multi.executor.drain()
    assert len(draft.models) == 2 and draft.state == "options"
    assert not any(call[0] == "start" for call in multi.backend.calls)


def test_removing_selected_model_invalidates_old_buttons(multi):
    receive(multi)
    add_second(multi)
    stale = button(multi, "preview")
    click(multi, button(multi, "remove"))
    multi.executor.drain()
    draft = multi.flow._drafts[111]
    assert len(draft.models) == 1 and draft.active_model == 0
    click(multi, stale)
    assert not multi.executor.tasks


def test_copy_count_limit_across_models(multi):
    for n in range(5):
        upload(multi, name=f"model-{n}.stl")
    multi.executor.drain()
    for i in range(4):
        click(multi, button(multi, "model", str(i)))
        multi.executor.drain()
        click(multi, button(multi, "copies", "4"))
        multi.executor.drain()
    draft = multi.flow._drafts[111]
    # The fourth increase would make 17 instances, so it is refused.
    assert sum(m.copies for m in draft.models) == 14


def test_changed_non_active_slot_blocks_start(multi):
    receive(multi)
    add_second(multi)
    click(multi, button(multi, "slot", "1"))
    multi.executor.drain()
    click(multi, button(multi, "preview"))
    multi.executor.drain()
    click(multi, button(multi, "slice"))
    multi.executor.drain()
    assert multi.flow._drafts[111].state == "ready"
    multi.backend.trays[0]["color"] = "#123456"
    click(multi, button(multi, "start"))
    multi.executor.drain()
    assert multi.flow._drafts[111].state == "failed"
    assert not any(call[0] == "start" for call in multi.backend.calls)


def test_mixed_materials_require_correction_and_can_be_edited(workflow):
    receive(workflow)
    add_second(workflow)
    click(workflow, button(workflow, "slot", "1"))
    workflow.executor.drain()
    click(workflow, button(workflow, "preview"))
    workflow.executor.drain()
    assert workflow.flow._drafts[111].state == "failed"
    assert "один тип матеріалу" in workflow.messages[-1]["text"]
    click(workflow, button(workflow, "edit"))
    workflow.executor.drain()
    assert workflow.flow._drafts[111].state == "options"


def test_last_remaining_model_uses_its_actual_source(tmp_path, monkeypatch):
    from bambu_mcp import orientation
    draft = Draft("test", 0, tmp_path, "old.stl", tray={"label": "A4", "material": "PLA", "color": "#FFFFFF"})
    draft.models = [ModelEntry("remaining", "second.stl", "model-second.stl", draft.tray)]
    observed = []
    monkeypatch.setattr(orientation, "choose_orientation", lambda model, *_a, **_kw: observed.append(model))
    PrintBackend().prepare(draft)
    assert observed == [tmp_path / "model-second.stl"]


def test_conflicting_snapshots_of_same_slot_are_not_silently_deduplicated(tmp_path):
    first = {"label": "A1", "material": "PLA", "color": "#FFFFFF"}
    changed = {"label": "A1", "material": "PLA", "color": "#FF0000"}
    draft = Draft("test", 111, tmp_path, "plate")
    draft.models = [ModelEntry("a", "a.stl", "a.stl", first), ModelEntry("b", "b.stl", "b.stl", changed)]
    with pytest.raises(WorkflowError, match="між додаванням"):
        selected_trays(draft)


def test_backend_multimodel_export_preserves_copies_and_filament_ids(tmp_path):
    import xml.etree.ElementTree as ET
    import zipfile
    from tests.test_analysis import _make_box_triangles, _write_binary_stl
    tray1 = {"label": "A1", "material": "PLA", "color": "#FFFFFF"}
    tray2 = {"label": "A4", "material": "PLA", "color": "#FFFFFF"}
    _write_binary_stl(tmp_path / "input.stl", _make_box_triangles(0, 10, 0, 12, 0, 8))
    _write_binary_stl(tmp_path / "second.stl", _make_box_triangles(0, 15, 0, 8, 0, 10))
    draft = Draft("test", 0, tmp_path, "plate", tray=tray1, orientation="original")
    draft.models = [ModelEntry("first", "first.stl", "input.stl", tray1, copies=2, orientation="original"),
                    ModelEntry("second", "second.stl", "second.stl", tray2, orientation="original")]
    image, overrides, _ = PrintBackend().prepare(draft)
    assert image.startswith(b"\x89PNG")
    with zipfile.ZipFile(tmp_path / "plate.3mf") as archive:
        root = ET.fromstring(archive.read("Metadata/model_settings.config"))
        assert [e.get("value") for e in root.findall("object/metadata[@key='extruder']")] == ["1", "2"]
        model = ET.fromstring(archive.read("3D/3dmodel.model"))
        ns = {"m": "http://schemas.microsoft.com/3dmanufacturing/core/2015/02"}
        assert len(model.findall("m:build/m:item", ns)) == 3
