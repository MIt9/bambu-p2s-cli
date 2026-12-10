import os
from pathlib import Path
import re
import xml.etree.ElementTree as ET
import zipfile

import pytest

from bambu_mcp.supervisor.print_workflow import Draft, ModelEntry, PrintBackend
from tests.test_analysis import _make_box_triangles, _write_binary_stl
from tests.test_telegram_print_workflow import workflow, upload, click, button


@pytest.fixture
def assembly(tmp_path):
    first = {"label": "A1", "material": "PLA", "color": "#FF0000"}
    second = {"label": "A4", "material": "PLA", "color": "#FFFFFF"}
    _write_binary_stl(tmp_path / "input.stl", _make_box_triangles(-10, 10, 20, 40, 0, 2))
    _write_binary_stl(tmp_path / "accent.stl", _make_box_triangles(-5, 5, 25, 35, 2, 5))
    draft = Draft("assembly", 0, tmp_path, "assembly", tray=first, mode="assembly",
                  assembly_orientation="original", assembly_copies=2)
    draft.models = [ModelEntry("base", "base.stl", "input.stl", first),
                    ModelEntry("accent", "accent.stl", "accent.stl", second)]
    return draft


def test_assembly_is_one_object_with_relative_positions_and_group_copies(assembly):
    image, _, notice = PrintBackend().prepare(assembly)
    assert image.startswith(b"\x89PNG")
    assert "взаємні координати" in notice
    ns = {"m": "http://schemas.microsoft.com/3dmanufacturing/core/2015/02"}
    with zipfile.ZipFile(assembly.directory / "plate.3mf") as archive:
        model = ET.fromstring(archive.read("3D/3dmodel.model"))
        objects = model.findall("m:resources/m:object", ns)
        assert len(objects) == 3
        builds = model.findall("m:build/m:item", ns)
        assert len(builds) == 2 and {e.get("objectid") for e in builds} == {"3"}
        assert len(objects[2].findall("m:components/m:component", ns)) == 2
        accent = objects[1].findall("m:mesh/m:vertices/m:vertex", ns)
        assert min(float(v.get("x")) for v in accent) == 5
        assert min(float(v.get("y")) for v in accent) == 5
        assert min(float(v.get("z")) for v in accent) == 2
        config = ET.fromstring(archive.read("Metadata/model_settings.config"))
        assert [e.get("value") for e in config.findall("object/part/metadata[@key='extruder']")] == ["1", "2"]


def test_assembly_ui_changes_global_copies_not_individual_parts(workflow):
    for name in ("base.stl", "accent.stl"):
        upload(workflow, name=name)
    workflow.executor.drain()
    click(workflow, button(workflow, "mode", "assembly"))
    workflow.executor.drain()
    click(workflow, button(workflow, "copies", "2"))
    workflow.executor.drain()
    click(workflow, button(workflow, "orientation", "original"))
    workflow.executor.drain()
    draft = workflow.flow._drafts[111]
    assert draft.mode == "assembly" and draft.assembly_copies == 2
    assert draft.assembly_orientation == "original"
    assert [m.copies for m in draft.models] == [1, 1]


@pytest.mark.skipif(os.environ.get("BAMBU_TEST_STUDIO") != "1", reason="Real local Studio")
def test_integration_assembly_has_two_colored_volumes_and_one_object(assembly):
    from bambu_mcp import server
    assembly.assembly_copies = 1
    PrintBackend().prepare(assembly)
    result = server.slice_model([str(assembly.directory / "plate.3mf")], machine="Bambu Lab P2S 0.4 nozzle",
                                process="0.20mm Standard @BBL P2S", filaments=["Bambu PLA Basic @BBL P2S"]*2,
                                filament_colors=["#FF0000", "#FFFFFF"], transform={"arrange": False, "orient": False},
                                name="assembly-test")
    code = Path(result["gcode_files"][0]).read_text()
    assert re.search(r"^T1\b", code, re.M)
    with zipfile.ZipFile(result["three_mf"]) as archive:
        config = ET.fromstring(archive.read("Metadata/model_settings.config"))
        info = ET.fromstring(archive.read("Metadata/slice_info.config"))
        used = {f.get("id") for f in info.findall("plate/filament")
                if float(f.get("used_g", "0")) > 0 and f.get("used_for_object") == "true"}
        assert used == {"1", "2"}
        assert len(config.findall("object")) == 1
        assert len(config.findall("object/part")) == 2
        assert {e.get("value") for e in config.findall("object/part/metadata[@key='extruder']")} == {"1", "2"}
    from bambu_mcp.project_3mf import read_project
    imported = read_project(Path(result["three_mf"]))
    base, accent = imported.leaves
    assert min(v[2] for t in base["triangles"] for v in t) == pytest.approx(0)
    assert max(v[2] for t in base["triangles"] for v in t) == pytest.approx(2)
    assert min(v[2] for t in accent["triangles"] for v in t) == pytest.approx(2)
    assert max(v[2] for t in accent["triangles"] for v in t) == pytest.approx(5)
    assert [leaf["filament"] for leaf in imported.leaves] == [1, 2]
