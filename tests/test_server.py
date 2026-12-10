from datetime import datetime
import json
import os
import shutil
import struct
import subprocess
import time
import zipfile
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from bambu_mcp import server


# ---------------------------------------------------------------------------
# Unit tests: build_slice_argv
# ---------------------------------------------------------------------------


def test_build_slice_argv_basic(tmp_path: Path):
    bin_path = tmp_path / "BambuStudio"
    datadir = tmp_path / "data"
    machine = tmp_path / "machine.json"
    process = tmp_path / "process.json"
    output_dir = tmp_path / "jobs" / "job-1"
    model = tmp_path / "test.stl"

    argv = server.build_slice_argv(
        studio_bin=bin_path,
        datadir=datadir,
        machine_path=machine,
        process_path=process,
        filaments_arg="f1.json;f2.json",
        bed_type=None,
        three_mf_name="output.3mf",
        output_dir=output_dir,
        model_paths=[model],
    )

    assert argv[0] == str(bin_path)
    assert argv[1:3] == ["--datadir", str(datadir)]
    assert argv[3:5] == ["--load-settings", f"{machine};{process}"]
    assert argv[5:7] == ["--load-filaments", "f1.json;f2.json"]
    assert "--curr-bed-type" not in argv
    assert argv[7:13] == [
        "--slice",
        "0",
        "--export-3mf",
        "output.3mf",
        "--outputdir",
        str(output_dir),
    ]
    assert argv[13:] == [str(model)]


def test_build_slice_argv_with_bed_type(tmp_path: Path):
    argv = server.build_slice_argv(
        studio_bin=tmp_path / "bin",
        datadir=tmp_path / "data",
        machine_path=tmp_path / "m.json",
        process_path=tmp_path / "p.json",
        filaments_arg="f.json",
        bed_type="Textured PEI Plate",
        three_mf_name="out.3mf",
        output_dir=tmp_path / "out",
        model_paths=[tmp_path / "part.step"],
    )
    assert "--curr-bed-type" in argv
    idx = argv.index("--curr-bed-type")
    assert argv[idx + 1] == "Textured PEI Plate"


def test_build_slice_argv_transforms(tmp_path: Path):
    bin_path = tmp_path / "bin"
    m_path = tmp_path / "m.json"
    p_path = tmp_path / "p.json"
    out_dir = tmp_path / "out"
    m1 = tmp_path / "part1.stl"
    m2 = tmp_path / "part2.stl"

    # Individual flags
    argv_scale = server.build_slice_argv(
        studio_bin=bin_path,
        datadir=tmp_path / "data",
        machine_path=m_path,
        process_path=p_path,
        filaments_arg="f.json",
        bed_type=None,
        three_mf_name="out.3mf",
        output_dir=out_dir,
        model_paths=[m1],
        transform={"scale": 1.5},
    )
    assert argv_scale[argv_scale.index("--scale") + 1] == "1.5"
    assert "--ensure-on-bed" in argv_scale
    assert argv_scale.index("--ensure-on-bed") < argv_scale.index("--slice")

    argv_rx = server.build_slice_argv(
        studio_bin=bin_path,
        datadir=tmp_path / "data",
        machine_path=m_path,
        process_path=p_path,
        filaments_arg="f.json",
        bed_type=None,
        three_mf_name="out.3mf",
        output_dir=out_dir,
        model_paths=[m1],
        transform={"rotate_x": 90},
    )
    assert argv_rx[argv_rx.index("--rotate-x") + 1] == "90"
    assert "--ensure-on-bed" in argv_rx
    assert argv_rx.index("--ensure-on-bed") < argv_rx.index("--slice")

    argv_ry = server.build_slice_argv(
        studio_bin=bin_path,
        datadir=tmp_path / "data",
        machine_path=m_path,
        process_path=p_path,
        filaments_arg="f.json",
        bed_type=None,
        three_mf_name="out.3mf",
        output_dir=out_dir,
        model_paths=[m1],
        transform={"rotate_y": -45},
    )
    assert argv_ry[argv_ry.index("--rotate-y") + 1] == "-45"
    assert "--ensure-on-bed" in argv_ry
    assert argv_ry.index("--ensure-on-bed") < argv_ry.index("--slice")

    argv_rz = server.build_slice_argv(
        studio_bin=bin_path,
        datadir=tmp_path / "data",
        machine_path=m_path,
        process_path=p_path,
        filaments_arg="f.json",
        bed_type=None,
        three_mf_name="out.3mf",
        output_dir=out_dir,
        model_paths=[m1],
        transform={"rotate_z": 180},
    )
    assert argv_rz[argv_rz.index("--rotate") + 1] == "180"
    assert "--ensure-on-bed" not in argv_rz

    argv_orient_t = server.build_slice_argv(
        studio_bin=bin_path,
        datadir=tmp_path / "data",
        machine_path=m_path,
        process_path=p_path,
        filaments_arg="f.json",
        bed_type=None,
        three_mf_name="out.3mf",
        output_dir=out_dir,
        model_paths=[m1],
        transform={"orient": True},
    )
    assert argv_orient_t[argv_orient_t.index("--orient") + 1] == "1"

    argv_orient_f = server.build_slice_argv(
        studio_bin=bin_path,
        datadir=tmp_path / "data",
        machine_path=m_path,
        process_path=p_path,
        filaments_arg="f.json",
        bed_type=None,
        three_mf_name="out.3mf",
        output_dir=out_dir,
        model_paths=[m1],
        transform={"orient": False},
    )
    assert argv_orient_f[argv_orient_f.index("--orient") + 1] == "0"

    argv_arrange_t = server.build_slice_argv(
        studio_bin=bin_path,
        datadir=tmp_path / "data",
        machine_path=m_path,
        process_path=p_path,
        filaments_arg="f.json",
        bed_type=None,
        three_mf_name="out.3mf",
        output_dir=out_dir,
        model_paths=[m1],
        transform={"arrange": True},
    )
    assert argv_arrange_t[argv_arrange_t.index("--arrange") + 1] == "1"

    argv_arrange_f = server.build_slice_argv(
        studio_bin=bin_path,
        datadir=tmp_path / "data",
        machine_path=m_path,
        process_path=p_path,
        filaments_arg="f.json",
        bed_type=None,
        three_mf_name="out.3mf",
        output_dir=out_dir,
        model_paths=[m1],
        transform={"arrange": False},
    )
    assert argv_arrange_f[argv_arrange_f.index("--arrange") + 1] == "0"

    # Copies: single file
    argv_copies1 = server.build_slice_argv(
        studio_bin=bin_path,
        datadir=tmp_path / "data",
        machine_path=m_path,
        process_path=p_path,
        filaments_arg="f.json",
        bed_type=None,
        three_mf_name="out.3mf",
        output_dir=out_dir,
        model_paths=[m1],
        transform={"copies": 1},
    )
    assert argv_copies1[argv_copies1.index("--clone-objects") + 1] == "1"
    assert "--arrange" not in argv_copies1

    argv_copies3 = server.build_slice_argv(
        studio_bin=bin_path,
        datadir=tmp_path / "data",
        machine_path=m_path,
        process_path=p_path,
        filaments_arg="f.json",
        bed_type=None,
        three_mf_name="out.3mf",
        output_dir=out_dir,
        model_paths=[m1],
        transform={"copies": 3},
    )
    assert argv_copies3[argv_copies3.index("--clone-objects") + 1] == "3"
    assert argv_copies3[argv_copies3.index("--arrange") + 1] == "1"

    # Copies: multiple files -> comma-separated
    argv_copies_multi = server.build_slice_argv(
        studio_bin=bin_path,
        datadir=tmp_path / "data",
        machine_path=m_path,
        process_path=p_path,
        filaments_arg="f.json",
        bed_type=None,
        three_mf_name="out.3mf",
        output_dir=out_dir,
        model_paths=[m1, m2],
        transform={"copies": 4},
    )
    assert argv_copies_multi[argv_copies_multi.index("--clone-objects") + 1] == "4,4"
    assert argv_copies_multi[argv_copies_multi.index("--arrange") + 1] == "1"

    # Combined transform
    tf = {
        "scale": 1.5,
        "rotate_z": 45,
        "rotate_x": 90,
        "rotate_y": 0,
        "orient": True,
        "arrange": True,
        "copies": 3,
    }
    argv_all = server.build_slice_argv(
        studio_bin=bin_path,
        datadir=tmp_path / "data",
        machine_path=m_path,
        process_path=p_path,
        filaments_arg="f.json",
        bed_type="Textured PEI Plate",
        three_mf_name="out.3mf",
        output_dir=out_dir,
        model_paths=[m1],
        transform=tf,
    )
    assert argv_all[argv_all.index("--scale") + 1] == "1.5"
    assert argv_all[argv_all.index("--rotate-x") + 1] == "90"
    assert argv_all[argv_all.index("--rotate-y") + 1] == "0"
    assert argv_all[argv_all.index("--rotate") + 1] == "45"
    assert argv_all[argv_all.index("--orient") + 1] == "1"
    assert argv_all[argv_all.index("--arrange") + 1] == "1"
    assert argv_all[argv_all.index("--clone-objects") + 1] == "3"
    assert argv_all[-1] == str(m1)


def test_build_slice_argv_object_filaments_and_assemble(tmp_path: Path):
    bin_path = tmp_path / "bin"
    m_path = tmp_path / "m.json"
    p_path = tmp_path / "p.json"
    out_dir = tmp_path / "out"
    m1 = tmp_path / "part1.stl"
    m2 = tmp_path / "part2.stl"

    # Default: no object_filaments, assemble=False
    argv_default = server.build_slice_argv(
        studio_bin=bin_path,
        datadir=tmp_path / "data",
        machine_path=m_path,
        process_path=p_path,
        filaments_arg="f1.json;f2.json",
        bed_type=None,
        three_mf_name="out.3mf",
        output_dir=out_dir,
        model_paths=[m1, m2],
    )
    assert "--load-filament-ids" not in argv_default
    assert "--assemble" not in argv_default
    assert argv_default[-2:] == [str(m1), str(m2)]

    # With object_filaments and assemble
    argv_multi = server.build_slice_argv(
        studio_bin=bin_path,
        datadir=tmp_path / "data",
        machine_path=m_path,
        process_path=p_path,
        filaments_arg="f1.json;f2.json",
        bed_type=None,
        three_mf_name="out.3mf",
        output_dir=out_dir,
        model_paths=[m1, m2],
        object_filaments=[1, 2],
        assemble=True,
    )
    assert "--assemble" in argv_multi
    assert "--load-filament-ids" in argv_multi
    idx = argv_multi.index("--load-filament-ids")
    assert argv_multi[idx + 1] == "1,2"
    # Ensure options precede model paths
    assert argv_multi[-2:] == [str(m1), str(m2)]


# ---------------------------------------------------------------------------
# Unit tests: validation in slice_model
# ---------------------------------------------------------------------------


def test_slice_model_validates_empty_model_paths():
    with pytest.raises(ValueError, match="model_paths cannot be empty"):
        server.slice_model(
            model_paths=[],
            machine="m",
            process="p",
            filaments=["f"],
        )


def test_slice_model_validates_nonexistent_model(tmp_path: Path):
    missing = tmp_path / "does_not_exist.stl"
    with pytest.raises(FileNotFoundError, match="Model file not found"):
        server.slice_model(
            model_paths=[str(missing)],
            machine="m",
            process="p",
            filaments=["f"],
        )


def test_slice_model_validates_directory_as_model(tmp_path: Path):
    d = tmp_path / "not_a_file.stl"
    d.mkdir()
    with pytest.raises(ValueError, match="not a regular file"):
        server.slice_model(
            model_paths=[str(d)],
            machine="m",
            process="p",
            filaments=["f"],
        )


def test_slice_model_validates_unsupported_extension(tmp_path: Path):
    f = tmp_path / "model.txt"
    f.write_text("dummy")
    with pytest.raises(ValueError, match="Unsupported extension"):
        server.slice_model(
            model_paths=[str(f)],
            machine="m",
            process="p",
            filaments=["f"],
        )


def test_slice_model_validates_empty_filaments(tmp_path: Path):
    model = tmp_path / "part.stl"
    model.write_text("solid")
    with pytest.raises(ValueError, match="filaments list cannot be empty"):
        server.slice_model(
            model_paths=[str(model)],
            machine="m",
            process="p",
            filaments=[],
        )


def test_slice_model_exactly_one_rule(tmp_path: Path):
    model = tmp_path / "part.stl"
    model.write_text("solid")

    # Neither provided
    with pytest.raises(ValueError, match="Exactly one of 'filaments' or 'slots' must be provided"):
        server.slice_model(
            model_paths=[str(model)],
            machine="m",
            process="p",
            filaments=None,
            slots=None,
        )

    # Both provided
    with pytest.raises(ValueError, match="Exactly one of 'filaments' or 'slots' must be provided"):
        server.slice_model(
            model_paths=[str(model)],
            machine="m",
            process="p",
            filaments=["Bambu PLA Basic @BBL P2S"],
            slots=["A1"],
        )

    # Empty slots list
    with pytest.raises(ValueError, match="slots list cannot be empty"):
        server.slice_model(
            model_paths=[str(model)],
            machine="m",
            process="p",
            slots=[],
        )


def test_color_validation(tmp_path: Path):
    model = tmp_path / "part.stl"
    model.write_text("solid")

    # Valid hex color checks
    assert server._validate_hex_color("#161616") == "#161616"
    assert server._validate_hex_color("#ffffff") == "#FFFFFF"
    assert server._validate_hex_color("#AbCdEf") == "#ABCDEF"

    # Invalid formats
    for bad in ["161616", "#123", "#1234567", "#GGGGGG", "red", ""]:
        with pytest.raises(ValueError, match="Expected '#RRGGBB' hex format"):
            server._validate_hex_color(bad)

    with pytest.raises(ValueError, match="Color must be a string"):
        server._validate_hex_color(123456)  # type: ignore

    # filament_colors length mismatch
    with pytest.raises(ValueError, match=r"filament_colors length \(2\) must match filaments length \(1\)"):
        server.slice_model(
            model_paths=[str(model)],
            machine="m",
            process="p",
            filaments=["Bambu PLA Basic @BBL P2S"],
            filament_colors=["#161616", "#FFFFFF"],
        )

    # slots + filament_colors forbidden
    with pytest.raises(ValueError, match="filament_colors cannot be used with slots"):
        server.slice_model(
            model_paths=[str(model)],
            machine="m",
            process="p",
            slots=["A1"],
            filament_colors=["#161616"],
        )


def test_slot_preset_resolution_preference_hit(tmp_path: Path):
    manifest = [
        {"type": "filament", "name": "Generic PETG 333", "file": "filament/1.json"},
        {"type": "filament", "name": "Generic PETG @BBL P2S", "file": "filament/2.json"},
    ]
    profiles = tmp_path / "profiles"
    (profiles / "filament").mkdir(parents=True)
    (profiles / "filament" / "1.json").write_text(
        json.dumps({"filament_id": "GFG99", "compatible_printers": ["Bambu Lab P2S 0.4 nozzle"]})
    )
    (profiles / "filament" / "2.json").write_text(
        json.dumps({"filament_id": "GFG99", "compatible_printers": ["Bambu Lab P2S 0.4 nozzle"]})
    )

    tray = {"filament_id": "GFG99", "material": "PETG", "color": "#161616"}
    preferences = {"GFG99": "Generic PETG 333"}

    res = server.resolve_tray_preset(
        slot="A1",
        tray=tray,
        machine="Bambu Lab P2S 0.4 nozzle",
        manifest=manifest,
        profiles_dir=profiles,
        preferences=preferences,
    )
    assert res == "Generic PETG 333"


def test_slot_preset_resolution_preference_ignored_incompatible_or_unknown(tmp_path: Path):
    manifest = [
        {"type": "filament", "name": "Generic PETG 333", "file": "filament/1.json"},
        {"type": "filament", "name": "Generic PETG X1C", "file": "filament/2.json"},
    ]
    profiles = tmp_path / "profiles"
    (profiles / "filament").mkdir(parents=True)
    (profiles / "filament" / "1.json").write_text(
        json.dumps({"filament_id": "GFG99", "compatible_printers": ["Bambu Lab P2S 0.4 nozzle"]})
    )
    (profiles / "filament" / "2.json").write_text(
        json.dumps({"filament_id": "GFG99", "compatible_printers": ["Bambu Lab X1 Carbon 0.4 nozzle"]})
    )

    tray = {"filament_id": "GFG99", "material": "PETG", "color": "#161616"}

    # 1. Unknown preset in preference -> ignored, falls through to single compatible candidate
    res1 = server.resolve_tray_preset(
        slot="A1",
        tray=tray,
        machine="Bambu Lab P2S 0.4 nozzle",
        manifest=manifest,
        profiles_dir=profiles,
        preferences={"GFG99": "Nonexistent Preset"},
    )
    assert res1 == "Generic PETG 333"

    # 2. Incompatible preset in preference -> ignored, falls through to single compatible candidate
    res2 = server.resolve_tray_preset(
        slot="A1",
        tray=tray,
        machine="Bambu Lab P2S 0.4 nozzle",
        manifest=manifest,
        profiles_dir=profiles,
        preferences={"GFG99": "Generic PETG X1C"},
    )
    assert res2 == "Generic PETG 333"


def test_slot_preset_resolution_single_candidate(tmp_path: Path):
    manifest = [
        {"type": "filament", "name": "Bambu ABS @BBL P2S", "file": "filament/abs.json"},
    ]
    profiles = tmp_path / "profiles"
    (profiles / "filament").mkdir(parents=True)
    (profiles / "filament" / "abs.json").write_text(
        json.dumps({"filament_id": "GFB00", "compatible_printers": ["Bambu Lab P2S 0.4 nozzle"]})
    )

    tray = {"filament_id": "GFB00", "material": "ABS", "color": "#000000"}
    res = server.resolve_tray_preset(
        slot="A1",
        tray=tray,
        machine="Bambu Lab P2S 0.4 nozzle",
        manifest=manifest,
        profiles_dir=profiles,
        preferences={},
    )
    assert res == "Bambu ABS @BBL P2S"


def test_slot_preset_resolution_ambiguous_error_lists_names(tmp_path: Path):
    manifest = [
        {"type": "filament", "name": "Generic PETG 333", "file": "filament/1.json"},
        {"type": "filament", "name": "Generic PETG Flow Rate Calibrated", "file": "filament/2.json"},
    ]
    profiles = tmp_path / "profiles"
    (profiles / "filament").mkdir(parents=True)
    (profiles / "filament" / "1.json").write_text(
        json.dumps({"filament_id": "GFG99", "compatible_printers": ["Bambu Lab P2S 0.4 nozzle"]})
    )
    (profiles / "filament" / "2.json").write_text(
        json.dumps({"filament_id": "GFG99", "compatible_printers": ["Bambu Lab P2S 0.4 nozzle"]})
    )

    tray = {"filament_id": "GFG99", "material": "PETG", "color": "#161616"}
    with pytest.raises(ValueError) as excinfo:
        server.resolve_tray_preset(
            slot="A1",
            tray=tray,
            machine="Bambu Lab P2S 0.4 nozzle",
            manifest=manifest,
            profiles_dir=profiles,
            preferences={},
        )
    msg = str(excinfo.value)
    assert "Multiple candidate presets for slot 'A1' with filament_id 'GFG99'" in msg
    assert "Generic PETG 333" in msg
    assert "Generic PETG Flow Rate Calibrated" in msg
    assert "Pass 'filaments' explicitly or add a preference" in msg


def test_slot_preset_resolution_material_fallback(tmp_path: Path):
    manifest = [
        {"type": "filament", "name": "Generic HIPS @BBL P2S", "file": "filament/hips.json"},
        {"type": "filament", "name": "Bambu TPU 90A @BBL P2S", "file": "filament/tpu1.json"},
        {"type": "filament", "name": "Generic TPU @BBL P2S", "file": "filament/tpu2.json"},
    ]
    profiles = tmp_path / "profiles"
    (profiles / "filament").mkdir(parents=True)
    (profiles / "filament" / "hips.json").write_text(
        json.dumps({"filament_id": "", "filament_type": ["HIPS"], "compatible_printers": ["Bambu Lab P2S 0.4 nozzle"]})
    )
    (profiles / "filament" / "tpu1.json").write_text(
        json.dumps({"filament_id": "", "filament_type": ["TPU"], "compatible_printers": ["Bambu Lab P2S 0.4 nozzle"]})
    )
    (profiles / "filament" / "tpu2.json").write_text(
        json.dumps({"filament_id": "", "filament_type": ["TPU"], "compatible_printers": ["Bambu Lab P2S 0.4 nozzle"]})
    )

    # 1. Single candidate material fallback
    tray_hips = {"filament_id": "", "material": "HIPS", "color": "#FFFFFF"}
    res = server.resolve_tray_preset(
        slot="A2",
        tray=tray_hips,
        machine="Bambu Lab P2S 0.4 nozzle",
        manifest=manifest,
        profiles_dir=profiles,
        preferences={},
    )
    assert res == "Generic HIPS @BBL P2S"

    # 2. Ambiguous material fallback
    tray_tpu = {"filament_id": "", "material": "TPU", "color": "#000000"}
    with pytest.raises(ValueError) as excinfo:
        server.resolve_tray_preset(
            slot="A3",
            tray=tray_tpu,
            machine="Bambu Lab P2S 0.4 nozzle",
            manifest=manifest,
            profiles_dir=profiles,
            preferences={},
        )
    assert "Multiple candidate presets for slot 'A3' matching material 'TPU'" in str(excinfo.value)
    assert "Bambu TPU 90A @BBL P2S" in str(excinfo.value)
    assert "Generic TPU @BBL P2S" in str(excinfo.value)

    # 3. No candidate for unknown material
    tray_unob = {"filament_id": "", "material": "Unobtainium", "color": "#000000"}
    with pytest.raises(ValueError, match="No filament preset found for slot 'A4'"):
        server.resolve_tray_preset(
            slot="A4",
            tray=tray_unob,
            machine="Bambu Lab P2S 0.4 nozzle",
            manifest=manifest,
            profiles_dir=profiles,
            preferences={},
        )


def test_slice_model_unknown_slot(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    fake_report = {
        "print": {
            "gcode_state": "IDLE",
            "mc_percent": 0,
            "ams": {
                "tray_now": "0",
                "ams": [
                    {
                        "id": "0",
                        "tray": [
                            {"id": "0", "tray_type": "PETG", "tray_color": "161616FF", "tray_info_idx": "GFG99"},
                            {"id": "3", "tray_type": "PETG", "tray_color": "FFFFFFFF", "tray_info_idx": "GFG99"},
                        ],
                    }
                ],
            },
        }
    }
    monkeypatch.setattr(server, "read_report", lambda settings, timeout=20: fake_report)
    monkeypatch.setenv("BAMBU_IP", "192.168.1.1")
    monkeypatch.setenv("BAMBU_SERIAL", "01P00000999")
    monkeypatch.setenv("BAMBU_ACCESS_CODE", "secret_pass")

    model = tmp_path / "part.stl"
    model.write_text("solid")

    with pytest.raises(ValueError) as excinfo:
        server.slice_model(
            model_paths=[str(model)],
            machine="Bambu Lab P2S 0.4 nozzle",
            process="0.20mm Standard @BBL P2S",
            slots=["B1"],
        )
    assert "Slot 'B1' is not available or empty. Available slots: ['A1', 'A4']" in str(excinfo.value)


def test_job_local_filament_json_gets_color_while_cached_preset_file_untouched(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    fake_profiles = tmp_path / "profiles"
    fake_profiles.mkdir()
    (fake_profiles / "machine").mkdir()
    (fake_profiles / "machine" / "1.json").write_text("{}")
    (fake_profiles / "process").mkdir()
    (fake_profiles / "process" / "1.json").write_text("{}")
    (fake_profiles / "filament").mkdir()
    preset_file = fake_profiles / "filament" / "generic_petg.json"
    preset_original_data = {"filament_id": "GFG99", "default_filament_colour": [""]}
    preset_file.write_text(json.dumps(preset_original_data))

    fake_manifest = [
        {"type": "machine", "name": "Bambu Lab P2S 0.4 nozzle", "file": "machine/1.json"},
        {"type": "process", "name": "0.20mm Standard @BBL P2S", "file": "process/1.json"},
        {"type": "filament", "name": "Generic PETG @BBL P2S", "file": "filament/generic_petg.json"},
    ]
    monkeypatch.setattr(server, "_get_presets", lambda refresh=False: (fake_profiles, fake_manifest))

    workdir = tmp_path / "workdir"
    monkeypatch.setenv("BAMBU_MCP_WORKDIR", str(workdir))

    # Mock subprocess.run to simulate slicer run producing result.json
    captured_argv = []

    def mock_run(argv, stdout, stderr, timeout, check):
        captured_argv.extend(argv)
        out_idx = argv.index("--outputdir")
        job_dir = Path(argv[out_idx + 1])
        (job_dir / "result.json").write_text(
            json.dumps({"return_code": 0, "sliced_plates": [{"total_predication": 100, "filaments": [{"total_used_g": 5}]}]})
        )
        return MagicMock(returncode=0)

    monkeypatch.setattr(subprocess, "run", mock_run)

    model = tmp_path / "cube.stl"
    model.write_text("solid")

    res = server.slice_model(
        model_paths=[str(model)],
        machine="Bambu Lab P2S 0.4 nozzle",
        process="0.20mm Standard @BBL P2S",
        filaments=["Generic PETG @BBL P2S"],
        filament_colors=["#161616"],
    )

    job_dir = Path(res["job_dir"])
    job_filament_files = list(job_dir.glob("filament_0_*.json"))
    assert len(job_filament_files) == 1
    job_f_data = json.loads(job_filament_files[0].read_text())
    assert job_f_data["filament_colour"] == ["#161616"]
    assert job_f_data["default_filament_colour"] == ["#161616"]

    # Verify cached preset file was NOT modified
    cached_data = json.loads(preset_file.read_text())
    assert cached_data == preset_original_data
    assert "filament_colour" not in cached_data
    assert cached_data["default_filament_colour"] == [""]

    assert res["slot_mapping"] == []
    assert res["filament_colors"] == ["#161616"]


def test_slice_model_slot_without_color_preserves_preset_color(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    fake_profiles = tmp_path / "profiles"
    fake_profiles.mkdir()
    (fake_profiles / "machine").mkdir()
    (fake_profiles / "machine" / "1.json").write_text("{}")
    (fake_profiles / "process").mkdir()
    (fake_profiles / "process" / "1.json").write_text("{}")
    (fake_profiles / "filament").mkdir()
    preset_file = fake_profiles / "filament" / "generic_petg.json"
    preset_original_data = {
        "filament_id": "GFG99",
        "default_filament_colour": ["#123456"],
        "filament_colour": ["#123456"],
    }
    preset_file.write_text(json.dumps(preset_original_data))

    fake_manifest = [
        {"type": "machine", "name": "Bambu Lab P2S 0.4 nozzle", "file": "machine/1.json"},
        {"type": "process", "name": "0.20mm Standard @BBL P2S", "file": "process/1.json"},
        {"type": "filament", "name": "Generic PETG @BBL P2S", "file": "filament/generic_petg.json"},
    ]
    monkeypatch.setattr(server, "_get_presets", lambda refresh=False: (fake_profiles, fake_manifest))
    workdir = tmp_path / "workdir"
    monkeypatch.setenv("BAMBU_MCP_WORKDIR", str(workdir))

    fake_ams_state = {
        "observed_at": "2026-10-23T20:00:00Z",
        "trays": [
            {
                "label": "A1",
                "unit": 0,
                "slot": 0,
                "material": "PETG",
                "name": "PETG Basic",
                "color": None,
                "remaining_pct": 80,
                "active": False,
                "filament_id": "GFG99",
            }
        ],
    }
    monkeypatch.setattr(server, "get_ams_state", lambda timeout=20: fake_ams_state)

    captured_argv = []

    def mock_run(argv, stdout, stderr, timeout, check):
        captured_argv.extend(argv)
        out_idx = argv.index("--outputdir")
        job_dir = Path(argv[out_idx + 1])
        (job_dir / "result.json").write_text(
            json.dumps({"return_code": 0, "sliced_plates": [{"total_predication": 100, "filaments": [{"total_used_g": 5}]}]})
        )
        return MagicMock(returncode=0)

    monkeypatch.setattr(subprocess, "run", mock_run)

    model = tmp_path / "cube.stl"
    model.write_text("solid")

    res = server.slice_model(
        model_paths=[str(model)],
        machine="Bambu Lab P2S 0.4 nozzle",
        process="0.20mm Standard @BBL P2S",
        slots=["A1"],
    )

    job_dir = Path(res["job_dir"])
    job_filament_files = list(job_dir.glob("filament_0_*.json"))
    assert len(job_filament_files) == 0

    load_fil_idx = captured_argv.index("--load-filaments")
    assert captured_argv[load_fil_idx + 1] == str(preset_file)

    assert res["slot_mapping"] == [
        {
            "slot": "A1",
            "filament_id": "GFG99",
            "preset": "Generic PETG @BBL P2S",
            "color": None,
        }
    ]
    assert res["filament_colors"] == [None]

    job_info = json.loads((job_dir / "job_info.json").read_text())
    assert job_info["slot_mapping"][0]["color"] is None

    read_res = server.get_slice_result(str(job_dir))
    assert read_res["slot_mapping"] == res["slot_mapping"]
    assert read_res["filament_colors"] == [None]


def test_slice_model_validates_bed_type(tmp_path: Path):
    model = tmp_path / "part.stl"
    model.write_text("solid")
    with pytest.raises(ValueError, match="Invalid bed_type 'Glass Bed'"):
        server.slice_model(
            model_paths=[str(model)],
            machine="m",
            process="p",
            filaments=["f"],
            bed_type="Glass Bed",
        )


def test_slice_model_default_bed_type(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    assert server.DEFAULT_BED_TYPE == "Textured PEI Plate"

    captured_argv = []

    def mock_run(argv, *args, **kwargs):
        captured_argv.extend(argv)
        out_dir = Path(argv[argv.index("--outputdir") + 1])
        (out_dir / "result.json").write_text(json.dumps({"return_code": 0}))
        (out_dir / "output.3mf").write_bytes(b"dummy 3mf")
        return MagicMock(returncode=0)

    monkeypatch.setattr(server.subprocess, "run", mock_run)
    monkeypatch.setattr(server, "get_studio_bin", lambda: tmp_path / "BambuStudio")

    fake_profiles = tmp_path / "profiles"
    (fake_profiles / "machine").mkdir(parents=True)
    (fake_profiles / "machine" / "1.json").write_text(json.dumps({"name": "m"}))
    (fake_profiles / "process").mkdir(parents=True)
    (fake_profiles / "process" / "1.json").write_text(json.dumps({"name": "p"}))
    (fake_profiles / "filament").mkdir(parents=True)
    (fake_profiles / "filament" / "1.json").write_text(json.dumps({"name": "f"}))

    manifest = [
        {"type": "machine", "name": "m", "file": "machine/1.json"},
        {"type": "process", "name": "p", "file": "process/1.json"},
        {"type": "filament", "name": "f", "file": "filament/1.json"},
    ]
    monkeypatch.setattr(server, "_get_presets", lambda: (fake_profiles, manifest))

    model = tmp_path / "part.stl"
    model.write_text("solid")

    res = server.slice_model(
        model_paths=[str(model)],
        machine="m",
        process="p",
        filaments=["f"],
        bed_type=None,
    )
    assert "--curr-bed-type" in captured_argv
    idx = captured_argv.index("--curr-bed-type")
    assert captured_argv[idx + 1] == "Textured PEI Plate"
    job_info = json.loads((Path(res["job_dir"]) / "job_info.json").read_text())
    assert job_info["bed_type"] == "Textured PEI Plate"


def test_slice_model_unknown_preset_and_close_matches(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    fake_profiles = tmp_path / "profiles"
    fake_profiles.mkdir()
    (fake_profiles / "machine").mkdir()
    (fake_profiles / "machine" / "1.json").write_text("{}")
    (fake_profiles / "process").mkdir()
    (fake_profiles / "process" / "1.json").write_text("{}")
    (fake_profiles / "filament").mkdir()
    (fake_profiles / "filament" / "1.json").write_text("{}")

    fake_manifest = [
        {"type": "machine", "name": "Bambu Lab P2S 0.4 nozzle", "file": "machine/1.json"},
        {"type": "process", "name": "0.20mm Standard @BBL P2S", "file": "process/1.json"},
        {"type": "filament", "name": "Bambu PLA Basic @BBL P2S", "file": "filament/1.json"},
    ]

    monkeypatch.setattr(server, "_get_presets", lambda refresh=False: (fake_profiles, fake_manifest))

    model = tmp_path / "cube.stl"
    model.write_text("solid")

    # Unknown machine with typo -> suggests close match
    with pytest.raises(ValueError) as excinfo:
        server.slice_model(
            model_paths=[str(model)],
            machine="Bambu Lab P2S 0.4 noz",
            process="0.20mm Standard @BBL P2S",
            filaments=["Bambu PLA Basic @BBL P2S"],
        )
    assert "No machine preset named 'Bambu Lab P2S 0.4 noz'" in str(excinfo.value)
    assert "Bambu Lab P2S 0.4 nozzle" in str(excinfo.value)

    # Wrong preset type (request machine name for process)
    with pytest.raises(ValueError) as excinfo2:
        server.slice_model(
            model_paths=[str(model)],
            machine="Bambu Lab P2S 0.4 nozzle",
            process="Bambu Lab P2S 0.4 nozzle",
            filaments=["Bambu PLA Basic @BBL P2S"],
        )
    assert "No process preset named 'Bambu Lab P2S 0.4 nozzle'" in str(excinfo2.value)


def test_slice_model_validates_process_overrides(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    fake_profiles = tmp_path / "profiles"
    fake_profiles.mkdir()
    (fake_profiles / "machine").mkdir()
    (fake_profiles / "machine" / "1.json").write_text("{}")
    (fake_profiles / "process").mkdir()
    (fake_profiles / "process" / "1.json").write_text(json.dumps({"wall_loops": "2"}))
    (fake_profiles / "filament").mkdir()
    (fake_profiles / "filament" / "1.json").write_text("{}")

    fake_manifest = [
        {"type": "machine", "name": "Bambu Lab P2S 0.4 nozzle", "file": "machine/1.json"},
        {"type": "process", "name": "0.20mm Standard @BBL P2S", "file": "process/1.json"},
        {"type": "filament", "name": "Bambu PLA Basic @BBL P2S", "file": "filament/1.json"},
    ]

    monkeypatch.setattr(server, "_get_presets", lambda refresh=False: (fake_profiles, fake_manifest))
    monkeypatch.setenv("BAMBU_MCP_WORKDIR", str(tmp_path / "workdir"))

    model = tmp_path / "cube.stl"
    model.write_text("solid")

    with pytest.raises(ValueError, match="Unknown setting 'invalid_key'"):
        server.slice_model(
            model_paths=[str(model)],
            machine="Bambu Lab P2S 0.4 nozzle",
            process="0.20mm Standard @BBL P2S",
            filaments=["Bambu PLA Basic @BBL P2S"],
            process_overrides={"invalid_key": 123},
        )


def test_slice_model_with_process_overrides_mock_run(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    fake_profiles = tmp_path / "profiles"
    fake_profiles.mkdir()
    (fake_profiles / "machine").mkdir()
    (fake_profiles / "machine" / "1.json").write_text("{}")
    (fake_profiles / "process").mkdir()
    (fake_profiles / "process" / "1.json").write_text(json.dumps({"wall_loops": "2", "sparse_infill_density": "15%"}))
    (fake_profiles / "filament").mkdir()
    (fake_profiles / "filament" / "1.json").write_text("{}")

    fake_manifest = [
        {"type": "machine", "name": "Bambu Lab P2S 0.4 nozzle", "file": "machine/1.json"},
        {"type": "process", "name": "0.20mm Standard @BBL P2S", "file": "process/1.json"},
        {"type": "filament", "name": "Bambu PLA Basic @BBL P2S", "file": "filament/1.json"},
    ]

    monkeypatch.setattr(server, "_get_presets", lambda refresh=False: (fake_profiles, fake_manifest))
    workdir = tmp_path / "workdir"
    monkeypatch.setenv("BAMBU_MCP_WORKDIR", str(workdir))

    model = tmp_path / "cube.stl"
    model.write_text("solid")

    captured_argv = []

    def mock_subprocess_run(argv, stdout=None, stderr=None, timeout=None, check=False):
        captured_argv.extend(argv)
        out_idx = argv.index("--outputdir")
        job_dir = Path(argv[out_idx + 1])
        (job_dir / "result.json").write_text(json.dumps({"return_code": 0, "sliced_plates": []}))
        (job_dir / "cube.3mf").write_text("dummy 3mf")
        return subprocess.CompletedProcess(argv, returncode=0, stdout=b"", stderr=b"")

    monkeypatch.setattr(subprocess, "run", mock_subprocess_run)

    overrides = {"wall_loops": 4, "sparse_infill_density": "30%"}
    res = server.slice_model(
        model_paths=[str(model)],
        machine="Bambu Lab P2S 0.4 nozzle",
        process="0.20mm Standard @BBL P2S",
        filaments=["Bambu PLA Basic @BBL P2S"],
        name="cube",
        process_overrides=overrides,
    )

    job_dir = Path(res["job_dir"])
    override_process_path = job_dir / "process.json"
    assert override_process_path.exists()
    saved_proc = json.loads(override_process_path.read_text())
    assert saved_proc["wall_loops"] == "4"
    assert saved_proc["sparse_infill_density"] == "30%"

    load_settings_idx = captured_argv.index("--load-settings")
    settings_arg = captured_argv[load_settings_idx + 1]
    assert str(override_process_path) in settings_arg

    assert res["process_overrides"] == overrides


def test_transform_validation_errors(tmp_path: Path):
    m = tmp_path / "model.stl"
    m.write_text("solid")

    # Unknown key -> ValueError listing allowed keys
    with pytest.raises(ValueError, match="Unknown transform keys:.*Allowed keys:"):
        server.slice_model(
            model_paths=[str(m)],
            machine="m",
            process="p",
            filaments=["f"],
            transform={"unknown_key": 1},
        )

    with pytest.raises(ValueError, match="Unknown transform keys:.*Allowed keys:"):
        server.slice_model(
            model_paths=[str(m)],
            machine="m",
            process="p",
            filaments=["f"],
            transform={"repetitions": 2},
        )

    # Scale range and type
    for bad_scale in (0, -0.5, -5, 10.1, 15, "1.5", True, False):
        with pytest.raises(ValueError, match="'scale'"):
            server.slice_model(
                model_paths=[str(m)],
                machine="m",
                process="p",
                filaments=["f"],
                transform={"scale": bad_scale},
            )

    # Angle range and type
    for key in ("rotate_x", "rotate_y", "rotate_z"):
        for bad_angle in (-361, 361, 500, "90", True, False):
            with pytest.raises(ValueError, match=key):
                server.slice_model(
                    model_paths=[str(m)],
                    machine="m",
                    process="p",
                    filaments=["f"],
                    transform={key: bad_angle},
                )

    # Orient & Arrange must be bool
    for key in ("orient", "arrange"):
        for bad_bool in (1, 0, "true", "yes", 1.0):
            with pytest.raises(ValueError, match=key):
                server.slice_model(
                    model_paths=[str(m)],
                    machine="m",
                    process="p",
                    filaments=["f"],
                    transform={key: bad_bool},
                )

    # Copies range and type
    for bad_copies in (0, -1, 51, 100, 2.5, True, False, "3"):
        with pytest.raises(ValueError, match="'copies'"):
            server.slice_model(
                model_paths=[str(m)],
                machine="m",
                process="p",
                filaments=["f"],
                transform={"copies": bad_copies},
            )

    # Copies > 1 with arrange=False
    with pytest.raises(ValueError, match="Cannot disable arrangement"):
        server.slice_model(
            model_paths=[str(m)],
            machine="m",
            process="p",
            filaments=["f"],
            transform={"copies": 2, "arrange": False},
        )

    # .3mf model with copies > 1
    m3mf = tmp_path / "model.3mf"
    m3mf.write_text("3mf content")
    with pytest.raises(ValueError, match="Cannot duplicate .3mf models with 'copies'"):
        server.slice_model(
            model_paths=[str(m3mf)],
            machine="m",
            process="p",
            filaments=["f"],
            transform={"copies": 2},
        )


def test_slice_model_transform_persistence(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    fake_profiles = tmp_path / "profiles"
    fake_profiles.mkdir()
    (fake_profiles / "machine").mkdir()
    (fake_profiles / "machine" / "1.json").write_text("{}")
    (fake_profiles / "process").mkdir()
    (fake_profiles / "process" / "1.json").write_text("{}")
    (fake_profiles / "filament").mkdir()
    (fake_profiles / "filament" / "1.json").write_text("{}")

    fake_manifest = [
        {"type": "machine", "name": "Bambu Lab P2S 0.4 nozzle", "file": "machine/1.json"},
        {"type": "process", "name": "0.20mm Standard @BBL P2S", "file": "process/1.json"},
        {"type": "filament", "name": "Bambu PLA Basic @BBL P2S", "file": "filament/1.json"},
    ]

    monkeypatch.setattr(server, "_get_presets", lambda refresh=False: (fake_profiles, fake_manifest))
    workdir = tmp_path / "workdir"
    monkeypatch.setenv("BAMBU_MCP_WORKDIR", str(workdir))

    model = tmp_path / "cube.stl"
    model.write_text("solid")

    captured_argv = []

    def mock_subprocess_run(argv, stdout=None, stderr=None, timeout=None, check=False):
        captured_argv.clear()
        captured_argv.extend(argv)
        out_idx = argv.index("--outputdir")
        job_dir = Path(argv[out_idx + 1])
        (job_dir / "result.json").write_text(json.dumps({"return_code": 0, "sliced_plates": []}))
        (job_dir / "cube.3mf").write_text("dummy 3mf")
        return subprocess.CompletedProcess(argv, returncode=0, stdout=b"", stderr=b"")

    monkeypatch.setattr(subprocess, "run", mock_subprocess_run)

    tf = {"scale": 1.5, "rotate_z": 45, "copies": 2}
    res = server.slice_model(
        model_paths=[str(model)],
        machine="Bambu Lab P2S 0.4 nozzle",
        process="0.20mm Standard @BBL P2S",
        filaments=["Bambu PLA Basic @BBL P2S"],
        name="cube",
        transform=tf,
    )

    assert res["transform"] == tf
    job_dir = Path(res["job_dir"])
    job_info = json.loads((job_dir / "job_info.json").read_text())
    assert job_info["transform"] == tf

    # Verify get_slice_result returns transform
    re_res = server.get_slice_result(str(job_dir))
    assert re_res["transform"] == tf

    # Verify captured argv had the flags
    assert "--scale" in captured_argv
    assert captured_argv[captured_argv.index("--scale") + 1] == "1.5"
    assert "--rotate" in captured_argv
    assert captured_argv[captured_argv.index("--rotate") + 1] == "45"
    assert "--clone-objects" in captured_argv
    assert captured_argv[captured_argv.index("--clone-objects") + 1] == "2"
    assert "--arrange" in captured_argv

    # Now verify default when transform is None
    res_none = server.slice_model(
        model_paths=[str(model)],
        machine="Bambu Lab P2S 0.4 nozzle",
        process="0.20mm Standard @BBL P2S",
        filaments=["Bambu PLA Basic @BBL P2S"],
        name="cube",
    )
    assert res_none["transform"] == {}
    re_none = server.get_slice_result(res_none["job_dir"])
    assert re_none["transform"] == {}

    read_res = server.get_slice_result(str(job_dir))
    assert read_res["transform"] == tf


def test_slice_model_object_filaments_validation(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    fake_profiles = tmp_path / "profiles"
    fake_profiles.mkdir()
    (fake_profiles / "machine").mkdir()
    (fake_profiles / "machine" / "1.json").write_text("{}")
    (fake_profiles / "process").mkdir()
    (fake_profiles / "process" / "1.json").write_text("{}")
    (fake_profiles / "filament").mkdir()
    (fake_profiles / "filament" / "1.json").write_text("{}")

    fake_manifest = [
        {"type": "machine", "name": "Bambu Lab P2S 0.4 nozzle", "file": "machine/1.json"},
        {"type": "process", "name": "0.20mm Standard @BBL P2S", "file": "process/1.json"},
        {"type": "filament", "name": "Bambu PLA Basic @BBL P2S", "file": "filament/1.json"},
    ]
    monkeypatch.setattr(server, "_get_presets", lambda refresh=False: (fake_profiles, fake_manifest))
    monkeypatch.setenv("BAMBU_MCP_WORKDIR", str(tmp_path / "workdir"))

    m1 = tmp_path / "p1.stl"
    m2 = tmp_path / "p2.stl"
    m3mf = tmp_path / "p3.3mf"
    m1.write_text("solid")
    m2.write_text("solid")
    m3mf.write_text("solid")

    # Not a list
    with pytest.raises(ValueError, match="object_filaments must be a list of integers or None"):
        server.slice_model(
            model_paths=[str(m1)],
            machine="Bambu Lab P2S 0.4 nozzle",
            process="0.20mm Standard @BBL P2S",
            filaments=["Bambu PLA Basic @BBL P2S"],
            object_filaments="1",  # type: ignore
        )

    # List with boolean/non-int
    with pytest.raises(ValueError, match="object_filaments must be a list of integers or None"):
        server.slice_model(
            model_paths=[str(m1)],
            machine="Bambu Lab P2S 0.4 nozzle",
            process="0.20mm Standard @BBL P2S",
            filaments=["Bambu PLA Basic @BBL P2S"],
            object_filaments=[True],  # type: ignore
        )

    # Length mismatch
    with pytest.raises(ValueError, match=r"object_filaments length \(2\) must match model_paths length \(1\)"):
        server.slice_model(
            model_paths=[str(m1)],
            machine="Bambu Lab P2S 0.4 nozzle",
            process="0.20mm Standard @BBL P2S",
            filaments=["Bambu PLA Basic @BBL P2S"],
            object_filaments=[1, 2],
        )

    # Index out of range (< 1)
    with pytest.raises(ValueError, match=r"object_filaments index 0 out of range \[1, 1\]"):
        server.slice_model(
            model_paths=[str(m1)],
            machine="Bambu Lab P2S 0.4 nozzle",
            process="0.20mm Standard @BBL P2S",
            filaments=["Bambu PLA Basic @BBL P2S"],
            object_filaments=[0],
        )

    # Index out of range (> len(filaments))
    with pytest.raises(ValueError, match=r"object_filaments index 2 out of range \[1, 1\]"):
        server.slice_model(
            model_paths=[str(m1)],
            machine="Bambu Lab P2S 0.4 nozzle",
            process="0.20mm Standard @BBL P2S",
            filaments=["Bambu PLA Basic @BBL P2S"],
            object_filaments=[2],
        )

    # object_filaments on .3mf file
    with pytest.raises(ValueError, match="Cannot specify 'object_filaments' with .3mf models"):
        server.slice_model(
            model_paths=[str(m3mf)],
            machine="Bambu Lab P2S 0.4 nozzle",
            process="0.20mm Standard @BBL P2S",
            filaments=["Bambu PLA Basic @BBL P2S"],
            object_filaments=[1],
        )


def test_slice_model_assemble_validation(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    fake_profiles = tmp_path / "profiles"
    fake_profiles.mkdir()
    (fake_profiles / "machine").mkdir()
    (fake_profiles / "machine" / "1.json").write_text("{}")
    (fake_profiles / "process").mkdir()
    (fake_profiles / "process" / "1.json").write_text("{}")
    (fake_profiles / "filament").mkdir()
    (fake_profiles / "filament" / "1.json").write_text("{}")

    fake_manifest = [
        {"type": "machine", "name": "Bambu Lab P2S 0.4 nozzle", "file": "machine/1.json"},
        {"type": "process", "name": "0.20mm Standard @BBL P2S", "file": "process/1.json"},
        {"type": "filament", "name": "Bambu PLA Basic @BBL P2S", "file": "filament/1.json"},
    ]
    monkeypatch.setattr(server, "_get_presets", lambda refresh=False: (fake_profiles, fake_manifest))
    monkeypatch.setenv("BAMBU_MCP_WORKDIR", str(tmp_path / "workdir"))

    m1 = tmp_path / "p1.stl"
    m1.write_text("solid")

    # Not a boolean
    with pytest.raises(ValueError, match="assemble must be a boolean"):
        server.slice_model(
            model_paths=[str(m1)],
            machine="Bambu Lab P2S 0.4 nozzle",
            process="0.20mm Standard @BBL P2S",
            filaments=["Bambu PLA Basic @BBL P2S"],
            assemble="true",  # type: ignore
        )

    # assemble=True with transform.copies > 1
    with pytest.raises(ValueError, match="Cannot combine 'assemble' with transform 'copies' > 1"):
        server.slice_model(
            model_paths=[str(m1)],
            machine="Bambu Lab P2S 0.4 nozzle",
            process="0.20mm Standard @BBL P2S",
            filaments=["Bambu PLA Basic @BBL P2S"],
            transform={"copies": 2},
            assemble=True,
        )


def test_slice_model_object_filaments_persistence(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    fake_profiles = tmp_path / "profiles"
    fake_profiles.mkdir()
    (fake_profiles / "machine").mkdir()
    (fake_profiles / "machine" / "1.json").write_text("{}")
    (fake_profiles / "process").mkdir()
    (fake_profiles / "process" / "1.json").write_text("{}")
    (fake_profiles / "filament").mkdir()
    (fake_profiles / "filament" / "1.json").write_text("{}")
    (fake_profiles / "filament" / "2.json").write_text("{}")

    fake_manifest = [
        {"type": "machine", "name": "Bambu Lab P2S 0.4 nozzle", "file": "machine/1.json"},
        {"type": "process", "name": "0.20mm Standard @BBL P2S", "file": "process/1.json"},
        {"type": "filament", "name": "Bambu PLA Basic @BBL P2S", "file": "filament/1.json"},
        {"type": "filament", "name": "Generic PETG @BBL P2S", "file": "filament/2.json"},
    ]
    monkeypatch.setattr(server, "_get_presets", lambda refresh=False: (fake_profiles, fake_manifest))
    workdir = tmp_path / "workdir"
    monkeypatch.setenv("BAMBU_MCP_WORKDIR", str(workdir))

    m1 = tmp_path / "cube1.stl"
    m2 = tmp_path / "cube2.stl"
    m1.write_text("solid")
    m2.write_text("solid")

    captured_argv = []

    def mock_subprocess_run(argv, stdout=None, stderr=None, timeout=None, check=False):
        captured_argv.clear()
        captured_argv.extend(argv)
        out_idx = argv.index("--outputdir")
        job_dir = Path(argv[out_idx + 1])
        (job_dir / "result.json").write_text(json.dumps({"return_code": 0, "sliced_plates": []}))
        (job_dir / "cube.3mf").write_text("dummy 3mf")
        return subprocess.CompletedProcess(argv, returncode=0, stdout=b"", stderr=b"")

    monkeypatch.setattr(subprocess, "run", mock_subprocess_run)

    res = server.slice_model(
        model_paths=[str(m1), str(m2)],
        machine="Bambu Lab P2S 0.4 nozzle",
        process="0.20mm Standard @BBL P2S",
        filaments=["Bambu PLA Basic @BBL P2S", "Generic PETG @BBL P2S"],
        object_filaments=[1, 2],
        assemble=True,
        name="cube",
    )

    assert res["object_filaments"] == [1, 2]
    assert res["assemble"] is True
    job_dir = Path(res["job_dir"])
    job_info = json.loads((job_dir / "job_info.json").read_text())
    assert job_info["object_filaments"] == [1, 2]
    assert job_info["assemble"] is True

    # Check get_slice_result
    re_res = server.get_slice_result(str(job_dir))
    assert re_res["object_filaments"] == [1, 2]
    assert re_res["assemble"] is True

    # Check argv
    assert "--assemble" in captured_argv
    assert "--load-filament-ids" in captured_argv
    idx = captured_argv.index("--load-filament-ids")
    assert captured_argv[idx + 1] == "1,2"


# ---------------------------------------------------------------------------
# Unit tests: handoff_to_official_studio
# ---------------------------------------------------------------------------


def test_handoff_validates_extension(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("BAMBU_MCP_WORKDIR", str(tmp_path))
    not_3mf = tmp_path / "model.stl"
    not_3mf.write_text("data")

    with pytest.raises(ValueError, match="Only .3mf files are accepted"):
        server.handoff_to_official_studio(str(not_3mf))


def test_handoff_validates_file_exists(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("BAMBU_MCP_WORKDIR", str(tmp_path))
    missing = tmp_path / "missing.3mf"

    with pytest.raises(FileNotFoundError, match="File not found"):
        server.handoff_to_official_studio(str(missing))


def test_handoff_validates_path_under_workdir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    workdir = tmp_path / "workdir"
    workdir.mkdir()
    other_dir = tmp_path / "outside"
    other_dir.mkdir()
    outside_3mf = other_dir / "external.3mf"
    outside_3mf.write_text("3mf-content")

    monkeypatch.setenv("BAMBU_MCP_WORKDIR", str(workdir))

    with pytest.raises(ValueError, match="is not under BAMBU_MCP_WORKDIR"):
        server.handoff_to_official_studio(str(outside_3mf))


def test_handoff_success_mock_launcher(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    workdir = tmp_path / "workdir"
    workdir.mkdir()
    valid_3mf = workdir / "sliced.3mf"
    valid_3mf.write_text("3mf-content")

    monkeypatch.setenv("BAMBU_MCP_WORKDIR", str(workdir))
    monkeypatch.setenv("BAMBU_OFFICIAL_APP", "/Applications/CustomStudio.app")

    launched_calls = []

    def mock_launch(app_path: Path, file_path: Path):
        launched_calls.append((app_path, file_path))

    monkeypatch.setattr(server, "_launch_studio", mock_launch)

    msg = server.handoff_to_official_studio(str(valid_3mf))

    assert len(launched_calls) == 1
    assert launched_calls[0] == (Path("/Applications/CustomStudio.app"), valid_3mf.resolve())
    assert "Opened sliced.3mf in Bambu Studio" in msg
    assert "Press the Print button yourself" in msg
    assert "customized parameters" in msg


# ---------------------------------------------------------------------------
# Unit tests: get_slice_result
# ---------------------------------------------------------------------------


def test_get_slice_result_validates_workdir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    workdir = tmp_path / "workdir"
    workdir.mkdir()
    outside = tmp_path / "other_jobs" / "job-1"
    outside.mkdir(parents=True)

    monkeypatch.setenv("BAMBU_MCP_WORKDIR", str(workdir))

    with pytest.raises(ValueError, match="is not under"):
        server.get_slice_result(str(outside))


def test_get_slice_result_missing_result_json(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    workdir = tmp_path / "workdir"
    job_dir = workdir / "jobs" / "20261023-123456"
    job_dir.mkdir(parents=True)

    monkeypatch.setenv("BAMBU_MCP_WORKDIR", str(workdir))

    with pytest.raises(FileNotFoundError, match="result.json not found"):
        server.get_slice_result(str(job_dir))


def test_get_slice_result_success(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    workdir = tmp_path / "workdir"
    job_dir = workdir / "jobs" / "20261023-123456"
    job_dir.mkdir(parents=True)

    result_data = {
        "return_code": 0,
        "error_string": "Success.",
        "sliced_plates": [
            {
                "id": 1,
                "total_predication": 300.5,
                "filaments": [{"total_used_g": 5.2}],
                "warnings": ["Low bed adhesion expected"],
            },
            {
                "id": 2,
                "total_predication": 150.0,
                "filaments": [{"total_used_g": 2.1}],
                "warning_message": "Skirt too close",
            },
        ],
    }
    (job_dir / "result.json").write_text(json.dumps(result_data))
    (job_dir / "plate_1.gcode").write_text("; gcode 1")
    (job_dir / "plate_2.gcode").write_text("; gcode 2")
    (job_dir / "box.3mf").write_text("3mf")
    (job_dir / "job_info.json").write_text(
        json.dumps(
            {
                "machine": "Bambu Lab P2S 0.4 nozzle",
                "process": "0.20mm Standard @BBL P2S",
                "filaments": ["Bambu PLA Basic @BBL P2S"],
                "three_mf_name": "box.3mf",
            }
        )
    )

    monkeypatch.setenv("BAMBU_MCP_WORKDIR", str(workdir))

    res = server.get_slice_result(str(job_dir))
    assert res["job_dir"] == str(job_dir.resolve())
    assert res["predicted_seconds"] == pytest.approx(450.5)
    assert res["filament_grams"] == pytest.approx(7.3)
    assert len(res["gcode_files"]) == 2
    assert res["three_mf"] == str((job_dir / "box.3mf").resolve())
    assert "Low bed adhesion expected" in res["warnings"]
    assert "Skirt too close" in res["warnings"]
    assert res["presets_used"]["machine"] == "Bambu Lab P2S 0.4 nozzle"
    assert res["process_overrides"] == {}


# ---------------------------------------------------------------------------
# Unit tests: get_plate_preview
# ---------------------------------------------------------------------------


def test_get_plate_preview_validates_workdir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    workdir = tmp_path / "workdir"
    jobs_dir = workdir / "jobs"
    jobs_dir.mkdir(parents=True)
    outside = tmp_path / "outside_jobs" / "job1"
    outside.mkdir(parents=True)

    monkeypatch.setenv("BAMBU_MCP_WORKDIR", str(workdir))

    with pytest.raises(ValueError, match="not under"):
        server.get_plate_preview(str(outside))


def test_get_plate_preview_bad_view(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    workdir = tmp_path / "workdir"
    job_dir = workdir / "jobs" / "job-1"
    job_dir.mkdir(parents=True)
    monkeypatch.setenv("BAMBU_MCP_WORKDIR", str(workdir))

    with pytest.raises(ValueError, match="Invalid view 'isometric'"):
        server.get_plate_preview(str(job_dir), plate=1, view="isometric")


def test_get_plate_preview_missing_plate(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    workdir = tmp_path / "workdir"
    job_dir = workdir / "jobs" / "job-1"
    job_dir.mkdir(parents=True)
    monkeypatch.setenv("BAMBU_MCP_WORKDIR", str(workdir))

    # Create 3MF with plate 1 only
    three_mf = job_dir / "cube.3mf"
    valid_png = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32
    with zipfile.ZipFile(three_mf, "w") as zf:
        zf.writestr("Metadata/plate_1.png", valid_png)

    (job_dir / "job_info.json").write_text(json.dumps({"three_mf_name": "cube.3mf"}))

    with pytest.raises(FileNotFoundError, match="Preview image 'Metadata/plate_99.png' not found"):
        server.get_plate_preview(str(job_dir), plate=99, view="plate")


def test_get_plate_preview_entry_name_validation(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    # Direct validation of entry patterns
    server.validate_preview_entry_name("Metadata/plate_1.png")
    server.validate_preview_entry_name("Metadata/top_1.png")
    server.validate_preview_entry_name("Metadata/plate_1_small.png")
    server.validate_preview_entry_name("Metadata/plate_42.png")

    with pytest.raises(ValueError, match="Invalid preview entry name"):
        server.validate_preview_entry_name("Metadata/../secret.txt")

    with pytest.raises(ValueError, match="Invalid preview entry name"):
        server.validate_preview_entry_name("3D/3dmodel.model")

    with pytest.raises(ValueError, match="Invalid preview entry name"):
        server.validate_preview_entry_name("Metadata/pick_1.png")

    # Plate <= 0 validation
    workdir = tmp_path / "workdir"
    job_dir = workdir / "jobs" / "job-1"
    job_dir.mkdir(parents=True)
    monkeypatch.setenv("BAMBU_MCP_WORKDIR", str(workdir))

    with pytest.raises(ValueError, match="Plate must be a positive integer >= 1"):
        server.get_plate_preview(str(job_dir), plate=0)

    with pytest.raises(ValueError, match="Plate must be a positive integer >= 1"):
        server.get_plate_preview(str(job_dir), plate=-5)


def test_get_plate_preview_success_views_and_fallback(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    workdir = tmp_path / "workdir"
    job_dir = workdir / "jobs" / "job-1"
    job_dir.mkdir(parents=True)
    monkeypatch.setenv("BAMBU_MCP_WORKDIR", str(workdir))

    three_mf = job_dir / "cube.3mf"
    valid_png_plate = b"\x89PNG\r\n\x1a\n" + b"plate1"
    valid_png_top = b"\x89PNG\r\n\x1a\n" + b"top1"
    valid_png_small = b"\x89PNG\r\n\x1a\n" + b"small1"

    with zipfile.ZipFile(three_mf, "w") as zf:
        zf.writestr("Metadata/plate_1.png", valid_png_plate)
        zf.writestr("Metadata/top_1.png", valid_png_top)
        zf.writestr("Metadata/plate_1_small.png", valid_png_small)

    # 1. With job_info.json
    (job_dir / "job_info.json").write_text(json.dumps({"three_mf_name": "cube.3mf"}))

    img_plate = server.get_plate_preview(str(job_dir), plate=1, view="plate")
    assert img_plate.data.startswith(b"\x89PNG\r\n\x1a\n")
    assert img_plate.data == valid_png_plate

    img_top = server.get_plate_preview(str(job_dir), plate=1, view="top")
    assert img_top.data == valid_png_top

    img_small = server.get_plate_preview(str(job_dir), plate=1, view="small")
    assert img_small.data == valid_png_small

    # 2. Without job_info.json (fallback to single *.3mf)
    (job_dir / "job_info.json").unlink()
    img_fallback = server.get_plate_preview(str(job_dir), plate=1, view="plate")
    assert img_fallback.data == valid_png_plate

    # 3. Bad PNG signature
    with zipfile.ZipFile(three_mf, "w") as zf:
        zf.writestr("Metadata/plate_1.png", b"not-a-png-file")

    with pytest.raises(ValueError, match="not a valid PNG image"):
        server.get_plate_preview(str(job_dir), plate=1, view="plate")


def test_get_plate_preview_real_cube_job(tmp_path: Path):
    real_job = Path("~/BambuAI/jobs/20261023-225554-2fcb4532").expanduser()
    if not real_job.is_dir():
        pytest.skip(f"Real job dir not found: {real_job}")

    test_job = tmp_path / "jobs" / real_job.name
    shutil.copytree(real_job, test_job)

    preview = server.get_plate_preview(str(test_job), plate=1, view="plate")
    assert preview.data.startswith(b"\x89PNG\r\n\x1a\n")
    assert len(preview.data) > 1000

    top_preview = server.get_plate_preview(str(test_job), plate=1, view="top")
    assert top_preview.data.startswith(b"\x89PNG\r\n\x1a\n")

    small_preview = server.get_plate_preview(str(test_job), plate=1, view="small")
    assert small_preview.data.startswith(b"\x89PNG\r\n\x1a\n")


# ---------------------------------------------------------------------------
# Unit tests: list_presets filtering
# ---------------------------------------------------------------------------


def test_list_presets_filtering(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    fake_manifest = [
        {"type": "machine", "name": "Bambu Lab P2S 0.4 nozzle", "source": "system", "file": "m1.json"},
        {"type": "machine", "name": "Bambu Lab X1 Carbon 0.4 nozzle", "source": "system", "file": "m2.json"},
        {"type": "process", "name": "0.20mm Standard @BBL P2S", "source": "system", "file": "p1.json"},
        {"type": "filament", "name": "Bambu PLA Basic @BBL P2S", "source": "system", "file": "f1.json"},
        {"type": "filament", "name": "Custom PLA", "source": "user", "file": "f2.json"},
    ]
    monkeypatch.setattr(server, "_get_presets", lambda refresh=False: (tmp_path, fake_manifest))

    # Test type filter
    machines = server.list_presets(type="machine")
    assert len(machines) == 2
    assert all(m["type"] == "machine" for m in machines)

    # Test source filter
    user_presets = server.list_presets(source="user")
    assert len(user_presets) == 1
    assert user_presets[0]["name"] == "Custom PLA"

    # Test query filter (case-insensitive substring)
    p2s_presets = server.list_presets(query="p2s")
    assert len(p2s_presets) == 3

    # Test limit
    limited = server.list_presets(limit=2)
    assert len(limited) == 2

    # Test invalid type and source
    with pytest.raises(ValueError, match="type must be"):
        server.list_presets(type="toolhead")
    with pytest.raises(ValueError, match="source must be"):
        server.list_presets(source="cloud")


def _make_test_profiles(fake_bin: Path, settings: dict | None = None):
    root = fake_bin.parent.parent / "Resources" / "profiles"
    (root / "BBL").mkdir(parents=True, exist_ok=True)
    (root / "BBL.json").write_text(json.dumps({"machine_list": [{"name": "Test Machine", "sub_path": "test.json"}], "process_list": [], "filament_list": []}))
    (root / "BBL/test.json").write_text(json.dumps({"name": "Test Machine", "instantiation": "true", **(settings or {})}))


def test_credential_keys_stripped(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    # Setup dummy directory with presets that contain credential keys
    fake_bin = tmp_path / "Contents/MacOS/mock_studio"
    fake_bin.parent.mkdir(parents=True)
    fake_bin.touch(mode=0o755)
    _make_test_profiles(fake_bin, {"print_host": "secret", "printhost_apikey": "secret", "printhost_password": "secret", "nozzle_diameter": 0.4})

    monkeypatch.setenv("BAMBU_STUDIO_BIN", str(fake_bin))
    monkeypatch.setenv("BAMBU_MCP_WORKDIR", str(tmp_path / "workdir"))
    monkeypatch.setenv("BAMBU_USER_DATADIR", str(tmp_path / "userdata"))

    profiles_dir, profiles = server._get_presets(refresh=True)

    # Check that credentials were removed from disk
    saved_json = json.loads((profiles_dir / profiles[0]["file"]).read_text())
    for cred_key in server.CREDENTIAL_KEYS:
        assert cred_key not in saved_json
    assert saved_json["nozzle_diameter"] == 0.4


# ---------------------------------------------------------------------------
# Unit tests: apply_overrides
# ---------------------------------------------------------------------------


def test_apply_overrides_scalar_conversions():
    preset = {
        "sparse_infill_density": "15%",
        "wall_loops": "2",
        "enable_support": "0",
        "raft_layers": "1",
        "max_travel_detour_distance": "0",
    }
    overrides = {
        "sparse_infill_density": "25%",
        "wall_loops": 3,
        "enable_support": True,
        "raft_layers": False,
        "max_detour_length": 300,
    }
    result = server.apply_overrides(preset, overrides)
    assert result["sparse_infill_density"] == "25%"
    assert result["wall_loops"] == "3"
    assert result["enable_support"] == "1"
    assert result["raft_layers"] == "0"
    assert result["max_travel_detour_distance"] == "300"

    with pytest.raises(ValueError, match="Override values must be str/int/float/bool"):
        server.apply_overrides(preset, {"wall_loops": {"invalid": "type"}})


def test_apply_overrides_list_broadcast():
    preset = {
        "filament_flow_ratio": ["0.98", "0.98", "0.98"],
    }
    overrides = {"filament_flow_ratio": 1.0}
    result = server.apply_overrides(preset, overrides)
    assert result["filament_flow_ratio"] == ["1.0", "1.0", "1.0"]


def test_apply_overrides_explicit_list_and_rejections():
    preset = {
        "filament_flow_ratio": ["0.98", "0.98"],
        "wall_loops": "2",
    }
    overrides = {"filament_flow_ratio": ["0.95", 1.0]}
    result = server.apply_overrides(preset, overrides)
    assert result["filament_flow_ratio"] == ["0.95", "1.0"]

    with pytest.raises(ValueError, match="is a single value, not a list"):
        server.apply_overrides(preset, {"wall_loops": [2, 3]})


def test_apply_overrides_unknown_key_with_hint():
    preset = {
        "sparse_infill_density": "15%",
        "wall_loops": "2",
    }
    with pytest.raises(ValueError) as excinfo:
        server.apply_overrides(preset, {"sparse_infill_densiti": "20%"})
    assert "Unknown setting 'sparse_infill_densiti'" in str(excinfo.value)
    assert "Close matches: ['sparse_infill_density']" in str(excinfo.value)


def test_apply_overrides_identity_and_credential_keys_rejected():
    preset = {
        "name": "0.20mm Standard",
        "inherits": "fdm_process_common",
        "print_host": "http://192.168.1.1",
        "wall_loops": "2",
    }
    for key in ("name", "inherits", "print_host"):
        with pytest.raises(ValueError, match=f"Setting '{key}' cannot be overridden"):
            server.apply_overrides(preset, {key: "new_value"})


def test_apply_overrides_does_not_mutate_input():
    preset = {
        "wall_loops": "2",
        "filament_flow_ratio": ["0.98", "0.98"],
    }
    preset_copy = json.loads(json.dumps(preset))
    result = server.apply_overrides(preset, {"wall_loops": 4, "filament_flow_ratio": "1.0"})
    assert preset == preset_copy
    assert result["wall_loops"] == "4"
    assert result["filament_flow_ratio"] == ["1.0", "1.0"]


# ---------------------------------------------------------------------------
# Unit tests: get_preset_settings
# ---------------------------------------------------------------------------


def test_get_preset_settings_filtering_and_security(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    fake_profiles = tmp_path / "profiles"
    fake_profiles.mkdir()
    (fake_profiles / "process").mkdir()
    preset_data = {
        "name": "0.20mm Standard @BBL P2S",
        "sparse_infill_density": "15%",
        "sparse_infill_pattern": "grid",
        "wall_loops": "2",
        "print_host": "http://secret-printer.local",
        "printhost_apikey": "supersecret",
    }
    (fake_profiles / "process" / "p1.json").write_text(json.dumps(preset_data))
    fake_manifest = [
        {
            "type": "process",
            "name": "0.20mm Standard @BBL P2S",
            "file": "process/p1.json",
            "source": "system",
        }
    ]
    monkeypatch.setattr(server, "_get_presets", lambda refresh=False: (fake_profiles, fake_manifest))

    # All settings returned (except credentials)
    res = server.get_preset_settings(type="process", name="0.20mm Standard @BBL P2S")
    assert res["type"] == "process"
    assert res["name"] == "0.20mm Standard @BBL P2S"
    assert res["source"] == "system"
    assert "print_host" not in res["settings"]
    assert "printhost_apikey" not in res["settings"]
    assert res["settings"]["sparse_infill_density"] == "15%"
    assert res["settings"]["wall_loops"] == "2"

    # Keys filter
    filtered_keys = server.get_preset_settings(
        type="process",
        name="0.20mm Standard @BBL P2S",
        keys=["sparse_infill_density", "wall_loops"],
    )
    assert set(filtered_keys["settings"].keys()) == {"sparse_infill_density", "wall_loops"}
    assert filtered_keys["settings"]["sparse_infill_density"] == "15%"

    # Query filter
    query_res = server.get_preset_settings(
        type="process",
        name="0.20mm Standard @BBL P2S",
        query="infill",
    )
    assert set(query_res["settings"].keys()) == {"sparse_infill_density", "sparse_infill_pattern"}

    # Unknown key error
    with pytest.raises(ValueError, match=r"Unknown setting keys: \['nonexistent_key'\]"):
        server.get_preset_settings(
            type="process",
            name="0.20mm Standard @BBL P2S",
            keys=["nonexistent_key"],
        )

    # Credential key requested via keys is treated as unknown
    with pytest.raises(ValueError, match=r"Unknown setting keys: \['print_host'\]"):
        server.get_preset_settings(
            type="process",
            name="0.20mm Standard @BBL P2S",
            keys=["print_host"],
        )

    # Invalid type
    with pytest.raises(ValueError, match="type must be"):
        server.get_preset_settings(type="toolhead", name="0.20mm Standard @BBL P2S")

    # Unknown preset name with close match
    with pytest.raises(ValueError) as excinfo:
        server.get_preset_settings(type="process", name="0.20mm Standard")
    assert "No process preset named '0.20mm Standard'" in str(excinfo.value)
    assert "0.20mm Standard @BBL P2S" in str(excinfo.value)



# ---------------------------------------------------------------------------
# Integration test: real Studio CLI execution (skipped if binary missing)
# ---------------------------------------------------------------------------


def test_integration_p2s_slice(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    studio_bin = Path(server.DEFAULT_STUDIO_BIN)
    stl_path = Path(__file__).parent / "data" / "20mmbox-LF.stl"

    if not studio_bin.exists():
        pytest.skip(f"Bambu Studio binary not found at {studio_bin}")
    if not stl_path.exists():
        pytest.skip(f"Test STL not found at {stl_path}")

    # Set BAMBU_USER_DATADIR to an empty tmp dir (system presets only)
    empty_user_data = tmp_path / "empty_user_data"
    empty_user_data.mkdir()
    test_workdir = tmp_path / "workdir"
    test_workdir.mkdir()

    monkeypatch.setenv("BAMBU_STUDIO_BIN", str(studio_bin))
    monkeypatch.setenv("BAMBU_USER_DATADIR", str(empty_user_data))
    monkeypatch.setenv("BAMBU_MCP_WORKDIR", str(test_workdir))

    # 1. Verify list_presets finds "Bambu Lab P2S 0.4 nozzle"
    presets = server.list_presets(type="machine", query="P2S 0.4 nozzle", refresh=True)
    assert any(p["name"] == "Bambu Lab P2S 0.4 nozzle" for p in presets), "P2S machine preset not found"

    # 2. Slice model into test workdir
    overrides = {"sparse_infill_density": "25%", "wall_loops": 3}
    res = server.slice_model(
        model_paths=[str(stl_path)],
        machine="Bambu Lab P2S 0.4 nozzle",
        process="0.20mm Standard @BBL P2S",
        filaments=["Generic PETG @BBL P2S"],
        filament_colors=["#161616"],
        bed_type="Textured PEI Plate",
        name="cube-p2s",
        process_overrides=overrides,
    )

    # 3. Assert predicted_seconds > 0, grams > 0, 3MF exists
    assert res["predicted_seconds"] > 0, "predicted_seconds must be > 0"
    assert res["filament_grams"] > 0, "filament_grams must be > 0"
    assert res["three_mf"] is not None
    assert Path(res["three_mf"]).exists(), "Output 3MF file must exist"
    assert res["process_overrides"] == overrides
    assert res["slot_mapping"] == []
    assert res["filament_colors"] == ["#161616"]

    # Verify 3MF is a valid uncorrupted zip and has color in settings
    with zipfile.ZipFile(res["three_mf"]) as archive:
        assert archive.testzip() is None, "Corrupted 3MF archive"
        settings = json.loads(archive.read("Metadata/project_settings.config").decode())
        assert settings.get("filament_colour") == ["#161616"]

    # Assert produced plate_1.gcode header contains overrides and color
    plate_1_gcode = Path(res["job_dir"]) / "plate_1.gcode"
    assert plate_1_gcode.exists(), "plate_1.gcode not found in job dir"
    gcode_text = plate_1_gcode.read_text(errors="replace")
    assert "; sparse_infill_density = 25%" in gcode_text
    assert "; wall_loops = 3" in gcode_text
    assert "; filament_colour = #161616" in gcode_text

    # Verify get_slice_result works on the generated job_dir
    read_res = server.get_slice_result(res["job_dir"])
    assert read_res["predicted_seconds"] == res["predicted_seconds"]
    assert read_res["filament_grams"] == res["filament_grams"]
    assert read_res["presets_used"]["machine"] == "Bambu Lab P2S 0.4 nozzle"
    assert read_res["process_overrides"] == overrides
    assert read_res["slot_mapping"] == []
    assert read_res["filament_colors"] == ["#161616"]


def test_integration_transforms_real_cube(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    studio_bin = Path(server.DEFAULT_STUDIO_BIN)
    stl_path = Path(__file__).parent / "data" / "20mmbox-LF.stl"

    if not studio_bin.exists():
        pytest.skip(f"Bambu Studio binary not found at {studio_bin}")
    if not stl_path.exists():
        pytest.skip(f"Test STL not found at {stl_path}")

    empty_user_data = tmp_path / "empty_user_data"
    empty_user_data.mkdir()
    test_workdir = tmp_path / "workdir"
    test_workdir.mkdir()

    monkeypatch.setenv("BAMBU_STUDIO_BIN", str(studio_bin))
    monkeypatch.setenv("BAMBU_USER_DATADIR", str(empty_user_data))
    monkeypatch.setenv("BAMBU_MCP_WORKDIR", str(test_workdir))

    # Baseline slice: 20 mm cube unscaled
    res_base = server.slice_model(
        model_paths=[str(stl_path)],
        machine="Bambu Lab P2S 0.4 nozzle",
        process="0.20mm Standard @BBL P2S",
        filaments=["Generic PETG @BBL P2S"],
        bed_type="Textured PEI Plate",
        name="cube-base",
    )
    assert res_base["predicted_seconds"] > 0
    base_grams = res_base["filament_grams"]
    assert base_grams > 0

    # 1. Scale: 2 -> assert 3MF model transform has scale 2 and uses more filament
    res_scale2 = server.slice_model(
        model_paths=[str(stl_path)],
        machine="Bambu Lab P2S 0.4 nozzle",
        process="0.20mm Standard @BBL P2S",
        filaments=["Generic PETG @BBL P2S"],
        bed_type="Textured PEI Plate",
        name="cube-scale2",
        transform={"scale": 2},
    )
    assert res_scale2["transform"] == {"scale": 2}
    assert res_scale2["filament_grams"] > base_grams

    with zipfile.ZipFile(res_scale2["three_mf"]) as archive:
        assert archive.testzip() is None
        model_xml = archive.read("3D/3dmodel.model").decode("utf-8")
        assert 'transform="2 0 0 0 2 0 0 0 2' in model_xml

    # 2. Copies: 3 -> assert filament ~ 3x single and 3 build items in 3MF
    res_copies3 = server.slice_model(
        model_paths=[str(stl_path)],
        machine="Bambu Lab P2S 0.4 nozzle",
        process="0.20mm Standard @BBL P2S",
        filaments=["Generic PETG @BBL P2S"],
        bed_type="Textured PEI Plate",
        name="cube-copies3",
        transform={"copies": 3},
    )
    assert res_copies3["transform"] == {"copies": 3}
    assert abs(res_copies3["filament_grams"] - 3 * base_grams) / (3 * base_grams) < 0.05

    with zipfile.ZipFile(res_copies3["three_mf"]) as archive:
        assert archive.testzip() is None
        model_xml = archive.read("3D/3dmodel.model").decode("utf-8")
        import xml.etree.ElementTree as ET
        root = ET.fromstring(model_xml)
        ns = {"m": "http://schemas.microsoft.com/3dmanufacturing/core/2015/02"}
        items = root.findall(".//m:build/m:item", ns)
        assert len(items) == 3


def test_live_printer_slice_slot_a1(tmp_path: Path):
    if os.environ.get("BAMBU_LIVE") != "1":
        pytest.skip("Live printer test skipped without BAMBU_LIVE=1")

    studio_bin = Path(server.DEFAULT_STUDIO_BIN)
    stl_path = Path(__file__).parent / "data" / "20mmbox-LF.stl"
    if not studio_bin.exists():
        pytest.skip(f"Bambu Studio binary not found at {studio_bin}")
    if not stl_path.exists():
        pytest.skip(f"Test STL not found at {stl_path}")

    pref_file = tmp_path / "filament_preferences.json"
    pref_file.write_text(json.dumps({"GFG99": "Generic PETG 333"}))

    res = server.slice_model(
        model_paths=[str(stl_path)],
        machine="Bambu Lab P2S 0.4 nozzle",
        process="0.20mm Standard @BBL P2S",
        slots=["A1"],
        bed_type="Textured PEI Plate",
        name="live-cube-a1",
    )
    assert res["presets_used"]["filaments"] == ["Generic PETG 333"]
    assert res["slot_mapping"] == [
        {
            "slot": "A1",
            "filament_id": "GFG99",
            "preset": "Generic PETG 333",
            "color": "#161616",
        }
    ]
    assert res["filament_colors"] == ["#161616"]

    plate_1_gcode = Path(res["job_dir"]) / "plate_1.gcode"
    assert plate_1_gcode.exists(), "plate_1.gcode not found in job dir"
    gcode_text = plate_1_gcode.read_text(errors="replace")
    assert "; filament_colour = #161616" in gcode_text

    with zipfile.ZipFile(res["three_mf"]) as archive:
        settings = json.loads(archive.read("Metadata/project_settings.config").decode())
        assert settings.get("filament_colour") == ["#161616"]

    read_res = server.get_slice_result(res["job_dir"])
    assert read_res["slot_mapping"] == res["slot_mapping"]
    assert read_res["filament_colors"] == ["#161616"]


def test_integration_multicolor_real_two_cubes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    studio_bin = Path(server.DEFAULT_STUDIO_BIN)
    stl_path = Path(__file__).parent / "data" / "20mmbox-LF.stl"

    if not studio_bin.exists():
        pytest.skip(f"Bambu Studio binary not found at {studio_bin}")
    if not stl_path.exists():
        pytest.skip(f"Test STL not found at {stl_path}")

    empty_user_data = tmp_path / "empty_user_data"
    empty_user_data.mkdir()
    test_workdir = tmp_path / "workdir"
    test_workdir.mkdir()

    monkeypatch.setenv("BAMBU_STUDIO_BIN", str(studio_bin))
    monkeypatch.setenv("BAMBU_USER_DATADIR", str(empty_user_data))
    monkeypatch.setenv("BAMBU_MCP_WORKDIR", str(test_workdir))

    cube1 = tmp_path / "cube1.stl"
    cube2 = tmp_path / "cube2.stl"
    shutil.copy(stl_path, cube1)
    shutil.copy(stl_path, cube2)

    # 1. Baseline: two cubes with 2 filaments defined, but without object_filaments (default: all filament 1)
    res_base = server.slice_model(
        model_paths=[str(cube1), str(cube2)],
        machine="Bambu Lab P2S 0.4 nozzle",
        process="0.20mm Standard @BBL P2S",
        filaments=["Generic PETG @BBL P2S", "Generic PETG @BBL P2S"],
        filament_colors=["#161616", "#FFFFFF"],
        bed_type="Textured PEI Plate",
        name="cube-baseline",
    )
    assert res_base["object_filaments"] is None
    assert res_base["assemble"] is False

    with zipfile.ZipFile(res_base["three_mf"]) as archive:
        import xml.etree.ElementTree as ET
        slice_info_xml = archive.read("Metadata/slice_info.config").decode("utf-8")
        root = ET.fromstring(slice_info_xml)
        used_filaments = [f for f in root.findall(".//filament") if float(f.attrib.get("used_g", 0)) > 0]
        # Only filament 1 is used in baseline
        assert len(used_filaments) == 1
        assert used_filaments[0].attrib["id"] == "1"

    gcode_base = (Path(res_base["job_dir"]) / "plate_1.gcode").read_text(errors="replace")
    # Verify no tool change to filament 2 (T1 / M620 S1A) in Gcode commands
    assert "M620 S1A" not in gcode_base
    assert "\nT1\n" not in gcode_base

    # 2. Multi-colour: two cubes with object_filaments=[1, 2]
    res_multi = server.slice_model(
        model_paths=[str(cube1), str(cube2)],
        machine="Bambu Lab P2S 0.4 nozzle",
        process="0.20mm Standard @BBL P2S",
        filaments=["Generic PETG @BBL P2S", "Generic PETG @BBL P2S"],
        filament_colors=["#161616", "#FFFFFF"],
        object_filaments=[1, 2],
        bed_type="Textured PEI Plate",
        name="cube-multi",
    )
    assert res_multi["object_filaments"] == [1, 2]
    assert res_multi["assemble"] is False

    with zipfile.ZipFile(res_multi["three_mf"]) as archive:
        slice_info_xml = archive.read("Metadata/slice_info.config").decode("utf-8")
        root = ET.fromstring(slice_info_xml)
        used_filaments = [f for f in root.findall(".//filament") if float(f.attrib.get("used_g", 0)) > 0]
        # Both filaments used in multi-colour
        assert len(used_filaments) == 2
        f_ids = {f.attrib["id"] for f in used_filaments}
        assert f_ids == {"1", "2"}
        f_colors = {f.attrib.get("color") for f in used_filaments}
        assert f_colors == {"#161616", "#FFFFFF"}

    gcode_multi = (Path(res_multi["job_dir"]) / "plate_1.gcode").read_text(errors="replace")
    # Real P2S toolchange commands in G-code: M620 S0A / T0 and M620 S1A / T1
    assert "M620 S0A" in gcode_multi
    assert "M620 S1A" in gcode_multi
    assert "\nT0\n" in gcode_multi
    assert "\nT1\n" in gcode_multi

    read_multi = server.get_slice_result(res_multi["job_dir"])
    assert read_multi["object_filaments"] == [1, 2]
    assert read_multi["assemble"] is False

    # 3. Assembled variant: two parts of an assembly with object_filaments=[1, 2] and assemble=True
    # Translate Z vertices of cube2 by 20mm so they stack without 100% overlapping CSG volume
    cube_stacked = tmp_path / "cube_stacked.stl"
    lines = cube2.read_text().splitlines()
    stacked_lines = []
    for line in lines:
        if "vertex" in line:
            parts = line.strip().split()
            x, y, z = float(parts[1]), float(parts[2]), float(parts[3])
            stacked_lines.append(f"      vertex {x} {y} {z + 20.0}")
        else:
            stacked_lines.append(line)
    cube_stacked.write_text("\n".join(stacked_lines))

    res_asm = server.slice_model(
        model_paths=[str(cube1), str(cube_stacked)],
        machine="Bambu Lab P2S 0.4 nozzle",
        process="0.20mm Standard @BBL P2S",
        filaments=["Generic PETG @BBL P2S", "Generic PETG @BBL P2S"],
        filament_colors=["#161616", "#FFFFFF"],
        object_filaments=[1, 2],
        assemble=True,
        bed_type="Textured PEI Plate",
        name="cube-assembled",
    )
    assert res_asm["assemble"] is True
    assert res_asm["object_filaments"] == [1, 2]

    with zipfile.ZipFile(res_asm["three_mf"]) as archive:
        slice_info_xml = archive.read("Metadata/slice_info.config").decode("utf-8")
        root = ET.fromstring(slice_info_xml)
        # Assembled into one object named "Assembly"
        objects = root.findall(".//object")
        assert len(objects) == 1
        assert objects[0].attrib.get("name") == "Assembly"

        # Both filaments used in assembly
        used_filaments = [f for f in root.findall(".//filament") if float(f.attrib.get("used_g", 0)) > 0]
        assert len(used_filaments) == 2

        # 3D model XML has 1 build item with 2 components
        model_xml = archive.read("3D/3dmodel.model").decode("utf-8")
        model_root = ET.fromstring(model_xml)
        ns = {"m": "http://schemas.microsoft.com/3dmanufacturing/core/2015/02"}
        items = model_root.findall(".//m:build/m:item", ns)
        assert len(items) == 1
        components = model_root.findall(".//m:components/m:component", ns)
        assert len(components) == 2

    read_asm = server.get_slice_result(res_asm["job_dir"])
    assert read_asm["assemble"] is True
    assert read_asm["object_filaments"] == [1, 2]


def test_live_printer_slice_slots_a1_a4(tmp_path: Path):
    if os.environ.get("BAMBU_LIVE") != "1":
        pytest.skip("Live printer test skipped without BAMBU_LIVE=1")

    studio_bin = Path(server.DEFAULT_STUDIO_BIN)
    stl_path = Path(__file__).parent / "data" / "20mmbox-LF.stl"
    if not studio_bin.exists():
        pytest.skip(f"Bambu Studio binary not found at {studio_bin}")
    if not stl_path.exists():
        pytest.skip(f"Test STL not found at {stl_path}")

    pref_file = tmp_path / "filament_preferences.json"
    pref_file.write_text(json.dumps({"GFG99": "Generic PETG 333"}))

    cube1 = tmp_path / "live_cube1.stl"
    cube2 = tmp_path / "live_cube2.stl"
    shutil.copy(stl_path, cube1)
    shutil.copy(stl_path, cube2)

    res = server.slice_model(
        model_paths=[str(cube1), str(cube2)],
        machine="Bambu Lab P2S 0.4 nozzle",
        process="0.20mm Standard @BBL P2S",
        slots=["A1", "A4"],
        object_filaments=[1, 2],
        bed_type="Textured PEI Plate",
        name="live-2color",
    )
    assert res["presets_used"]["filaments"] == ["Generic PETG 333", "Generic PETG 333"]
    assert res["slot_mapping"] == [
        {
            "slot": "A1",
            "filament_id": "GFG99",
            "preset": "Generic PETG 333",
            "color": "#161616",
        },
        {
            "slot": "A4",
            "filament_id": "GFG99",
            "preset": "Generic PETG 333",
            "color": "#FFFFFF",
        },
    ]
    assert res["filament_colors"] == ["#161616", "#FFFFFF"]
    assert res["object_filaments"] == [1, 2]

    plate_1_gcode = Path(res["job_dir"]) / "plate_1.gcode"
    assert plate_1_gcode.exists(), "plate_1.gcode not found in job dir"
    gcode_text = plate_1_gcode.read_text(errors="replace")
    assert "M620 S0A" in gcode_text
    assert "M620 S1A" in gcode_text
    assert "\nT0\n" in gcode_text
    assert "\nT1\n" in gcode_text

    with zipfile.ZipFile(res["three_mf"]) as archive:
        import xml.etree.ElementTree as ET
        slice_info_xml = archive.read("Metadata/slice_info.config").decode("utf-8")
        root = ET.fromstring(slice_info_xml)
        used_filaments = [f for f in root.findall(".//filament") if float(f.attrib.get("used_g", 0)) > 0]
        assert len(used_filaments) == 2
        f_colors = {f.attrib.get("color") for f in used_filaments}
        assert f_colors == {"#161616", "#FFFFFF"}

    read_res = server.get_slice_result(res["job_dir"])
    assert read_res["slot_mapping"] == res["slot_mapping"]
    assert read_res["filament_colors"] == res["filament_colors"]
    assert read_res["object_filaments"] == [1, 2]


# ---------------------------------------------------------------------------
# Unit tests: check_model
# ---------------------------------------------------------------------------


def test_check_model_validations(tmp_path: Path):
    with pytest.raises(ValueError, match="model_paths cannot be empty"):
        server.check_model([])

    with pytest.raises(FileNotFoundError, match="Model file not found"):
        server.check_model([str(tmp_path / "missing.stl")])

    d = tmp_path / "dir.stl"
    d.mkdir()
    with pytest.raises(ValueError, match="not a regular file"):
        server.check_model([str(d)])

    bad_ext = tmp_path / "model.pdf"
    bad_ext.write_text("dummy")
    with pytest.raises(ValueError, match="Unsupported extension"):
        server.check_model([str(bad_ext)])


def test_check_model_step_supported_false(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    fake_profiles = tmp_path / "profiles"
    fake_profiles.mkdir()
    (fake_profiles / "machine").mkdir()
    (fake_profiles / "machine" / "1.json").write_text(
        json.dumps({"printable_area": ["0x0", "256x0", "256x256", "0x256"], "printable_height": "256"})
    )
    fake_manifest = [{"type": "machine", "name": "Bambu Lab P2S 0.4 nozzle", "file": "machine/1.json"}]
    monkeypatch.setattr(server, "_get_presets", lambda refresh=False: (fake_profiles, fake_manifest))

    step_p = tmp_path / "part.step"
    step_p.write_text("ISO-10303-21;")
    stp_p = tmp_path / "part.stp"
    stp_p.write_text("ISO-10303-21;")

    res = server.check_model([str(step_p), str(stp_p)])
    assert len(res) == 2
    assert res[0]["supported"] is False
    assert res[0]["size"] is None
    assert res[0]["triangle_count"] is None
    assert res[0]["fits"] is None
    assert "CAD kernel" in res[0]["note"]

    assert res[1]["supported"] is False
    assert res[1]["size"] is None
    assert res[1]["triangle_count"] is None
    assert res[1]["fits"] is None
    assert "CAD kernel" in res[1]["note"]


def test_check_model_fits_too_tall_too_wide_with_fake_machine(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    fake_profiles = tmp_path / "profiles"
    fake_profiles.mkdir()
    (fake_profiles / "machine").mkdir()
    # Bed 100x100, height 100
    (fake_profiles / "machine" / "1.json").write_text(
        json.dumps({"printable_area": ["0x0", "100x0", "100x100", "0x100"], "printable_height": "100"})
    )
    fake_manifest = [{"type": "machine", "name": "Fake Machine", "file": "machine/1.json"}]
    monkeypatch.setattr(server, "_get_presets", lambda refresh=False: (fake_profiles, fake_manifest))

    # 1. Tiny ASCII STL (20x20x20) -> fits = True
    ascii_stl = tmp_path / "ascii.stl"
    ascii_stl.write_text(
        "solid test\n"
        "  facet normal 0 0 1\n"
        "    outer loop\n"
        "      vertex 0 0 0\n"
        "      vertex 20 0 0\n"
        "      vertex 0 20 0\n"
        "    endloop\n"
        "  endfacet\n"
        "  facet normal 0 0 1\n"
        "    outer loop\n"
        "      vertex 20 20 20\n"
        "      vertex 20 0 0\n"
        "      vertex 0 20 0\n"
        "    endloop\n"
        "  endfacet\n"
        "endsolid test\n"
    )

    # 2. Binary STL (too wide: dx=150, dy=150, dz=0) -> fits = False
    binary_stl = tmp_path / "binary_wide.stl"
    hdr = b"Binary STL" + b"\x00" * 70
    tri_data = struct.pack("<3f9fH", 0, 0, 1, 0, 0, 0, 150, 0, 0, 0, 150, 0, 0)
    binary_stl.write_bytes(hdr + struct.pack("<I", 1) + tri_data)

    # 3. Minimal 3MF (too tall: dx=10, dy=10, dz=150) -> fits = False
    tall_3mf = tmp_path / "tall.3mf"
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
        '     <vertex x="0" y="0" z="150"/>\n'
        '    </vertices>\n'
        '    <triangles>\n'
        '     <triangle v1="0" v2="1" v3="2"/>\n'
        '     <triangle v1="0" v2="1" v3="3"/>\n'
        '    </triangles>\n'
        '   </mesh>\n'
        '  </object>\n'
        ' </resources>\n'
        '</model>'
    )
    with zipfile.ZipFile(tall_3mf, "w") as zf:
        zf.writestr("3D/3dmodel.model", model_xml)

    # 4. Tiny OBJ (10x10x0) -> fits = True
    tiny_obj = tmp_path / "tiny.obj"
    tiny_obj.write_text(
        "v 0 0 0\n"
        "v 10 0 0\n"
        "v 0 10 0\n"
        "f 1 2 3\n"
    )

    results = server.check_model(
        [str(ascii_stl), str(binary_stl), str(tall_3mf), str(tiny_obj)],
        machine="Fake Machine",
    )

    # 1. ASCII STL: fits
    assert results[0]["supported"] is True
    assert results[0]["fits"] is True
    assert results[0]["size"] == {"x": 20.0, "y": 20.0, "z": 20.0}
    assert results[0]["triangle_count"] == 2

    # 2. Binary STL: too wide -> fits = False
    assert results[1]["supported"] is True
    assert results[1]["fits"] is False
    assert results[1]["size"] == {"x": 150.0, "y": 150.0, "z": 0.0}
    assert results[1]["triangle_count"] == 1

    # 3. 3MF: too tall -> fits = False
    assert results[2]["supported"] is True
    assert results[2]["fits"] is False
    assert results[2]["size"] == {"x": 10.0, "y": 10.0, "z": 150.0}
    assert results[2]["triangle_count"] == 2
    assert "Build transforms" in results[2]["note"]

    # 4. OBJ: fits
    assert results[3]["supported"] is True
    assert results[3]["fits"] is True
    assert results[3]["size"] == {"x": 10.0, "y": 10.0, "z": 0.0}
    assert results[3]["triangle_count"] == 1


def test_check_model_real_p2s_20mmbox():
    real_stl = Path(__file__).parent / "data" / "20mmbox-LF.stl"
    if not real_stl.exists():
        pytest.skip(f"Test STL not found at {real_stl}")

    results = server.check_model([str(real_stl)], machine="Bambu Lab P2S 0.4 nozzle")
    assert len(results) == 1
    r = results[0]
    assert r["supported"] is True
    assert r["fits"] is True
    assert r["triangle_count"] == 12
    assert r["size"]["x"] == pytest.approx(20.0, abs=0.1)
    assert r["size"]["y"] == pytest.approx(20.0, abs=0.1)
    assert r["size"]["z"] == pytest.approx(20.0, abs=0.1)


def test_check_model_with_transforms(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    fake_profiles = tmp_path / "profiles"
    fake_profiles.mkdir()
    (fake_profiles / "machine").mkdir()
    (fake_profiles / "machine" / "1.json").write_text(
        json.dumps({"printable_area": ["0x0", "256x0", "256x256", "0x256"], "printable_height": "256"})
    )
    fake_manifest = [{"type": "machine", "name": "Bambu Lab P2S 0.4 nozzle", "file": "machine/1.json"}]
    monkeypatch.setattr(server, "_get_presets", lambda refresh=False: (fake_profiles, fake_manifest))

    # 1. 20 mm cube ASCII STL
    cube_stl = tmp_path / "cube20.stl"
    cube_stl.write_text(
        "solid cube20\n"
        "  facet normal 0 0 1\n"
        "    outer loop\n"
        "      vertex 0 0 0\n"
        "      vertex 20 0 0\n"
        "      vertex 0 20 0\n"
        "    endloop\n"
        "  endfacet\n"
        "  facet normal 0 0 1\n"
        "    outer loop\n"
        "      vertex 20 20 20\n"
        "      vertex 20 0 0\n"
        "      vertex 0 20 0\n"
        "    endloop\n"
        "  endfacet\n"
        "endsolid cube20\n"
    )

    # Scale 2 -> 40
    res_scaled = server.check_model([str(cube_stl)], transform={"scale": 2})
    assert res_scaled[0]["size"]["x"] == 40.0
    assert res_scaled[0]["size"]["y"] == 40.0
    assert res_scaled[0]["size"]["z"] == 40.0
    assert res_scaled[0]["fits"] is True

    # 2. 10x20x30 box ASCII STL
    box_stl = tmp_path / "box10x20x30.stl"
    box_stl.write_text(
        "solid box\n"
        "  facet normal 0 0 1\n"
        "    outer loop\n"
        "      vertex 0 0 0\n"
        "      vertex 10 0 0\n"
        "      vertex 0 20 0\n"
        "    endloop\n"
        "  endfacet\n"
        "  facet normal 0 0 1\n"
        "    outer loop\n"
        "      vertex 10 20 30\n"
        "      vertex 10 0 0\n"
        "      vertex 0 20 0\n"
        "    endloop\n"
        "  endfacet\n"
        "endsolid box\n"
    )

    # Unscaled check
    res_unscaled = server.check_model([str(box_stl)])
    assert res_unscaled[0]["size"]["x"] == 10.0
    assert res_unscaled[0]["size"]["y"] == 20.0
    assert res_unscaled[0]["size"]["z"] == 30.0

    # Rotate 90 deg about X -> swaps y and z
    res_rx90 = server.check_model([str(box_stl)], transform={"rotate_x": 90})
    assert res_rx90[0]["size"]["x"] == 10.0
    assert res_rx90[0]["size"]["y"] == 30.0
    assert res_rx90[0]["size"]["z"] == 20.0

    # Rotate 90 deg about Y -> swaps x and z
    res_ry90 = server.check_model([str(box_stl)], transform={"rotate_y": 90})
    assert res_ry90[0]["size"]["x"] == 30.0
    assert res_ry90[0]["size"]["y"] == 20.0
    assert res_ry90[0]["size"]["z"] == 10.0

    # Rotate 90 deg about Z -> swaps x and y
    res_rz90 = server.check_model([str(box_stl)], transform={"rotate_z": 90})
    assert res_rz90[0]["size"]["x"] == 20.0
    assert res_rz90[0]["size"]["y"] == 10.0
    assert res_rz90[0]["size"]["z"] == 30.0

    # Copies does not change per-object dimensions
    res_copies = server.check_model([str(box_stl)], transform={"copies": 3})
    assert res_copies[0]["size"]["x"] == 10.0
    assert res_copies[0]["size"]["y"] == 20.0
    assert res_copies[0]["size"]["z"] == 30.0

    # Validation errors on check_model
    with pytest.raises(ValueError, match="Unknown transform keys"):
        server.check_model([str(box_stl)], transform={"invalid": True})


# ---------------------------------------------------------------------------
# Unit tests: preset caching and multi-process isolation
# ---------------------------------------------------------------------------


def test_preset_cache_multi_process_isolation_and_dead_pid_cleanup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    fake_bin = tmp_path / "Contents/MacOS/mock_studio"
    fake_bin.parent.mkdir(parents=True)
    fake_bin.touch(mode=0o755)
    _make_test_profiles(fake_bin)

    monkeypatch.setenv("BAMBU_STUDIO_BIN", str(fake_bin))
    monkeypatch.setenv("BAMBU_USER_DATADIR", str(tmp_path / "userdata"))

    live_pids = {10001, 10002}
    perm_pids = {10003}

    def mock_kill(pid, sig):
        if pid in live_pids:
            return None
        if pid in perm_pids:
            raise PermissionError(f"Operation not permitted: {pid}")
        raise ProcessLookupError(f"No such process: {pid}")

    monkeypatch.setattr(os, "kill", mock_kill)

    # Process 1 export
    monkeypatch.setattr(os, "getpid", lambda: 10001)
    server._preset_cache = None
    dir_p1, _ = server._get_presets()
    assert dir_p1.exists()
    assert "pid-10001" in str(dir_p1)

    # Populate cache root with sibling dirs:
    cache_root = server.get_workdir() / ".preset-cache"
    dead_pid_dir = cache_root / "pid-99999"
    dead_pid_dir.mkdir()
    (dead_pid_dir / "old_file.txt").write_text("data")

    perm_pid_dir = cache_root / "pid-10003"
    perm_pid_dir.mkdir()
    (perm_pid_dir / "live_file.txt").write_text("data")

    old_layout_dir = cache_root / "bambu-mcp-old-leftover"
    old_layout_dir.mkdir()

    unparsable_dir = cache_root / "pid-unparsable"
    unparsable_dir.mkdir()

    other_dir = cache_root / "other-dir"
    other_dir.mkdir()

    # Process 2 first export
    monkeypatch.setattr(os, "getpid", lambda: 10002)
    server._preset_cache = None  # simulate separate process memory
    dir_p2, _ = server._get_presets()
    assert dir_p2.exists()
    assert "pid-10002" in str(dir_p2)

    # Assert Process 1's live dir was NOT deleted
    assert dir_p1.exists()
    assert (cache_root / "pid-10001").exists()

    # Assert dead PID dir and old layout leftover were removed
    assert not dead_pid_dir.exists()
    assert not old_layout_dir.exists()

    # Assert alive (PermissionError), unparsable, and other dirs were kept
    assert perm_pid_dir.exists()
    assert unparsable_dir.exists()
    assert other_dir.exists()


def test_preset_cache_reexport_on_externally_deleted_profiles_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    fake_bin = tmp_path / "Contents/MacOS/mock_studio"
    fake_bin.parent.mkdir(parents=True)
    fake_bin.touch(mode=0o755)
    _make_test_profiles(fake_bin)

    export_count = 0

    real_export = server.export_presets
    def counted_export(*args):
        nonlocal export_count
        export_count += 1
        return real_export(*args)
    monkeypatch.setattr(server, "export_presets", counted_export)
    monkeypatch.setenv("BAMBU_STUDIO_BIN", str(fake_bin))
    monkeypatch.setenv("BAMBU_USER_DATADIR", str(tmp_path / "userdata"))

    # Initial export
    dir1, manifest1 = server._get_presets()
    assert export_count == 1
    assert dir1.exists()

    # Second call uses in-memory cache without re-exporting
    dir2, manifest2 = server._get_presets()
    assert export_count == 1
    assert dir2 == dir1

    # External process deletes profiles_dir
    shutil.rmtree(dir1)
    assert not dir1.exists()

    # Next call to _get_presets detects missing dir and re-exports
    dir3, manifest3 = server._get_presets()
    assert export_count == 2
    assert dir3.exists()
    assert dir3 != dir1


# ---------------------------------------------------------------------------
# cleanup_jobs tests
# ---------------------------------------------------------------------------


def test_cleanup_jobs_validation():
    with pytest.raises(ValueError, match="older_than_days must be non-negative"):
        server.cleanup_jobs(older_than_days=-1)
    with pytest.raises(ValueError, match="keep_last must be non-negative"):
        server.cleanup_jobs(keep_last=-1)


def test_cleanup_jobs_missing_or_empty_jobs_dir():
    # jobs dir doesn't exist
    res = server.cleanup_jobs()
    assert res == {"would_delete": [], "kept": 0, "freed_bytes": 0}

    # jobs dir exists but empty
    jobs_dir = server.get_workdir() / "jobs"
    jobs_dir.mkdir(parents=True, exist_ok=True)
    res_dry = server.cleanup_jobs(dry_run=True)
    assert res_dry == {"would_delete": [], "kept": 0, "freed_bytes": 0}
    res_run = server.cleanup_jobs(dry_run=False)
    assert res_run == {"deleted": [], "kept": 0, "freed_bytes": 0}


def test_cleanup_jobs_dry_run_deletes_nothing():
    jobs_dir = server.get_workdir() / "jobs"
    jobs_dir.mkdir(parents=True, exist_ok=True)

    j1 = jobs_dir / "20260101-100000-aaaaaaaa"
    j2 = jobs_dir / "20260102-100000-bbbbbbbb"
    j1.mkdir()
    j2.mkdir()
    (j1 / "data.bin").write_bytes(b"x" * 150)
    (j2 / "data.bin").write_bytes(b"x" * 250)

    res = server.cleanup_jobs(older_than_days=30, keep_last=0, dry_run=True)
    assert res["would_delete"] == ["20260101-100000-aaaaaaaa", "20260102-100000-bbbbbbbb"]
    assert res["kept"] == 0
    assert res["freed_bytes"] == 400

    # Ensure directories still exist on disk
    assert j1.is_dir()
    assert j2.is_dir()


def test_cleanup_jobs_keep_last_respected():
    jobs_dir = server.get_workdir() / "jobs"
    jobs_dir.mkdir(parents=True, exist_ok=True)

    names = [
        "20260101-100000-11111111",
        "20260102-100000-22222222",
        "20260103-100000-33333333",
        "20260104-100000-44444444",
        "20260105-100000-55555555",
    ]
    for n in names:
        d = jobs_dir / n
        d.mkdir()
        (d / "file.txt").write_text("hello")

    # keep_last = 3 -> preserves the 3 newest (03, 04, 05), deletes the 2 oldest (01, 02)
    res = server.cleanup_jobs(older_than_days=30, keep_last=3, dry_run=False)
    assert res["deleted"] == ["20260101-100000-11111111", "20260102-100000-22222222"]
    assert res["kept"] == 3
    assert not (jobs_dir / "20260101-100000-11111111").exists()
    assert not (jobs_dir / "20260102-100000-22222222").exists()
    assert (jobs_dir / "20260103-100000-33333333").is_dir()
    assert (jobs_dir / "20260104-100000-44444444").is_dir()
    assert (jobs_dir / "20260105-100000-55555555").is_dir()


def test_cleanup_jobs_age_threshold():
    jobs_dir = server.get_workdir() / "jobs"
    jobs_dir.mkdir(parents=True, exist_ok=True)

    old_job = jobs_dir / "20260101-100000-11111111"
    old_job.mkdir()
    (old_job / "data.txt").write_text("old")

    recent_ts = datetime.now().strftime("%Y%m%d-%H%M%S")
    recent_job = jobs_dir / f"{recent_ts}-22222222"
    recent_job.mkdir()
    (recent_job / "data.txt").write_text("recent")

    # older_than_days=30, keep_last=0: old_job deleted, recent_job kept
    res = server.cleanup_jobs(older_than_days=30, keep_last=0, dry_run=False)
    assert res["deleted"] == ["20260101-100000-11111111"]
    assert res["kept"] == 1
    assert not old_job.exists()
    assert recent_job.is_dir()


def test_cleanup_jobs_skips_non_matching_and_symlinks(tmp_path: Path):
    jobs_dir = server.get_workdir() / "jobs"
    jobs_dir.mkdir(parents=True, exist_ok=True)

    # Valid old job
    valid_old = jobs_dir / "20260101-100000-11111111"
    valid_old.mkdir()
    (valid_old / "data.txt").write_text("valid")

    # Non-matching directory name
    non_matching = jobs_dir / "custom_named_job"
    non_matching.mkdir()
    (non_matching / "data.txt").write_text("custom")

    # Regular file in jobs/
    regular_file = jobs_dir / "some_file.txt"
    regular_file.write_text("file")

    # Symlink pointing to an outside directory
    outside = tmp_path / "outside_dir"
    outside.mkdir()
    (outside / "secret.txt").write_text("secret")
    symlink_job = jobs_dir / "20260101-100000-22222222"
    symlink_job.symlink_to(outside)

    res = server.cleanup_jobs(older_than_days=0, keep_last=0, dry_run=False)
    assert res["deleted"] == ["20260101-100000-11111111"]
    assert res["kept"] == 0

    assert not valid_old.exists()
    assert non_matching.is_dir()
    assert regular_file.is_file()
    assert symlink_job.is_symlink()
    assert outside.is_dir()


def test_cleanup_jobs_freed_bytes():
    jobs_dir = server.get_workdir() / "jobs"
    jobs_dir.mkdir(parents=True, exist_ok=True)

    job = jobs_dir / "20260101-100000-11111111"
    sub = job / "subfolder"
    sub.mkdir(parents=True)
    (job / "file1.bin").write_bytes(b"a" * 1234)
    (sub / "file2.bin").write_bytes(b"b" * 5678)

    res = server.cleanup_jobs(older_than_days=30, keep_last=0, dry_run=False)
    assert res["deleted"] == ["20260101-100000-11111111"]
    assert res["freed_bytes"] == 1234 + 5678


def test_cleanup_jobs_fallback_mtime():
    jobs_dir = server.get_workdir() / "jobs"
    jobs_dir.mkdir(parents=True, exist_ok=True)

    # Date in name is invalid (month 99), so datetime.strptime fails and it falls back to mtime
    bad_date_job = jobs_dir / "20269999-999999-12345678"
    bad_date_job.mkdir()
    (bad_date_job / "dummy.txt").write_text("x")

    # Set mtime to 60 days ago
    old_time = time.time() - (60 * 86400)
    os.utime(bad_date_job, (old_time, old_time))

    res = server.cleanup_jobs(older_than_days=30, keep_last=0, dry_run=True)
    assert "20269999-999999-12345678" in res["would_delete"]
