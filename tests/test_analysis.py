"""Tests for pre-print printability analysis and settings recommendations."""

from __future__ import annotations

import math
from pathlib import Path
import struct
import zipfile
import pytest

from bambu_mcp import analysis, server


def _make_box_triangles(
    x0: float, x1: float, y0: float, y1: float, z0: float, z1: float
) -> list[tuple[tuple[float, float, float], tuple[float, float, float], tuple[float, float, float]]]:
    """Generate 12 CCW triangles for a box defined by min/max coordinates."""
    # Bottom (-Z)
    b1 = ((x0, y0, z0), (x1, y1, z0), (x1, y0, z0))
    b2 = ((x0, y0, z0), (x0, y1, z0), (x1, y1, z0))
    # Top (+Z)
    t1 = ((x0, y0, z1), (x1, y0, z1), (x1, y1, z1))
    t2 = ((x0, y0, z1), (x1, y1, z1), (x0, y1, z1))
    # Front (-Y)
    f1 = ((x0, y0, z0), (x1, y0, z0), (x1, y0, z1))
    f2 = ((x0, y0, z0), (x1, y0, z1), (x0, y0, z1))
    # Back (+Y)
    k1 = ((x0, y1, z0), (x0, y1, z1), (x1, y1, z1))
    k2 = ((x0, y1, z0), (x1, y1, z1), (x1, y1, z0))
    # Left (-X)
    l1 = ((x0, y0, z0), (x0, y0, z1), (x0, y1, z1))
    l2 = ((x0, y0, z0), (x0, y1, z1), (x0, y1, z0))
    # Right (+X)
    r1 = ((x1, y0, z0), (x1, y1, z0), (x1, y1, z1))
    r2 = ((x1, y0, z0), (x1, y1, z1), (x1, y0, z1))
    return [b1, b2, t1, t2, f1, f2, k1, k2, l1, l2, r1, r2]


def _write_binary_stl(
    path: Path,
    triangles: list[tuple[tuple[float, float, float], tuple[float, float, float], tuple[float, float, float]]],
) -> None:
    header = b"Binary STL Generated for bambu-mcp analysis" + b"\x00" * 37
    body = bytearray()
    for v0, v1, v2 in triangles:
        # Compute normal
        e1 = (v1[0] - v0[0], v1[1] - v0[1], v1[2] - v0[2])
        e2 = (v2[0] - v0[0], v2[1] - v0[1], v2[2] - v0[2])
        cx = e1[1] * e2[2] - e1[2] * e2[1]
        cy = e1[2] * e2[0] - e1[0] * e2[2]
        cz = e1[0] * e2[1] - e1[1] * e2[0]
        c_len = math.sqrt(cx * cx + cy * cy + cz * cz)
        if c_len > 1e-12:
            n = (cx / c_len, cy / c_len, cz / c_len)
        else:
            n = (0.0, 0.0, 0.0)
        body.extend(
            struct.pack(
                "<3f9fH",
                n[0], n[1], n[2],
                v0[0], v0[1], v0[2],
                v1[0], v1[1], v1[2],
                v2[0], v2[1], v2[2],
                0,
            )
        )
    path.write_bytes(header + struct.pack("<I", len(triangles)) + bytes(body))


def _write_ascii_stl(
    path: Path,
    triangles: list[tuple[tuple[float, float, float], tuple[float, float, float], tuple[float, float, float]]],
) -> None:
    lines = ["solid test_mesh"]
    for v0, v1, v2 in triangles:
        lines.append("  facet normal 0.0 0.0 0.0")
        lines.append("    outer loop")
        lines.append(f"      vertex {v0[0]} {v0[1]} {v0[2]}")
        lines.append(f"      vertex {v1[0]} {v1[1]} {v1[2]}")
        lines.append(f"      vertex {v2[0]} {v2[1]} {v2[2]}")
        lines.append("    endloop")
        lines.append("  endfacet")
    lines.append("endsolid test_mesh")
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def _write_obj(
    path: Path,
    triangles: list[tuple[tuple[float, float, float], tuple[float, float, float], tuple[float, float, float]]],
) -> None:
    lines = ["# OBJ file"]
    idx = 1
    face_lines: list[str] = []
    for v0, v1, v2 in triangles:
        lines.append(f"v {v0[0]} {v0[1]} {v0[2]}")
        lines.append(f"v {v1[0]} {v1[1]} {v1[2]}")
        lines.append(f"v {v2[0]} {v2[1]} {v2[2]}")
        face_lines.append(f"f {idx} {idx + 1} {idx + 2}")
        idx += 3
    lines.extend(face_lines)
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def test_cube_20mm(tmp_path: Path):
    """20 mm cube (contact_ratio ~1, no overhang, no supports, confidence high, no ask_human)."""
    cube_tris = _make_box_triangles(0, 20, 0, 20, 0, 20)
    cube_path = tmp_path / "cube_20mm.stl"
    _write_binary_stl(cube_path, cube_tris)

    res = server.analyze_model(str(cube_path))
    assert res["supported"] is True
    assert res["fits_bed"] is True
    assert res["size"] == {"x": 20.0, "y": 20.0, "z": 20.0}
    assert res["triangle_count"] == 12
    assert res["volume_mm3"] == pytest.approx(8000.0, abs=0.1)
    assert res["surface_area_mm2"] == pytest.approx(2400.0, abs=0.1)
    assert res["bed_contact_area_mm2"] == pytest.approx(400.0, abs=0.1)
    assert res["footprint_area_mm2"] == pytest.approx(400.0, abs=0.1)
    assert res["contact_ratio"] == pytest.approx(1.0, abs=0.01)
    assert res["overhang_area_mm2"] == 0.0
    assert res["overhang_ratio"] == 0.0
    assert res["aspect_ratio"] == pytest.approx(1.0, abs=0.01)

    rec = server.recommend_settings(str(cube_path))
    assert rec["supported"] is True
    assert rec["confidence"] == "high"
    assert rec["ask_human"] is False
    assert len(rec["ask_reasons"]) == 0
    assert rec["process_overrides"].get("enable_support") is not True
    assert rec["process_overrides"]["brim_type"] == "auto_brim"


def test_t_shape_mushroom_supports(tmp_path: Path):
    """T-shape / mushroom (cube on thin stem with overhanging cap underside) -> enable_support true."""
    # Stem: 6 to 14 in x, 6 to 14 in y, 0 to 10 in z (8x8x10 mm)
    stem = _make_box_triangles(6, 14, 6, 14, 0, 10)
    # Cap: 0 to 20 in x, 0 to 20 in y, 10 to 20 in z (20x20x10 mm)
    cap = _make_box_triangles(0, 20, 0, 20, 10, 20)
    mushroom_path = tmp_path / "mushroom.stl"
    _write_binary_stl(mushroom_path, stem + cap)

    res = server.analyze_model(str(mushroom_path))
    assert res["supported"] is True
    assert res["overhang_area_mm2"] > 0
    assert res["overhang_ratio"] >= 0.02

    rec = server.recommend_settings(str(mushroom_path))
    assert rec["process_overrides"]["enable_support"] is True
    assert rec["process_overrides"]["support_type"] == "tree(auto)"
    assert rec["process_overrides"]["support_on_build_plate_only"] is True
    assert any("tree(auto)" in exp for exp in rec["explanations"])


def test_tall_thin_pillar(tmp_path: Path):
    """Tall thin pillar 5x5x40 -> brim outer_only, width 8, wall_loops 3."""
    pillar_tris = _make_box_triangles(0, 5, 0, 5, 0, 40)
    pillar_path = tmp_path / "pillar.stl"
    _write_binary_stl(pillar_path, pillar_tris)

    res = server.analyze_model(str(pillar_path))
    assert res["supported"] is True
    assert res["aspect_ratio"] == pytest.approx(8.0, abs=0.01)

    rec = server.recommend_settings(str(pillar_path))
    assert rec["process_overrides"]["brim_type"] == "outer_only"
    assert rec["process_overrides"]["brim_width"] == 8.0
    assert rec["process_overrides"]["wall_loops"] == 3
    assert rec["confidence"] == "medium"  # aspect_ratio > 5 -> medium confidence
    assert rec["ask_human"] is False


def test_cube_rotated_45_x(tmp_path: Path):
    """Cube rotated 45° about X via transform -> almost no bed contact -> ask_human true."""
    cube_tris = _make_box_triangles(0, 20, 0, 20, 0, 20)
    cube_path = tmp_path / "cube_rot.stl"
    _write_binary_stl(cube_path, cube_tris)

    res = server.analyze_model(str(cube_path), transform={"rotate_x": 45})
    assert res["supported"] is True
    # At 45° rotation about X, resting on an edge, no face has normal_z < -0.99
    assert res["bed_contact_area_mm2"] < 1.0

    rec = server.recommend_settings(str(cube_path), transform={"rotate_x": 45})
    assert rec["confidence"] == "low"
    assert rec["ask_human"] is True
    assert "almost no flat base — reorientation recommended" in rec["ask_reasons"]


def test_small_model_flat_base_not_flagged(tmp_path: Path):
    """Hotend-like small part with contact_ratio ~0.2 and area 2.8 mm² must NOT trigger no-base reason."""
    # Base: 1.4 mm x 2.0 mm on bed = 2.8 mm² contact area
    # Upper body: 4.0 mm x 3.5 mm x 5.0 mm = 14.0 mm² footprint -> contact_ratio = 2.8 / 14.0 = 0.20
    base_tris = _make_box_triangles(0, 1.4, 0, 2.0, 0, 1.0)
    body_tris = _make_box_triangles(0, 4.0, 0, 3.5, 1.0, 6.0)
    small_part_path = tmp_path / "small_hotend_part.stl"
    _write_binary_stl(small_part_path, base_tris + body_tris)

    res = server.analyze_model(str(small_part_path))
    assert res["supported"] is True
    assert res["bed_contact_area_mm2"] == pytest.approx(2.8, abs=0.1)
    assert res["contact_ratio"] == pytest.approx(0.2, abs=0.02)

    rec = server.recommend_settings(str(small_part_path))
    assert "almost no flat base — reorientation recommended" not in rec["ask_reasons"]


def test_300mm_box_fits_bed_false(tmp_path: Path):
    """300 mm box -> fits_bed false, ask_human."""
    box_tris = _make_box_triangles(0, 300, 0, 300, 0, 300)
    box_path = tmp_path / "box_300mm.stl"
    _write_binary_stl(box_path, box_tris)

    res = server.analyze_model(str(box_path))
    assert res["supported"] is True
    assert res["fits_bed"] is False
    assert res["size"] == {"x": 300.0, "y": 300.0, "z": 300.0}

    rec = server.recommend_settings(str(box_path))
    assert rec["confidence"] == "low"
    assert rec["ask_human"] is True
    assert "model does not fit bed — rotate/scale needed" in rec["ask_reasons"]


def test_formats_consistency_ascii_and_obj(tmp_path: Path):
    """ASCII STL and .obj produce same analysis as binary for the cube."""
    cube_tris = _make_box_triangles(0, 20, 0, 20, 0, 20)
    bin_path = tmp_path / "cube.stl"
    ascii_path = tmp_path / "cube_ascii.stl"
    obj_path = tmp_path / "cube.obj"

    _write_binary_stl(bin_path, cube_tris)
    _write_ascii_stl(ascii_path, cube_tris)
    _write_obj(obj_path, cube_tris)

    res_bin = server.analyze_model(str(bin_path))
    res_ascii = server.analyze_model(str(ascii_path))
    res_obj = server.analyze_model(str(obj_path))

    assert res_ascii["size"] == res_bin["size"]
    assert res_ascii["triangle_count"] == res_bin["triangle_count"]
    assert res_ascii["volume_mm3"] == pytest.approx(res_bin["volume_mm3"], abs=0.1)
    assert res_ascii["surface_area_mm2"] == pytest.approx(res_bin["surface_area_mm2"], abs=0.1)
    assert res_ascii["bed_contact_area_mm2"] == pytest.approx(res_bin["bed_contact_area_mm2"], abs=0.1)
    assert res_ascii["contact_ratio"] == pytest.approx(res_bin["contact_ratio"], abs=0.01)

    assert res_obj["size"] == res_bin["size"]
    assert res_obj["triangle_count"] == res_bin["triangle_count"]
    assert res_obj["volume_mm3"] == pytest.approx(res_bin["volume_mm3"], abs=0.1)
    assert res_obj["surface_area_mm2"] == pytest.approx(res_bin["surface_area_mm2"], abs=0.1)
    assert res_obj["bed_contact_area_mm2"] == pytest.approx(res_bin["bed_contact_area_mm2"], abs=0.1)
    assert res_obj["contact_ratio"] == pytest.approx(res_bin["contact_ratio"], abs=0.01)


def test_step_unsupported_error(tmp_path: Path):
    """.step -> error."""
    step_file = tmp_path / "part.step"
    step_file.write_text("ISO-10303-21;\nHEADER;\nENDSEC;\nDATA;\nENDSEC;\nEND-ISO-10303-21;\n")

    # load_triangles raises ValueError
    with pytest.raises(ValueError, match="CAD kernel required"):
        analysis.load_triangles(step_file)

    # analyze_model returns {"supported": False, "error": ...}
    res = server.analyze_model(str(step_file))
    assert res["supported"] is False
    assert "error" in res
    assert "CAD kernel required" in res["error"]

    # recommend_settings returns {"supported": False, "error": ...}
    rec = server.recommend_settings(str(step_file))
    assert rec["supported"] is False
    assert "error" in rec


def test_obj_negative_indices_and_quads(tmp_path: Path):
    """Test OBJ reader with quads and negative relative indices."""
    obj_content = (
        "v 0 0 0\n"
        "v 10 0 0\n"
        "v 10 10 0\n"
        "v 0 10 0\n"
        "f -4/1/1 -3/2/2 -2/3/3 -1/4/4\n"
    )
    obj_file = tmp_path / "quad.obj"
    obj_file.write_text(obj_content)

    tris = analysis.load_triangles(obj_file)
    assert len(tris) == 2
    res = analysis.analyze_mesh(tris)
    assert res["triangle_count"] == 2
    assert res["size"]["x"] == 10.0
    assert res["size"]["y"] == 10.0


def test_3mf_parsing(tmp_path: Path):
    """Test 3MF extraction of meshes."""
    three_mf = tmp_path / "test.3mf"
    model_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<model unit="millimeter" xmlns="http://schemas.microsoft.com/3dmanufacturing/core/2015/02">\n'
        ' <resources>\n'
        '  <object id="1" type="model">\n'
        '   <mesh>\n'
        '    <vertices>\n'
        '     <vertex x="0" y="0" z="0"/>\n'
        '     <vertex x="10" y="0" z="0"/>\n'
        '     <vertex x="0" y="10" z="0"/>\n'
        '    </vertices>\n'
        '    <triangles>\n'
        '     <triangle v1="0" v2="1" v3="2"/>\n'
        '    </triangles>\n'
        '   </mesh>\n'
        '  </object>\n'
        ' </resources>\n'
        '</model>'
    )
    with zipfile.ZipFile(three_mf, "w") as zf:
        zf.writestr("3D/3dmodel.model", model_xml)

    res = server.analyze_model(str(three_mf))
    assert res["supported"] is True
    assert res["triangle_count"] == 1
    assert res["size"]["x"] == 10.0
    assert res["size"]["y"] == 10.0


def test_warping_filament_brim(tmp_path: Path):
    """Filament types like PETG/ABS/ASA/PC require outer brim when contact_ratio < 0.5."""
    # Create mesh with contact_ratio ~0.4
    # E.g. base = 10x10 = 100 mm², but overhangs make footprint 16x16 = 256 mm² -> contact_ratio = 100/256 ~ 0.39
    stem = _make_box_triangles(3, 13, 3, 13, 0, 10)  # base 10x10 on bed
    cap = _make_box_triangles(0, 16, 0, 16, 10, 12)  # cap 16x16
    p = tmp_path / "warping_test.stl"
    _write_binary_stl(p, stem + cap)

    # For PLA, contact_ratio ~0.39 >= 0.3 and aspect_ratio = 12/16 < 3 -> auto_brim
    rec_pla = server.recommend_settings(str(p), filament_type="PLA")
    assert rec_pla["process_overrides"]["brim_type"] == "auto_brim"

    # For PETG, contact_ratio ~0.39 < 0.5 -> outer_only
    rec_petg = server.recommend_settings(str(p), filament_type="Bambu PETG Basic")
    assert rec_petg["process_overrides"]["brim_type"] == "outer_only"
    assert rec_petg["process_overrides"]["brim_width"] == 5.0


def test_analyze_model_real_fixture():
    """Test analyze_model on real repo fixture if present."""
    real_stl = Path(__file__).parent / "data" / "20mmbox-LF.stl"
    if not real_stl.exists():
        pytest.skip(f"Test STL not found at {real_stl}")

    res = server.analyze_model(str(real_stl))
    assert res["supported"] is True
    assert res["fits_bed"] is True
    assert res["triangle_count"] == 12
    assert res["size"]["x"] == pytest.approx(20.0, abs=0.1)
    assert res["size"]["y"] == pytest.approx(20.0, abs=0.1)
    assert res["size"]["z"] == pytest.approx(20.0, abs=0.1)


def test_orientation_candidates_open_box(tmp_path: Path):
    """Box open on one side (inverted cup) has 256 mm² overhang as-is, but 0 overhang when flipped 180°."""
    # 4 walls:
    w1 = _make_box_triangles(0, 20, 0, 2, 0, 20)
    w2 = _make_box_triangles(0, 20, 18, 20, 0, 20)
    w3 = _make_box_triangles(0, 2, 2, 18, 0, 20)
    w4 = _make_box_triangles(18, 20, 2, 18, 0, 20)
    # Closed ceiling at Z=18..20 (inner ceiling at Z=18 faces -Z):
    ceiling = _make_box_triangles(2, 18, 2, 18, 18, 20)

    p = tmp_path / "open_box.stl"
    _write_binary_stl(p, w1 + w2 + w3 + w4 + ceiling)

    res = server.analyze_model(str(p))
    assert res["supported"] is True
    assert "orientation_candidates" in res
    assert "best_orientation" in res

    candidates = res["orientation_candidates"]
    assert len(candidates) == 6

    # Verify candidates are sorted by overhang_area_mm2 ascending
    overhang_areas = [c["overhang_area_mm2"] for c in candidates]
    assert overhang_areas == sorted(overhang_areas)

    # best_orientation must be the first candidate with lowest overhang
    best = res["best_orientation"]
    assert best == candidates[0]
    assert best["transform"] == {"rotate_x": 180}
    assert best["overhang_area_mm2"] == 0.0
    assert best["bed_contact_area_mm2"] == pytest.approx(400.0, abs=0.1)

    # Verify as-is candidate has empty transform and matches analyze_model top-level
    as_is_cand = next(c for c in candidates if c["transform"] == {})
    assert as_is_cand["overhang_area_mm2"] == res["overhang_area_mm2"]
    assert as_is_cand["bed_contact_area_mm2"] == res["bed_contact_area_mm2"]
    assert as_is_cand["overhang_area_mm2"] == pytest.approx(256.0, abs=0.1)
    assert as_is_cand["bed_contact_area_mm2"] == pytest.approx(144.0, abs=0.1)


def test_orientation_candidates_reanalysis_consistency(tmp_path: Path):
    """Proves rotating a mesh by each candidate transform and re-analysing matches the reported values."""
    stem = _make_box_triangles(0, 4, 0, 10, 0, 16)
    roof = _make_box_triangles(0, 20, 0, 10, 16, 20)
    mesh_path = tmp_path / "test_reanalysis.stl"
    _write_binary_stl(mesh_path, stem + roof)

    res = server.analyze_model(str(mesh_path))
    assert res["supported"] is True
    candidates = res["orientation_candidates"]

    for cand in candidates:
        tf = cand["transform"]
        re_res = server.analyze_model(str(mesh_path), transform=tf)
        assert re_res["supported"] is True
        assert re_res["overhang_area_mm2"] == pytest.approx(cand["overhang_area_mm2"], abs=0.01)
        assert re_res["bed_contact_area_mm2"] == pytest.approx(cand["bed_contact_area_mm2"], abs=0.01)


def test_large_absolute_overhang_gets_support_even_at_low_ratio():
    rec = analysis.recommend({"overhang_area_mm2": 38.19, "overhang_ratio": 0.007,
                              "bed_contact_area_mm2": 0.01, "contact_ratio": 0.0001})
    assert rec["process_overrides"]["enable_support"] is True


def test_point_contact_is_not_preferred_over_stable_base():
    # Wide base and a pointed roof: the inverted tip has the fewest overhangs.
    base = _make_box_triangles(0, 20, 0, 20, 0, 2)
    tip = (10, 10, 40)
    roof = [((0, 0, 2), (20, 0, 2), tip), ((20, 0, 2), (20, 20, 2), tip),
            ((20, 20, 2), (0, 20, 2), tip), ((0, 20, 2), (0, 0, 2), tip)]
    candidates, best = analysis.compute_orientation_candidates(base + roof)
    assert best["bed_contact_area_mm2"] >= analysis.BED_CONTACT_MIN_AREA_MM2
    assert candidates[-1]["bed_contact_area_mm2"] < analysis.BED_CONTACT_MIN_AREA_MM2


def test_thin_edge_loses_priority_when_wider_base_available(monkeypatch):
    areas = iter([(75, 1700), (10, 1600), (2, 800), (2, 800), (0, 100), (0.01, 38)])
    def analyze(*_args, **_kwargs):
        contact, overhang = next(areas)
        return {"bed_contact_area_mm2": contact, "overhang_area_mm2": overhang,
                "size": {"z": 22}, "fits_bed": True}
    monkeypatch.setattr(analysis, "analyze_mesh", analyze)
    candidates, _ = analysis.compute_orientation_candidates([])
    stable = [c for c in candidates if c["stable_base"]]
    assert {c["bed_contact_area_mm2"] for c in stable} == {10, 75}


def test_non_flat_bottom_microstep_detected(tmp_path: Path):
    """Model with micro-step 0.2-0.4 mm on the bottom triggers bottom_gap and ask_human."""
    # Base part touching bed at z=0 (10x20 = 200 mm²)
    base_part = _make_box_triangles(0, 10, 0, 20, 0.0, 10.0)
    # Stepped part with bottom face at dz=0.3 mm (10x20 = 200 mm²)
    step_part = _make_box_triangles(10, 20, 0, 20, 0.3, 10.0)
    mesh_path = tmp_path / "microstep_part.stl"
    _write_binary_stl(mesh_path, base_part + step_part)

    res = server.analyze_model(str(mesh_path))
    assert res["supported"] is True
    assert res["bottom_gap_area_mm2"] == pytest.approx(200.0, abs=0.1)
    assert res["bottom_gap_range"] == (0.3, 0.3)

    rec = server.recommend_settings(str(mesh_path))
    assert rec["supported"] is True
    assert rec["ask_human"] is True
    assert any("Нижня грань деталі не пласка (200.0 мм² висить на 0.30–0.30 мм над столом)" in exp for exp in rec["explanations"])
    assert any("Нижня грань деталі не пласка" in reason for reason in rec["ask_reasons"])


def test_flat_cube_no_bottom_gap(tmp_path: Path):
    """Flat cube should have zero bottom gap and not trigger ask_human."""
    cube_tris = _make_box_triangles(0, 20, 0, 20, 0, 20)
    cube_path = tmp_path / "flat_cube.stl"
    _write_binary_stl(cube_path, cube_tris)

    res = server.analyze_model(str(cube_path))
    assert res["supported"] is True
    assert res["bottom_gap_area_mm2"] == 0.0
    assert res["bottom_gap_range"] is None

    rec = server.recommend_settings(str(cube_path))
    assert rec["ask_human"] is False
    assert not any("Нижня грань деталі не пласка" in exp for exp in rec["explanations"])


def test_petg_smart_profile_recommendations():
    """PETG on Textured PEI should set Gyroid, reduce_crossing_wall, and max_detour_length."""
    analysis_data = {
        "overhang_area_mm2": 0.0,
        "overhang_ratio": 0.0,
        "contact_ratio": 1.0,
        "bed_contact_area_mm2": 400.0,
        "aspect_ratio": 1.0,
        "fits_bed": True,
        "bottom_gap_area_mm2": 0.0,
        "bottom_gap_range": None,
    }

    # PETG exact and case-insensitive
    for ft in ("PETG", "petg", "Generic PETG-CF", "Bambu PETG Basic"):
        rec = analysis.recommend(analysis_data, filament_type=ft)
        assert rec["process_overrides"]["sparse_infill_pattern"] == "gyroid"
        assert rec["process_overrides"]["reduce_crossing_wall"] is True
        assert rec["process_overrides"]["max_detour_length"] == 300
        assert any(
            "PETG на Textured PEI: заповнення Gyroid проти усадки, обхід стінок проти стрингінгу." in exp
            for exp in rec["explanations"]
        )

    # PLA should not have PETG-specific overrides
    rec_pla = analysis.recommend(analysis_data, filament_type="PLA")
    assert "sparse_infill_pattern" not in rec_pla["process_overrides"]
    assert "reduce_crossing_wall" not in rec_pla["process_overrides"]
    assert "max_detour_length" not in rec_pla["process_overrides"]


def test_analyze_mesh_overhang_area_60_and_aspect_ratio_z(tmp_path: Path):
    """Test overhang_area_60_mm2 and aspect_ratio_z computation in analyze_mesh."""
    # Base: 0..10 in X, 0..10 in Y, 0..10 in Z (10x10x10)
    base = _make_box_triangles(0, 10, 0, 10, 0, 10)
    # Cantilever / overhang: 10..20 in X, 0..10 in Y, 8..10 in Z (10x10 underside at Z=8)
    # Underside area is 10x10 = 100 mm² at Z=8 > z_min + 0.5 mm = 0.5 mm
    overhang = _make_box_triangles(10, 20, 0, 10, 8, 10)
    mesh_path = tmp_path / "cantilever.stl"
    _write_binary_stl(mesh_path, base + overhang)

    res = server.analyze_model(str(mesh_path))
    assert res["supported"] is True
    assert "overhang_area_60_mm2" in res
    assert res["overhang_area_60_mm2"] == pytest.approx(100.0, abs=1.0)
    assert "aspect_ratio_z" in res
    # Height = 10, min(span_x=20, span_y=10) = 10 -> aspect_ratio_z = 10 / 10 = 1.0
    assert res["aspect_ratio_z"] == pytest.approx(1.0, abs=0.01)


def test_recommend_steep_overhang_support_60():
    """If overhang_area_60_mm2 > 50, recommend tree(auto) supports with 60 deg threshold."""
    analysis_data = {
        "overhang_area_60_mm2": 65.0,
        "overhang_area_mm2": 70.0,
        "overhang_ratio": 0.05,
        "aspect_ratio": 1.0,
        "contact_ratio": 0.8,
        "bed_contact_area_mm2": 100.0,
        "fits_bed": True,
    }
    rec = analysis.recommend(analysis_data)
    assert rec["process_overrides"]["enable_support"] is True
    assert rec["process_overrides"]["support_type"] == "tree(auto)"
    assert rec["process_overrides"]["support_threshold_angle"] == 60
    assert rec["process_overrides"]["support_on_build_plate_only"] is True


def test_recommend_aspect_ratio_z_brim():
    """If aspect_ratio_z > 5.0, recommend outer_only brim with 5.0 width."""
    analysis_data = {
        "aspect_ratio_z": 5.8,
        "contact_ratio": 0.5,
        "bed_contact_area_mm2": 100.0,
        "fits_bed": True,
    }
    rec = analysis.recommend(analysis_data)
    assert rec["process_overrides"]["brim_type"] == "outer_only"
    assert rec["process_overrides"]["brim_width"] == 5.0
    assert rec["process_overrides"]["wall_loops"] == 3


def test_recommend_pla_heat_creep_enclosed_printers():
    """PLA filament on enclosed printers (P2S / X1C) with bed >= 55°C warns about heat creep."""
    analysis_data = {
        "aspect_ratio": 1.0,
        "contact_ratio": 0.8,
        "bed_contact_area_mm2": 100.0,
        "fits_bed": True,
    }

    # PLA on P2S with bed 55°C -> heat creep warning
    rec_p2s = analysis.recommend(analysis_data, filament_type="PLA", printer_model="P2S", bed_temperature=55)
    assert any("heat creep" in exp.lower() for exp in rec_p2s["explanations"])
    assert "heat_creep_warning" in rec_p2s
    assert "top glass" in rec_p2s["heat_creep_warning"] or "front door" in rec_p2s["heat_creep_warning"]

    # PLA on X1C with bed 60°C -> heat creep warning
    rec_x1c = analysis.recommend(analysis_data, filament_type="Bambu PLA Matte", printer_model="X1C", bed_temperature=60)
    assert "heat_creep_warning" in rec_x1c

    # PLA on A1 (open bed slinger) -> no heat creep warning
    rec_a1 = analysis.recommend(analysis_data, filament_type="PLA", printer_model="Bambu Lab A1", bed_temperature=60)
    assert "heat_creep_warning" not in rec_a1

    # PLA on P2S with bed 45°C -> no heat creep warning
    rec_cool = analysis.recommend(analysis_data, filament_type="PLA", printer_model="P2S", bed_temperature=45)
    assert "heat_creep_warning" not in rec_cool

    # PETG on P2S with bed 70°C -> no heat creep warning
    rec_petg = analysis.recommend(analysis_data, filament_type="PETG", printer_model="P2S", bed_temperature=70)
    assert "heat_creep_warning" not in rec_petg


