from __future__ import annotations

import json
import os
from pathlib import Path
import pytest

from bambu_mcp import server


def test_preflight_validations(tmp_path: Path):
    outside = tmp_path / "outside_jobs" / "job1"
    outside.mkdir(parents=True)

    with pytest.raises(ValueError, match="not under"):
        server.preflight_check(str(outside))

    nonexistent = tmp_path / "jobs" / "nonexistent"
    with pytest.raises(FileNotFoundError, match="job_dir not found"):
        server.preflight_check(str(nonexistent))

    valid_dir = tmp_path / "jobs" / "job-1"
    valid_dir.mkdir(parents=True)

    with pytest.raises(ValueError, match="Plate must be a positive integer >= 1"):
        server.preflight_check(str(valid_dir), plate=0)

    with pytest.raises(FileNotFoundError, match="G-code file not found"):
        server.preflight_check(str(valid_dir), plate=1)


def test_preflight_all_pass(tmp_path: Path):
    job_dir = tmp_path / "jobs" / "pass-job"
    job_dir.mkdir(parents=True)

    gcode_content = """
; CONFIG_BLOCK_START
; curr_bed_type = Textured PEI Plate
; bed_temperature = 70
; nozzle_temperature = 255
; support_type = tree(auto)
; support_on_build_plate_only = 1
; support_threshold_angle = 30
; initial_layer_print_height = 0.2
; CONFIG_BLOCK_END

M83
G0 X0 Y0 Z0.2
; FEATURE: Outer wall
G1 X10 Y0 E5.0
G1 X10 Y10 E5.0
; FEATURE: Support
G1 X20 Y20 E1.0
G1 X20 Y25 E1.0
"""
    (job_dir / "plate_1.gcode").write_text(gcode_content)
    (job_dir / "result.json").write_text(json.dumps({"error_string": "Success."}))

    res = server.preflight_check(str(job_dir), plate=1)
    assert res["status"] == "PASS"

    checks_by_id = {c["id"]: c for c in res["checks"]}
    assert set(checks_by_id.keys()) == {
        "support_ratio",
        "slicer_warnings",
        "supports_on_model",
        "non_flat_bottom",
        "settings_summary",
        "check_overhangs",
        "check_slender_stability",
        "check_heat_creep",
    }

    assert checks_by_id["support_ratio"]["status"] == "PASS"
    assert checks_by_id["slicer_warnings"]["status"] == "PASS"
    assert checks_by_id["supports_on_model"]["status"] == "PASS"
    assert checks_by_id["non_flat_bottom"]["status"] == "PASS"
    assert checks_by_id["check_overhangs"]["status"] == "PASS"
    assert checks_by_id["check_slender_stability"]["status"] == "PASS"
    assert checks_by_id["check_heat_creep"]["status"] == "PASS"
    assert checks_by_id["settings_summary"]["status"] == "INFO"

    settings = checks_by_id["settings_summary"]["detail"]
    assert settings["curr_bed_type"] == "Textured PEI Plate"
    assert settings["bed_temp"] == 70
    assert settings["nozzle_temp"] == 255
    assert settings["support_type"] == "tree(auto)"
    assert settings["support_on_build_plate_only"] == 1
    assert settings["support_threshold_angle"] == 30

    assert res["manual_checklist"] == [
        "PETG сухий (65 °C, 6+ год)",
        "Стіл чистий: гаряча вода + мило без кремів, без жиру від пальців",
        "Знімати деталь після охолодження столу",
    ]


def test_preflight_support_ratio_warn_threshold(tmp_path: Path):
    job_dir = tmp_path / "jobs" / "high-support"
    job_dir.mkdir(parents=True)

    # Model: E = 2.0; Support: E = 2.0 -> ratio 1.0 > 0.5
    gcode = """
M83
G0 X0 Y0 Z0.2
; FEATURE: Outer wall
G1 X10 Y10 E2.0
; FEATURE: Support
G1 X20 Y20 E2.0
"""
    (job_dir / "plate_1.gcode").write_text(gcode)
    (job_dir / "result.json").write_text(json.dumps({}))

    res = server.preflight_check(str(job_dir), plate=1)
    assert res["status"] == "WARN"

    supp_check = next(c for c in res["checks"] if c["id"] == "support_ratio")
    assert supp_check["status"] == "WARN"
    assert "High support ratio" in supp_check["detail"]


def test_preflight_supports_on_model_detected(tmp_path: Path):
    job_dir = tmp_path / "jobs" / "supp-on-model"
    job_dir.mkdir(parents=True)

    # Model extrudes at X=10, Y=10, Z=0.2 and Z=5.0
    # Support extrudes in the same XY cell (10, 10) at Z=5.2 (lowest support Z = 5.2 > 0.3)
    gcode = """
M83
; FEATURE: Outer wall
G0 X10 Y10 Z0.2
G1 X11 Y10 E1.0
G0 X10 Y10 Z5.0
G1 X11 Y10 E1.0
; FEATURE: Support
G0 X10 Y10 Z5.2
G1 X11 Y10 E0.5
"""
    (job_dir / "plate_1.gcode").write_text(gcode)
    (job_dir / "result.json").write_text(json.dumps({}))

    res = server.preflight_check(str(job_dir), plate=1)
    assert res["status"] == "WARN"

    som_check = next(c for c in res["checks"] if c["id"] == "supports_on_model")
    assert som_check["status"] == "WARN"
    assert "Supports rest on model surfaces" in som_check["detail"]
    assert "4.0 mm²" in som_check["detail"]


def test_preflight_supports_on_bed_ignored(tmp_path: Path):
    job_dir = tmp_path / "jobs" / "supp-on-bed"
    job_dir.mkdir(parents=True)

    # Model extrudes at X=10, Y=10, Z=0.2..10.0
    # Support starts on the bed at X=30, Y=30, Z=0.2 (lowest support Z = 0.2 <= 0.3)
    gcode = """
M83
; FEATURE: Outer wall
G0 X10 Y10 Z0.2
G1 X11 Y10 E5.0
; FEATURE: Support
G0 X30 Y30 Z0.2
G1 X31 Y30 E0.5
"""
    (job_dir / "plate_1.gcode").write_text(gcode)
    (job_dir / "result.json").write_text(json.dumps({}))

    res = server.preflight_check(str(job_dir), plate=1)
    som_check = next(c for c in res["checks"] if c["id"] == "supports_on_model")
    assert som_check["status"] == "PASS"
    assert "No supports resting on model surfaces" in som_check["detail"]


def test_preflight_slicer_warnings_from_result_json(tmp_path: Path):
    job_dir = tmp_path / "jobs" / "warn-result"
    job_dir.mkdir(parents=True)

    gcode = """
M83
; FEATURE: Outer wall
G0 X0 Y0 Z0.2
G1 X10 Y10 E2.0
"""
    (job_dir / "plate_1.gcode").write_text(gcode)
    result_data = {
        "sliced_plates": [
            {
                "id": 1,
                "warning_message": "Unsupported overhangs were detected.\nModel \"part0.stl\" has 3 overhang region(s).",
            }
        ]
    }
    (job_dir / "result.json").write_text(json.dumps(result_data))

    res = server.preflight_check(str(job_dir), plate=1)
    assert res["status"] == "WARN"

    warn_check = next(c for c in res["checks"] if c["id"] == "slicer_warnings")
    assert warn_check["status"] == "WARN"
    assert "Unsupported overhangs were detected" in warn_check["detail"]


def test_preflight_slicer_warnings_from_slice_log(tmp_path: Path):
    job_dir = tmp_path / "jobs" / "warn-log"
    job_dir.mkdir(parents=True)

    gcode = """
M83
; FEATURE: Outer wall
G0 X0 Y0 Z0.2
G1 X10 Y10 E2.0
"""
    (job_dir / "plate_1.gcode").write_text(gcode)
    (job_dir / "result.json").write_text(json.dumps({"sliced_plates": []}))
    (job_dir / "slice.log").write_text(
        "[trace] Initializing\n[warning] Unsupported overhang detected in part0\n"
    )

    res = server.preflight_check(str(job_dir), plate=1)
    assert res["status"] == "WARN"

    warn_check = next(c for c in res["checks"] if c["id"] == "slicer_warnings")
    assert warn_check["status"] == "WARN"
    assert "Unsupported overhang detected" in warn_check["detail"]


def test_preflight_live_job_support_ratio_warn(tmp_path: Path):
    if os.environ.get("BAMBU_LIVE") != "1":
        pytest.skip("BAMBU_LIVE != 1; skipping live reference job test")

    real_job = Path("~/BambuAI/jobs/20261024-175704-f2888bb3").expanduser()
    if not real_job.is_dir():
        pytest.skip(f"Live job dir not found: {real_job}")

    # Copy to workdir/jobs so validation passes
    job_dir = tmp_path / "jobs" / real_job.name
    job_dir.mkdir(parents=True)
    for f in real_job.iterdir():
        if f.is_file():
            (job_dir / f.name).write_bytes(f.read_bytes())

    res = server.preflight_check(str(job_dir), plate=1)
    assert res["status"] == "WARN"
    supp_check = next(c for c in res["checks"] if c["id"] == "support_ratio")
    assert supp_check["status"] == "WARN"


def test_preflight_live_job_slicer_warnings_warn(tmp_path: Path):
    if os.environ.get("BAMBU_LIVE") != "1":
        pytest.skip("BAMBU_LIVE != 1; skipping live reference job test")

    real_job = Path("~/BambuAI/jobs/20261024-181333-c7fbabc3").expanduser()
    if not real_job.is_dir():
        pytest.skip(f"Live job dir not found: {real_job}")

    job_dir = tmp_path / "jobs" / real_job.name
    job_dir.mkdir(parents=True)
    for f in real_job.iterdir():
        if f.is_file():
            (job_dir / f.name).write_bytes(f.read_bytes())

    res = server.preflight_check(str(job_dir), plate=1)
    assert res["status"] == "WARN"

    warn_check = next(c for c in res["checks"] if c["id"] == "slicer_warnings")
    assert warn_check["status"] == "WARN"
    assert "Unsupported overhangs were detected" in warn_check["detail"]

    som_check = next(c for c in res["checks"] if c["id"] == "supports_on_model")
    assert som_check["status"] == "WARN"
    assert "Supports rest on model surfaces" in som_check["detail"]


def test_preflight_non_flat_bottom_warn(tmp_path: Path):
    job_dir = tmp_path / "jobs" / "non-flat-job"
    job_dir.mkdir(parents=True)

    gcode_content = """
; CONFIG_BLOCK_START
; curr_bed_type = Textured PEI Plate
; bed_temperature = 78
; nozzle_temperature = 255
; initial_layer_print_height = 0.2
; CONFIG_BLOCK_END
M83
G0 X0 Y0 Z0.2
; FEATURE: Outer wall
G1 X10 Y0 E5.0
"""
    (job_dir / "plate_1.gcode").write_text(gcode_content)
    (job_dir / "result.json").write_text(json.dumps({"error_string": "Success."}))
    (job_dir / "job_info.json").write_text(json.dumps({
        "bottom_gap_area_mm2": 85.5,
        "bottom_gap_range": [0.2, 0.4],
    }))

    res = server.preflight_check(str(job_dir), plate=1)
    assert res["status"] == "WARN"

    check = next(c for c in res["checks"] if c["id"] == "non_flat_bottom")
    assert check["status"] == "WARN"
    assert "Non-flat bottom: 85.5 mm² hangs 0.20–0.40 mm above bed" in check["detail"]


def test_preflight_non_flat_bottom_from_model_file(tmp_path: Path):
    from tests.test_analysis import _make_box_triangles, _write_binary_stl

    job_dir = tmp_path / "jobs" / "model-check-job"
    job_dir.mkdir(parents=True)

    # Stepped model (200 mm² at dz=0.3)
    base_part = _make_box_triangles(0, 10, 0, 20, 0.0, 10.0)
    step_part = _make_box_triangles(10, 20, 0, 20, 0.3, 10.0)
    stl_path = tmp_path / "stepped.stl"
    _write_binary_stl(stl_path, base_part + step_part)

    gcode_content = """
; CONFIG_BLOCK_START
; initial_layer_print_height = 0.2
; CONFIG_BLOCK_END
M83
G0 X0 Y0 Z0.2
; FEATURE: Outer wall
G1 X10 Y0 E5.0
"""
    (job_dir / "plate_1.gcode").write_text(gcode_content)
    (job_dir / "result.json").write_text(json.dumps({"error_string": "Success."}))
    (job_dir / "job_info.json").write_text(json.dumps({
        "models": [{"path": str(stl_path), "sha256": "abc"}],
        "transform": {},
    }))

    res = server.preflight_check(str(job_dir), plate=1)
    assert res["status"] == "WARN"

    check = next(c for c in res["checks"] if c["id"] == "non_flat_bottom")
    assert check["status"] == "WARN"
    assert "Non-flat bottom: 200.0 mm² hangs 0.30–0.30 mm above bed" in check["detail"]


def test_check_overhangs_unit():
    from bambu_mcp.preflight import check_overhangs

    # Overhang area > 50 mm² and supports disabled -> WARN
    warn_res = check_overhangs(55.0, enable_support=False)
    assert warn_res["status"] == "WARN"
    assert "steep overhangs (>60°) require tree supports" in warn_res["detail"]

    # Overhang area > 50 mm² with supports enabled -> PASS
    pass_res = check_overhangs(55.0, enable_support=True)
    assert pass_res["status"] == "PASS"

    # Overhang area <= 50 mm² with supports disabled -> PASS
    small_res = check_overhangs(40.0, enable_support=False)
    assert small_res["status"] == "PASS"

    # Dict input format
    dict_res = check_overhangs({"overhang_area_60_mm2": 80.0}, profile={"enable_support": False})
    assert dict_res["status"] == "WARN"


def test_check_slender_stability_unit():
    from bambu_mcp.preflight import check_slender_stability

    # aspect_ratio_z > 5.0 and no_brim -> WARN
    warn_res = check_slender_stability(6.0, brim_type="no_brim")
    assert warn_res["status"] == "WARN"
    assert "tall slender parts may detach from bed vibrations" in warn_res["detail"]
    assert "outer brim" in warn_res["detail"]

    # aspect_ratio_z > 5.0 and outer_only brim -> PASS
    pass_res = check_slender_stability(6.0, brim_type="outer_only")
    assert pass_res["status"] == "PASS"

    # aspect_ratio_z <= 5.0 and no_brim -> PASS
    safe_res = check_slender_stability(4.0, brim_type="no_brim")
    assert safe_res["status"] == "PASS"

    # Dict input format
    dict_res = check_slender_stability({"aspect_ratio_z": 7.5}, profile={"brim_type": "no_brim"})
    assert dict_res["status"] == "WARN"


def test_check_heat_creep_unit():
    from bambu_mcp.preflight import check_heat_creep

    # PLA on enclosed printer (P2S / X1C) with bed >= 55°C -> INFO (normal chamber)
    info_res = check_heat_creep(material="PLA", printer_model="P2S", bed_temp=60)
    assert info_res["status"] == "INFO"
    assert "door" in info_res["detail"].lower() or "lid" in info_res["detail"].lower()

    # PLA on X1C with bed >= 55°C and hot chamber (>= 35°C) -> WARN
    warn_res = check_heat_creep(material="Bambu PLA Basic", printer_model="X1C", bed_temp=55, chamber_temp=38)
    assert warn_res["status"] == "WARN"
    assert "high risk of heat creep" in warn_res["detail"].lower()

    # PLA on open printer (A1) with bed >= 55°C -> PASS
    open_res = check_heat_creep(material="PLA", printer_model="Bambu Lab A1", bed_temp=65)
    assert open_res["status"] == "PASS"

    # Non-PLA (PETG) on P2S -> PASS
    petg_res = check_heat_creep(material="PETG", printer_model="P2S", bed_temp=70)
    assert petg_res["status"] == "PASS"

    # PLA on P2S with bed < 55°C -> PASS
    cool_res = check_heat_creep(material="PLA", printer_model="P2S", bed_temp=45)
    assert cool_res["status"] == "PASS"


def test_preflight_overhangs_and_slender_and_heat_creep_in_job(tmp_path: Path):
    job_dir = tmp_path / "jobs" / "steep-slender-job"
    job_dir.mkdir(parents=True)

    gcode_content = """
; CONFIG_BLOCK_START
; curr_bed_type = Textured PEI Plate
; bed_temperature = 60
; nozzle_temperature = 220
; filament_type = PLA
; brim_type = no_brim
; enable_support = 0
; initial_layer_print_height = 0.2
; CONFIG_BLOCK_END

M83
G0 X0 Y0 Z0.2
; FEATURE: Outer wall
G1 X10 Y0 E5.0
G1 X10 Y10 E5.0
"""
    (job_dir / "plate_1.gcode").write_text(gcode_content)
    (job_dir / "result.json").write_text(json.dumps({"error_string": "Success."}))
    (job_dir / "job_info.json").write_text(json.dumps({
        "overhang_area_60_mm2": 75.0,
        "aspect_ratio_z": 6.2,
        "filament_type": "PLA",
        "printer_model": "P2S",
        "bed_temp": 60,
        "chamber_temp": 39.0,
    }))

    res = server.preflight_check(str(job_dir), plate=1)
    assert res["status"] == "WARN"

    checks_by_id = {c["id"]: c for c in res["checks"]}

    # Steep overhang check triggered WARN
    overhang_check = checks_by_id["check_overhangs"]
    assert overhang_check["status"] == "WARN"
    assert "steep overhangs (>60°) require tree supports" in overhang_check["detail"]

    # Slender stability check triggered WARN
    slender_check = checks_by_id["check_slender_stability"]
    assert slender_check["status"] == "WARN"
    assert "tall slender parts may detach from bed vibrations" in slender_check["detail"]

    # Heat creep check triggered WARN due to hot chamber (39°C)
    heat_check = checks_by_id["check_heat_creep"]
    assert heat_check["status"] == "WARN"
    assert "high risk of heat creep" in heat_check["detail"].lower()


