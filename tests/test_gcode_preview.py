from __future__ import annotations

import os
import shutil
from pathlib import Path

import pytest
from bambu_mcp.registry import Image

from bambu_mcp import server
from bambu_mcp.gcode_preview import generate_gcode_preview, parse_gcode, compute_stats, render_gcode_preview


def test_get_gcode_preview_synthetic(tmp_path: Path):
    job_dir = tmp_path / "jobs" / "synthetic-job"
    job_dir.mkdir(parents=True)
    gcode_path = job_dir / "plate_1.gcode"

    sample_gcode = """
G0 X0 Y0 Z0.2 ; start position
; FEATURE: Brim
G1 X10 Y0 E0.5 F1000 ; brim segment 1
G1 X10 Y10 E0.5 ; brim segment 2
G0 X20 Y20 ; travel move without E (ignored)
; FEATURE: Custom
G1 X25 Y25 E0.5 ; custom segment (ignored)
; FEATURE: Outer wall
G1 X30 Y30 E0.5 ; model segment 1
G1 X30 Y30 E0.5 ; no XY move (ignored)
G1 X30 Y40 E-0.1 ; negative E retraction (ignored)
G1 X30 Y40 ; travel no E (ignored)
G1 X40 Y40 E0.5 ; model segment 2
; FEATURE: Support
G1 X50 Y50 E0.5 ; support segment 1
; FEATURE: Support interface
G1 X60 Y60 E0.5 ; support segment 2
; FEATURE: Support transition
G1 X70 Y70 E0.5 ; support segment 3
"""
    gcode_path.write_text(sample_gcode)

    result = server.get_gcode_preview(str(job_dir), plate=1)
    assert isinstance(result, list)
    assert len(result) == 2

    img, stats = result
    assert isinstance(img, Image)
    assert img.data.startswith(b"\x89PNG\r\n\x1a\n")

    assert stats["segments"]["model"] == 2
    assert stats["segments"]["support"] == 3
    assert stats["segments"]["brim"] == 2
    assert stats["support_ratio"] == pytest.approx(3 / 7)
    assert stats["max_z"] == pytest.approx(0.2)
    assert stats["support_max_z"] == pytest.approx(0.2)
    assert stats["extrusion_mm"] == {"model": 1.5, "support": 1.5, "brim": 1.0}
    assert stats["support_mass_ratio"] == pytest.approx(1.0)


def test_get_gcode_preview_validation_outside_jobs(tmp_path: Path):
    outside = tmp_path / "outside_jobs" / "job1"
    outside.mkdir(parents=True)

    with pytest.raises(ValueError, match="not under"):
        server.get_gcode_preview(str(outside))


def test_get_gcode_preview_validation_nonexistent_dir(tmp_path: Path):
    nonexistent = tmp_path / "jobs" / "nonexistent"

    with pytest.raises(FileNotFoundError, match="job_dir not found"):
        server.get_gcode_preview(str(nonexistent))


def test_get_gcode_preview_validation_missing_gcode(tmp_path: Path):
    job_dir = tmp_path / "jobs" / "job-1"
    job_dir.mkdir(parents=True)

    with pytest.raises(FileNotFoundError, match="G-code file not found"):
        server.get_gcode_preview(str(job_dir), plate=1)


def test_get_gcode_preview_validation_invalid_plate(tmp_path: Path):
    job_dir = tmp_path / "jobs" / "job-1"
    job_dir.mkdir(parents=True)

    with pytest.raises(ValueError, match="Plate must be a positive integer >= 1"):
        server.get_gcode_preview(str(job_dir), plate=0)

    with pytest.raises(ValueError, match="Plate must be a positive integer >= 1"):
        server.get_gcode_preview(str(job_dir), plate=-2)


def test_get_gcode_preview_no_supports(tmp_path: Path):
    job_dir = tmp_path / "jobs" / "no-supp-job"
    job_dir.mkdir(parents=True)
    gcode_path = job_dir / "plate_1.gcode"

    gcode_content = """
G0 X0 Y0 Z0.2
; FEATURE: Outer wall
G1 X10 Y10 E0.5
G1 X20 Y20 E0.5
"""
    gcode_path.write_text(gcode_content)

    img, stats = server.get_gcode_preview(str(job_dir), plate=1)
    assert img.data.startswith(b"\x89PNG\r\n\x1a\n")
    assert stats["segments"]["model"] == 2
    assert stats["segments"]["support"] == 0
    assert stats["segments"]["brim"] == 0
    assert stats["support_ratio"] == 0.0
    assert stats["support_max_z"] == 0.0


def test_get_gcode_preview_zero_segments(tmp_path: Path):
    job_dir = tmp_path / "jobs" / "empty-job"
    job_dir.mkdir(parents=True)
    gcode_path = job_dir / "plate_1.gcode"

    gcode_content = """
; Just comments and travel moves
G0 X0 Y0 Z0.2
G0 X10 Y10
; FEATURE: Custom
G1 X20 Y20 E0.5
"""
    gcode_path.write_text(gcode_content)

    img, stats = server.get_gcode_preview(str(job_dir), plate=1)
    assert img.data.startswith(b"\x89PNG\r\n\x1a\n")
    assert stats["segments"] == {"model": 0, "support": 0, "brim": 0}
    assert stats["support_ratio"] == 0.0
    assert stats["max_z"] == 0.0
    assert stats["support_max_z"] == 0.0


def test_get_gcode_preview_reference_job(tmp_path: Path):
    if os.environ.get("BAMBU_LIVE") != "1":
        pytest.skip("BAMBU_LIVE != 1; skipping live reference job test")

    ref_gcode = Path("~/BambuAI/jobs/20261024-175704-f2888bb3/plate_1.gcode").expanduser()
    if not ref_gcode.is_file():
        pytest.skip(f"Reference G-code not found: {ref_gcode}")

    job_dir = tmp_path / "jobs" / "ref-job"
    job_dir.mkdir(parents=True)
    shutil.copy(ref_gcode, job_dir / "plate_1.gcode")

    img, stats = server.get_gcode_preview(str(job_dir), plate=1)
    assert img.data.startswith(b"\x89PNG\r\n\x1a\n")
    # Reference job has ~48.9k model, ~54.6k support, ~1.7k brim
    assert 48000 <= stats["segments"]["model"] <= 50000
    assert 54000 <= stats["segments"]["support"] <= 55500
    assert 1600 <= stats["segments"]["brim"] <= 1800
    assert 0.45 <= stats["support_ratio"] <= 0.55
    assert stats["max_z"] > 20.0
    assert stats["support_max_z"] > 15.0
    # Size must be under ~1.5 MB
    assert len(img.data) < 1.5 * 1024 * 1024
    assert 0.50 <= stats["support_mass_ratio"] <= 0.55


def test_extrusion_summing_relative_mode(tmp_path: Path):
    """Test relative extrusion mode (M83) with positive extrusions and retractions."""
    gcode = """
M83 ; relative mode
; FEATURE: Brim
G1 X10 Y0 E2.0
G1 X10 Y10 E3.0
G1 E-1.0 ; retraction (ignored)
; FEATURE: Outer wall
G1 X20 Y20 E10.0
G1 E-0.8 ; retraction (ignored)
G1 E0.8 ; unretract (counted)
; FEATURE: Support
G1 X30 Y30 E4.0
"""
    gcode_file = tmp_path / "relative.gcode"
    gcode_file.write_text(gcode)

    segs, ext = parse_gcode(gcode_file)
    stats = compute_stats(segs, extrusion_mm=ext)

    assert stats["extrusion_mm"]["brim"] == pytest.approx(5.0)
    assert stats["extrusion_mm"]["model"] == pytest.approx(10.8)
    assert stats["extrusion_mm"]["support"] == pytest.approx(4.0)
    assert stats["support_mass_ratio"] == pytest.approx(4.0 / 10.8, rel=1e-3)


def test_extrusion_summing_absolute_mode(tmp_path: Path):
    """Test absolute extrusion mode (M82) with differencing and G92 resets."""
    gcode = """
M82 ; absolute mode
G92 E0
; FEATURE: Outer wall
G1 X10 Y0 E2.0 ; delta = 2.0 -> model += 2.0
G1 X20 Y0 E5.0 ; delta = 3.0 -> model += 3.0
G1 E4.2 ; retraction: delta = -0.8 -> ignored, last_e = 4.2
G1 X30 Y0 E6.0 ; delta = 6.0 - 4.2 = 1.8 -> model += 1.8
; FEATURE: Support
G1 X40 Y0 E9.0 ; delta = 9.0 - 6.0 = 3.0 -> support += 3.0
; Reset E via G92
G92 E0
; FEATURE: Brim
G1 X50 Y0 E1.5 ; delta = 1.5 - 0 = 1.5 -> brim += 1.5
"""
    gcode_file = tmp_path / "absolute.gcode"
    gcode_file.write_text(gcode)

    segs, ext = parse_gcode(gcode_file)
    stats = compute_stats(segs, extrusion_mm=ext)

    # model: 2.0 + 3.0 + 1.8 = 6.8
    # support: 3.0
    # brim: 1.5
    assert stats["extrusion_mm"]["model"] == pytest.approx(6.8)
    assert stats["extrusion_mm"]["support"] == pytest.approx(3.0)
    assert stats["extrusion_mm"]["brim"] == pytest.approx(1.5)
    assert stats["support_mass_ratio"] == pytest.approx(3.0 / 6.8, rel=1e-3)
