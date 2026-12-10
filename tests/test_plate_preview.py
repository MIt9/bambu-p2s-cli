"""STL previews and exported 3MFs use identical explicit plate placement."""

import io
import math
import os
from pathlib import Path
import xml.etree.ElementTree as ET
import zipfile

from PIL import Image
import pytest

from bambu_mcp import plate_preview as preview
from tests.test_analysis import _make_box_triangles, _write_ascii_stl, _write_binary_stl


@pytest.fixture
def box(tmp_path):
    path = tmp_path / "box.stl"
    _write_binary_stl(path, _make_box_triangles(-30, -10, 10, 40, -5, 35))
    return path


def test_center_and_on_bed(box):
    mesh = preview.prepare_plate_mesh(box)
    assert mesh.size == (20, 30, 40)
    assert mesh.offsets == [(118, 113, 0)]
    assert [min(v[a] for t in mesh.triangles for v in t) for a in range(3)] == [0, 0, 0]
    assert [max(v[a] for t in mesh.triangles for v in t) for a in range(3)] == [20, 30, 40]


def test_transform_changes_dimensions(box):
    mesh = preview.prepare_plate_mesh(box, transform={"rotate_x": 90, "scale": 2})
    assert mesh.size == pytest.approx((40, 80, 60))


@pytest.mark.parametrize("copies", [1, 2, 4])
def test_copy_layout_stays_inside_plate(box, copies):
    mesh = preview.prepare_plate_mesh(box, transform={"copies": copies})
    assert len(mesh.offsets) == copies
    for offset in mesh.offsets:
        assert offset[0] >= preview.BED_MARGIN
        assert offset[1] >= preview.BED_MARGIN
        assert offset[0] + mesh.size[0] <= preview.BED_SIZE - preview.BED_MARGIN
        assert offset[1] + mesh.size[1] <= preview.BED_SIZE - preview.BED_MARGIN
    for index, first in enumerate(mesh.offsets):
        for second in mesh.offsets[index + 1:]:
            assert (abs(first[0] - second[0]) >= mesh.size[0] + preview.COPY_GAP
                    or abs(first[1] - second[1]) >= mesh.size[1] + preview.COPY_GAP)


def test_layout_chooses_fitting_direction(tmp_path):
    path = tmp_path / "wide.stl"
    _write_binary_stl(path, _make_box_triangles(0, 200, 0, 20, 0, 10))
    mesh = preview.prepare_plate_mesh(path, transform={"copies": 2})
    assert mesh.offsets[0][0] == mesh.offsets[1][0]
    assert mesh.offsets[0][1] != mesh.offsets[1][1]


def test_png_and_exported_placements_match(box, tmp_path):
    output = tmp_path / "placed.3mf"
    transform = {"rotate_y": 90, "copies": 4}
    mesh = preview.prepare_plate_mesh(box, transform=transform)
    png = preview.prepare_plate(box, output, color="#fe1010", transform=transform)
    assert png.startswith(b"\x89PNG\r\n\x1a\n")
    image = Image.open(io.BytesIO(png))
    assert image.size == (1200, 600)
    assert any(r > 150 and r > 2 * g and r > 2 * b for r, g, b, *_ in image.get_flattened_data())
    with zipfile.ZipFile(output) as archive:
        assert "[Content_Types].xml" in archive.namelist()
        assert "_rels/.rels" in archive.namelist()
        model_bytes = archive.read("3D/3dmodel.model")
        assert b"<model " in model_bytes
        assert b"ns0:" not in model_bytes
        model = ET.fromstring(model_bytes)
    ns = {"m": preview._MODEL_NS}
    vertices = [(float(e.attrib["x"]), float(e.attrib["y"]), float(e.attrib["z"]))
                for e in model.findall(".//m:vertex", ns)]
    assert all(v in {vertex for triangle in mesh.triangles for vertex in triangle}
               or any(all(math.isclose(v[i], vertex[i], abs_tol=1e-9) for i in range(3))
                      for triangle in mesh.triangles for vertex in triangle) for v in vertices)
    items = model.findall("m:build/m:item", ns)
    assert len(items) == 4
    for item, expected in zip(items, mesh.offsets):
        assert list(map(float, item.attrib["transform"].split()[-3:])) == pytest.approx(expected)
    assert model.find(".//m:base", ns).attrib["displaycolor"] == "#FE1010FF"


@pytest.mark.parametrize("transform", [{"scale": float("nan")}, {"rotate_x": float("inf")},
                                      {"copies": True}, {"copies": 3}, {"scale": 0},
                                      {"orient": True}, {"position": [0, 0]}, {"arrange": "yes"}])
def test_invalid_transform_rejected(box, transform):
    with pytest.raises(ValueError):
        preview.prepare_plate_mesh(box, transform=transform)


def test_nonfinite_geometry_rejected(tmp_path):
    path = tmp_path / "nan.stl"
    triangles = _make_box_triangles(0, 20, 0, 20, 0, 20)
    triangles[0] = ((float("nan"), 0, 0), (20, 20, 0), (20, 0, 0))
    _write_binary_stl(path, triangles)
    with pytest.raises(ValueError, match="non-finite"):
        preview.load_preview_triangles(path)


@pytest.mark.parametrize("dimensions", [(300, 10, 10), (10, 10, 300), (0, 10, 10)])
def test_oversize_and_flat_geometry_rejected(tmp_path, dimensions):
    path = tmp_path / "bad.stl"
    _write_ascii_stl(path, _make_box_triangles(0, dimensions[0], 0, dimensions[1], 0, dimensions[2]))
    with pytest.raises(ValueError):
        preview.prepare_plate_mesh(path)


def test_complexity_checked_before_loading(box, monkeypatch):
    monkeypatch.setattr(preview, "MAX_TRIANGLES", 1)
    monkeypatch.setattr(preview, "load_triangles", lambda *a, **kw: pytest.fail("mesh loaded before budget check"))
    with pytest.raises(ValueError, match="triangle limit"):
        preview.load_preview_triangles(box)


def test_byte_limit_checked_before_loading(box, monkeypatch):
    monkeypatch.setattr(preview, "MAX_FILE_BYTES", 1)
    monkeypatch.setattr(preview, "load_triangles", lambda *a, **kw: pytest.fail("mesh loaded before budget check"))
    with pytest.raises(ValueError, match="MiB limit"):
        preview.load_preview_triangles(box)


def test_collinear_triangles_rejected(tmp_path):
    path = tmp_path / "line.stl"
    _write_binary_stl(path, [((0, 0, 0), (1, 1, 1), (2, 2, 2))])
    with pytest.raises(ValueError, match="degenerate"):
        preview.load_preview_triangles(path)


def test_ascii_facet_growth_rejected_before_parser(tmp_path, monkeypatch):
    path = tmp_path / "bad.stl"
    path.write_text("solid m\nfacet normal 0 0 1\n" + "vertex 0 0 0\n" * 4 + "endfacet\nendsolid m\n")
    monkeypatch.setattr(preview, "load_triangles", lambda *a, **kw: pytest.fail("mesh loaded before structural check"))
    with pytest.raises(ValueError, match="three vertices"):
        preview.load_preview_triangles(path)


@pytest.mark.parametrize("color", ["red", "#ff0000ff", "#xyzxyz", None])
def test_invalid_color_rejected(box, color):
    with pytest.raises(ValueError, match="RRGGBB"):
        preview.render_plate_preview(box, color=color)


@pytest.mark.skipif(os.environ.get("BAMBU_TEST_STUDIO") != "1", reason="Opt-in local Studio integration")
def test_integration_studio_preserves_plate_placement(box, tmp_path):
    """Real local slice only; no AMS queries, Telegram, uploads or printer commands."""
    from bambu_mcp import server
    from bambu_mcp.gcode_preview import parse_gcode

    if not server.get_studio_bin().is_file():
        pytest.skip("Modified Studio binary unavailable")
    transform = {"copies": 2, "rotate_x": 90}
    mesh = preview.prepare_plate_mesh(box, transform=transform)
    plate = tmp_path / "placed.3mf"
    preview.prepare_plate(box, plate, color="#161616", transform=transform)
    result = server.slice_model(
        [str(plate)], machine="Bambu Lab P2S 0.4 nozzle", process="0.20mm Standard @BBL P2S",
        filaments=["Generic PETG @BBL P2S"], filament_colors=["#161616"],
        transform={"arrange": False, "orient": False}, name="placement-integration",
    )
    assert len(result["gcode_files"]) == 1
    segments, _ = parse_gcode(result["gcode_files"][0])
    model_points = [point for segment in segments["model"] for point in segment]
    assert model_points
    for axis in (0, 1):
        expected_min = min(offset[axis] for offset in mesh.offsets)
        expected_max = max(offset[axis] + mesh.size[axis] for offset in mesh.offsets)
        assert min(p[axis] for p in model_points) == pytest.approx(expected_min, abs=0.5)
        assert max(p[axis] for p in model_points) == pytest.approx(expected_max, abs=0.5)
