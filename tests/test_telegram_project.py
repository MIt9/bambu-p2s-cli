from pathlib import Path
from types import SimpleNamespace
import zipfile

import pytest

from bambu_mcp.supervisor.print_workflow import PrintBackend, selected_trays
from tests.test_project_3mf import painted
from tests.test_telegram_print_workflow import workflow, upload, click, button


@pytest.fixture
def project(workflow, painted):
    workflow.backend.trays[0]["material"] = "PLA"
    workflow.bot.download_document = lambda *_: painted.read_bytes()
    upload(workflow, name="painted.3mf", size=painted.stat().st_size)
    workflow.executor.drain()
    return workflow


def test_imported_palette_is_editable_but_structure_is_fixed(project):
    draft = project.flow._drafts[111]
    assert draft.mode == "project" and len(draft.models) == 2
    assert draft.project_palette == ["#FF0000", "#FFFFFF"]
    for action, value in (("remove", ""), ("mode", "assembly"), ("copies", "2"), ("orientation", "auto")):
        project.flow.handle_callback(111, button(project, action, value))
        assert not project.executor.tasks
    assert len(draft.models) == 2 and draft.mode == "project"


def test_same_physical_slot_does_not_collapse_painted_palette_indices(project):
    click(project, button(project, "slot", "1"))
    project.executor.drain()
    click(project, button(project, "model", "1"))
    project.executor.drain()
    click(project, button(project, "slot", "1"))
    project.executor.drain()
    assert [t["label"] for t in selected_trays(project.flow._drafts[111])] == ["A4", "A4"]


def test_project_cannot_be_accidentally_extended_with_stl(project):
    draft = project.flow._drafts[111]
    upload(project, name="extra.stl")
    assert not project.executor.tasks
    assert project.flow._drafts[111] is draft
    assert len(draft.models) == 2
    assert "/cancel" in project.messages[-1]["text"]


def test_backend_slices_only_sanitized_geometry_and_preserves_palette_order(project, monkeypatch):
    from bambu_mcp import server
    draft = project.flow._drafts[111]
    calls = []
    def slice_model(**kwargs):
        calls.append(kwargs)
        with zipfile.ZipFile(kwargs["model_paths"][0]) as archive:
            assert "Metadata/plate_1.gcode" not in archive.namelist()
            assert "Metadata/project_settings.config" not in archive.namelist()
        return {"job_dir": "fake-job"}
    monkeypatch.setattr(server, "slice_model", slice_model)
    monkeypatch.setattr(server, "get_plate_preview", lambda _: SimpleNamespace(data=b"native-painted-preview"))
    image, _, notice = PrintBackend().prepare(draft)
    assert image == b"native-painted-preview"
    assert calls[0]["slots"] == ["A1", "A4"]
    assert calls[0]["transform"] == {"orient": False, "arrange": False}
    assert Path(calls[0]["model_paths"][0]).name == "plate.3mf"
    assert "розфарбовування" in notice
