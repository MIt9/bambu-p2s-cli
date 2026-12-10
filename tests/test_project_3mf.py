import json
import os
from pathlib import Path
import xml.etree.ElementTree as ET
import zipfile

import pytest

from bambu_mcp.multi_plate import prepare_multi_plate
from bambu_mcp.project_3mf import read_project, prepare_project, paint_states, transform
from tests.test_analysis import _make_box_triangles, _write_binary_stl

NS = {"m": "http://schemas.microsoft.com/3dmanufacturing/core/2015/02"}


def rewrite(path, change):
    with zipfile.ZipFile(path) as archive:
        files = {n: archive.read(n) for n in archive.namelist()}
    change(files)
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, data in files.items():
            archive.writestr(name, data)


@pytest.fixture
def painted(tmp_path):
    stl = tmp_path / "box.stl"
    _write_binary_stl(stl, _make_box_triangles(0, 12, 0, 12, 0, 8))
    path = tmp_path / "painted.3mf"
    prepare_multi_plate([{"path": stl, "name": "painted", "color": "#FF0000", "filament": 1}], path)
    def paint(files):
        root = ET.fromstring(files["3D/3dmodel.model"])
        for e in root.iter():
            e.tag = e.tag.rsplit("}", 1)[-1]
        root.set("xmlns", NS["m"])
        for i, triangle in enumerate(root.findall("resources/object/mesh/triangles/triangle")):
            triangle.set("paint_color", "4" if i % 2 else "8")
        files["3D/3dmodel.model"] = ET.tostring(root)
        files["Metadata/project_settings.config"] = json.dumps({"filament_colour": ["#FF0000", "#FFFFFF"],
                                                                "machine_start_gcode": "UNTRUSTED_CUSTOM_GCODE"}).encode()
        files["Metadata/plate_1.gcode"] = b"UNTRUSTED_EMBEDDED_GCODE"
    rewrite(path, paint)
    return path


def test_paint_parser_validates_indices_and_tree():
    assert paint_states("4") == {1}
    assert paint_states("8") == {2}
    assert paint_states("0C") == {3}
    for invalid in ("c", "F", "C", "44", "4<script>"):
        with pytest.raises(ValueError):
            paint_states(invalid)


def test_mirrored_transform_rejected_instead_of_changing_paint_winding():
    with pytest.raises(ValueError, match="Дзеркальні"):
        transform("-1 0 0 0 1 0 0 0 1 0 0 0")


def test_sanitizer_preserves_paint_and_removes_executable_settings(painted, tmp_path):
    project = read_project(painted)
    assert project.palette == ["#FF0000", "#FFFFFF"]
    assert set(project.leaves[0]["paints"]) == {"4", "8"}
    output = tmp_path / "safe.3mf"
    triangles = prepare_project(project, output, ["#000000", "#FFFFFF"])
    assert len(triangles) == 12
    with zipfile.ZipFile(output) as archive:
        assert "Metadata/project_settings.config" not in archive.namelist()
        assert "Metadata/plate_1.gcode" not in archive.namelist()
        model = ET.fromstring(archive.read("3D/3dmodel.model"))
        assert {t.get("paint_color") for t in model.findall("m:resources/m:object/m:mesh/m:triangles/m:triangle", NS)} == {"4", "8"}
        assert len(model.findall("m:build/m:item", NS)) == 1
        assert min(v[0] for t in triangles for v in t) == 122


def test_multiple_plates_rejected(painted):
    def change(files):
        config = ET.fromstring(files["Metadata/model_settings.config"])
        ET.SubElement(config, "plate")
        ET.SubElement(config, "plate")
        files["Metadata/model_settings.config"] = ET.tostring(config)
    rewrite(painted, change)
    with pytest.raises(ValueError, match="кілька пластин"):
        read_project(painted)


def test_component_cycle_rejected(painted):
    def change(files):
        files["3D/3dmodel.model"] = (f'<model xmlns="{NS["m"]}"><resources><object id="1"><components>'
                                     '<component objectid="1"/></components></object></resources><build><item objectid="1"/></build></model>').encode()
    rewrite(painted, change)
    with pytest.raises(ValueError, match="Цикл"):
        read_project(painted)


def test_external_production_component_preserves_transform(painted):
    def change(files):
        source = ET.fromstring(files["3D/3dmodel.model"])
        for e in source.iter():
            e.tag = e.tag.rsplit("}", 1)[-1]
        source.set("xmlns", NS["m"])
        source.remove(source.find("build"))
        files["3D/Objects/part.model"] = ET.tostring(source)
        files["3D/3dmodel.model"] = (f'<model xmlns="{NS["m"]}" xmlns:p="http://schemas.microsoft.com/3dmanufacturing/production/2015/06">'
                                    '<resources><object id="2"><components><component objectid="1" p:path="/3D/Objects/part.model" '
                                    'transform="1 0 0 0 1 0 0 0 1 5 6 7"/></components></object></resources>'
                                    '<build><item objectid="2" transform="1 0 0 0 1 0 0 0 1 10 20 30"/></build></model>').encode()
        files.pop("Metadata/model_settings.config")
    rewrite(painted, change)
    project = read_project(painted)
    assert project.leaves[0]["triangles"][0][0] == (15, 26, 37)
    assert set(project.leaves[0]["paints"]) == {"4", "8"}


def test_entity_declaration_rejected(painted):
    rewrite(painted, lambda files: files.update({"3D/3dmodel.model": b'<!DOCTYPE model [<!ENTITY x "text">]><model/>'}))
    with pytest.raises(ValueError, match="XML declarations"):
        read_project(painted)


def test_out_of_palette_paint_is_rejected(painted):
    def change(files):
        files["3D/3dmodel.model"] = files["3D/3dmodel.model"].replace(b'paint_color="8"', b'paint_color="0C"')
    rewrite(painted, change)
    with pytest.raises(ValueError, match="палітрі"):
        read_project(painted)


def test_control_characters_in_object_names_do_not_reach_slicer_metadata(painted, tmp_path):
    def change(files):
        config = ET.fromstring(files["Metadata/model_settings.config"])
        config.find("object/metadata[@key='name']").set("value", "name\nG1 X100")
        files["Metadata/model_settings.config"] = ET.tostring(config)
    rewrite(painted, change)
    output = tmp_path / "safe-names.3mf"
    prepare_project(read_project(painted), output, ["#FF0000", "#FFFFFF"])
    with zipfile.ZipFile(output) as archive:
        config = ET.fromstring(archive.read("Metadata/model_settings.config"))
        assert all("\n" not in m.get("value", "") for m in config.findall(".//metadata[@key='name']"))


@pytest.mark.skipif(os.environ.get("BAMBU_TEST_STUDIO") != "1", reason="Real local Studio")
def test_integration_facet_paint_survives_sanitization_and_reslicing(painted, tmp_path):
    from bambu_mcp import server
    output = tmp_path / "safe.3mf"
    prepare_project(read_project(painted), output, ["#FF0000", "#FFFFFF"])
    result = server.slice_model([str(output)], machine="Bambu Lab P2S 0.4 nozzle",
                                process="0.20mm Standard @BBL P2S", filaments=["Bambu PLA Basic @BBL P2S"]*2,
                                filament_colors=["#FF0000", "#FFFFFF"], transform={"arrange": False, "orient": False},
                                name="painted-test")
    with zipfile.ZipFile(result["three_mf"]) as archive:
        info = ET.fromstring(archive.read("Metadata/slice_info.config"))
        used = {f.get("id") for f in info.findall("plate/filament")
                if float(f.get("used_g", "0")) > 0 and f.get("used_for_object") == "true"}
        assert used == {"1", "2"}
        painted_faces = []
        for name in archive.namelist():
            if name.startswith("3D/") and name.endswith(".model"):
                model = ET.fromstring(archive.read(name))
                painted_faces += [t.get("paint_color") for t in model.iter() if t.tag.rsplit("}", 1)[-1] == "triangle" and t.get("paint_color")]
        assert {"4", "8"}.issubset(set(painted_faces))
    assert "UNTRUSTED" not in Path(result["gcode_files"][0]).read_text()
    # Re-import Studio's native exported structure, not just our synthetic input.
    native = read_project(Path(result["three_mf"]))
    roundtrip = tmp_path / "native-safe.3mf"
    prepare_project(native, roundtrip, ["#FF0000", "#FFFFFF"])
    again = server.slice_model([str(roundtrip)], machine="Bambu Lab P2S 0.4 nozzle",
                               process="0.20mm Standard @BBL P2S", filaments=["Bambu PLA Basic @BBL P2S"]*2,
                               filament_colors=["#FF0000", "#FFFFFF"], transform={"arrange": False, "orient": False},
                               name="native-paint-roundtrip")
    with zipfile.ZipFile(again["three_mf"]) as archive:
        info = ET.fromstring(archive.read("Metadata/slice_info.config"))
        assert {f.get("id") for f in info.findall("plate/filament")
                if float(f.get("used_g", "0")) > 0 and f.get("used_for_object") == "true"} == {"1", "2"}
