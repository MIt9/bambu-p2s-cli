import os
from pathlib import Path
import re
import xml.etree.ElementTree as ET
import zipfile

import pytest

from bambu_mcp.multi_plate import place_objects, prepare_multi_plate
from tests.test_analysis import _make_box_triangles, _write_binary_stl


@pytest.fixture
def specs(tmp_path):
    result = []
    for i, (w, d, h) in enumerate(((10, 12, 8), (15, 8, 10))):
        path = tmp_path / f"model{i}.stl"
        _write_binary_stl(path, _make_box_triangles(0, w, 0, d, 0, h))
        result.append({"path": path, "color": ("#FF0000", "#FFFFFF")[i], "filament": i+1,
                       "copies": 2, "name": path.name})
    return result


def test_different_models_and_copies_have_no_intersections(specs):
    parts = place_objects(specs)
    boxes = [(x, y, part.mesh.size[0], part.mesh.size[1]) for part in parts for x, y, _ in part.mesh.offsets]
    assert len(boxes) == 4
    for i, (x, y, w, h) in enumerate(boxes):
        assert 5 <= x <= 251-w and 5 <= y <= 251-h
        for x2, y2, w2, h2 in boxes[i+1:]:
            assert x+w+9.99 <= x2 or x2+w2+9.99 <= x or y+h+9.99 <= y2 or y2+h2+9.99 <= y


def test_duplicate_colors_still_have_explicit_different_extruders(specs, tmp_path):
    specs[1]["color"] = specs[0]["color"]
    plate = tmp_path / "plate.3mf"
    image = prepare_multi_plate(specs, plate)
    assert image.startswith(b"\x89PNG")
    with zipfile.ZipFile(plate) as archive:
        config = ET.fromstring(archive.read("Metadata/model_settings.config"))
        assert [obj.find("metadata[@key='extruder']").get("value") for obj in config] == ["1", "2"]
        model = ET.fromstring(archive.read("3D/3dmodel.model"))
        ns = {"m": "http://schemas.microsoft.com/3dmanufacturing/core/2015/02"}
        assert len(model.findall("m:build/m:item", ns)) == 4


def test_total_instances_bounded(specs):
    for spec in specs:
        spec["copies"] = 4
    with pytest.raises(ValueError, match="16"):
        place_objects(specs * 3)


@pytest.mark.skipif(os.environ.get("BAMBU_TEST_STUDIO") != "1", reason="Opt-in real local slice")
def test_integration_multi_plate_preserves_both_extruders(specs, tmp_path):
    from bambu_mcp import server
    from bambu_mcp.gcode_preview import parse_gcode
    for spec in specs:
        spec["copies"] = 1
    # Matching visible colors must not collapse two independently assigned slots.
    for spec in specs:
        spec["color"] = "#FFFFFF"
    plate = tmp_path / "multi.3mf"
    prepare_multi_plate(specs, plate)
    result = server.slice_model([str(plate)], machine="Bambu Lab P2S 0.4 nozzle",
                                process="0.20mm Standard @BBL P2S",
                                filaments=["Bambu PLA Basic @BBL P2S"] * 2,
                                filament_colors=["#FFFFFF"] * 2,
                                transform={"arrange": False, "orient": False}, name="multi-test")
    assert len(result["gcode_files"]) == 1
    code = Path(result["gcode_files"][0]).read_text()
    assert re.search(r"^T0\b", code, re.M)
    assert re.search(r"^T1\b", code, re.M)
    # Purge tower is not model geometry. Compare the actual object paths to preview placement.
    filtered = tmp_path / "model-paths.gcode"
    filtered.write_text(re.sub(r"^; FEATURE:.*(?:prime tower|wipe tower).*$", "; FEATURE: Custom", code,
                               flags=re.I | re.M))
    segments, _ = parse_gcode(filtered)
    points = [point for segment in segments["model"] for point in segment]
    assert points
    boxes = [(offset[0], offset[1], part.mesh.size[0], part.mesh.size[1])
             for part in place_objects(specs) for offset in part.mesh.offsets]
    def inside(point, box):
        x, y, w, d = box
        return x-0.5 <= point[0] <= x+w+0.5 and y-0.5 <= point[1] <= y+d+0.5
    assert all(any(inside(point, box) for box in boxes) for point in points)
    assert all(any(inside(point, box) for point in points) for box in boxes)
    with zipfile.ZipFile(result["three_mf"]) as archive:
        settings = ET.fromstring(archive.read("Metadata/model_settings.config"))
        extruders = {e.get("value") for e in settings.findall("object/metadata[@key='extruder']")}
        assert extruders == {"1", "2"}
