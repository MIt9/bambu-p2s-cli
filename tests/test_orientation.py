"""Orientation selection measures real G-code, with the external slicer replaced."""

import json
from pathlib import Path

import pytest

from bambu_mcp import orientation


@pytest.fixture
def comparison(tmp_path, monkeypatch):
    candidates = [
        {"transform": {"rotate_y": -90}, "stable_base": False, "overhang_area_mm2": 1,
         "bed_contact_area_mm2": 0.01, "height_mm": 105},
        {"transform": {"rotate_x": 180}, "stable_base": True, "overhang_area_mm2": 100,
         "bed_contact_area_mm2": 10, "height_mm": 22},
        {"transform": {}, "stable_base": True, "overhang_area_mm2": 200,
         "bed_contact_area_mm2": 75, "height_mm": 22},
    ]
    monkeypatch.setattr(orientation, "compute_orientation_candidates", lambda _: (candidates, candidates[0]))
    monkeypatch.setattr(orientation, "load_preview_triangles", lambda *_a, **_kw: [])
    monkeypatch.setattr(orientation, "analyze_mesh", lambda _: {
        "overhang_area_mm2": 100, "overhang_ratio": 0.1,
        "bed_contact_area_mm2": 75, "contact_ratio": 0.1})

    def prepare(_model, plate, *, color, transform):
        plate.write_text(json.dumps({"color": color, "transform": transform}))
        return b"preview"
    monkeypatch.setattr(orientation, "prepare_plate", prepare)
    return tmp_path, candidates


def trial_writer(root, values):
    calls = []
    def run(plate, overrides):
        pose = json.loads(plate.read_text())["transform"]
        calls.append(pose)
        assert overrides["enable_support"] is True
        support, support_z = values[pose.get("rotate_x", 0)]
        job = root / f"job-{len(calls)}"
        job.mkdir()
        gcode = "M83\n; FEATURE: Outer wall\nG1 X1 Y1 Z0.2 E10\n"
        if support:
            gcode += f"; FEATURE: Support\nG0 Z{support_z}\nG1 X0 Y0 E{support}\n"
        (job / "plate_1.gcode").write_text(gcode)
        return {"job_dir": str(job), "predicted_seconds": 100, "filament_grams": 3}
    return run, calls


def choose(root, runner, copies=1):
    return orientation.choose_orientation(root / "input.stl", root / "plate.3mf",
                                          color="#FFFFFF", copies=copies, material="PLA",
                                          slice_candidate=runner)


def test_selects_lower_extrusion_despite_larger_geometric_overhang(comparison):
    root, _ = comparison
    runner, calls = trial_writer(root, {180: (100, 0.2), 0: (5, 0.2)})
    image, overrides, notice = choose(root, runner, copies=4)
    assert calls == [{"rotate_x": 180, "copies": 4}, {"copies": 4}]
    assert json.loads((root / "plate.3mf").read_text())["transform"] == {"copies": 4}
    report = json.loads((root / "orientation.json").read_text())
    assert report["selected_candidate"]["bed_contact_area_mm2"] == 75
    assert len(report["trials"]) == 2
    assert report["trials"][0]["support_extrusion_mm"] == 100
    assert image == b"preview" and overrides["enable_support"]
    assert "порівняно нарізку 2" in notice


def test_supports_resting_on_model_are_penalized(comparison):
    root, _ = comparison
    runner, _ = trial_writer(root, {180: (1, 2.0), 0: (5, 0.2)})
    choose(root, runner)
    assert json.loads((root / "plate.3mf").read_text())["transform"] == {"copies": 1}


def test_missing_requested_supports_excludes_candidate(comparison):
    root, _ = comparison
    runner, _ = trial_writer(root, {180: (0, 0.2), 0: (5, 0.2)})
    choose(root, runner)
    report = json.loads((root / "orientation.json").read_text())
    assert report["skipped_slices"] == 1
    assert report["selected_transform"] == {"copies": 1}


def test_failed_slices_do_not_fall_back_to_geometric_guess(comparison):
    root, _ = comparison
    runner, _ = trial_writer(root, {180: (0, 0.2), 0: (0, 0.2)})
    with pytest.raises(ValueError, match="жодну орієнтацію"):
        choose(root, runner)
    assert not (root / "orientation.json").exists()


def test_no_adequate_base_requires_manual_choice(comparison):
    root, candidates = comparison
    for candidate in candidates:
        candidate["stable_base"] = False
    with pytest.raises(ValueError, match="Як у файлі"):
        choose(root, lambda *_: pytest.fail("Should not slice an unstable pose"))


def test_zero_overhang_base_needs_no_trial_slices(comparison):
    root, candidates = comparison
    candidates[2]["overhang_area_mm2"] = 0
    choose(root, lambda *_: pytest.fail("Should not slice a support-free pose"))
    report = json.loads((root / "orientation.json").read_text())
    assert report["selected_transform"] == {"copies": 1}
    assert not report["trials"]


def test_plate_fit_checked_for_all_copies(comparison, monkeypatch):
    root, _ = comparison
    original = orientation.prepare_plate
    def prepare(model, plate, *, color, transform):
        if transform.get("rotate_x") == 180 and transform["copies"] == 4:
            raise ValueError("Copies do not fit")
        return original(model, plate, color=color, transform=transform)
    monkeypatch.setattr(orientation, "prepare_plate", prepare)
    runner, calls = trial_writer(root, {0: (5, 0.2)})
    choose(root, runner, copies=4)
    assert calls == [{"copies": 4}]


def test_backend_trials_use_selected_material_quality_and_fixed_geometry(tmp_path, monkeypatch):
    from bambu_mcp import server
    from bambu_mcp.supervisor.print_workflow import Draft, PrintBackend, QUALITIES
    draft = Draft("test", 111, tmp_path, "model.stl", copies=4, quality="fine",
                  tray={"label": "A4", "color": "#FFFFFF", "material": "PLA"})
    calls = []
    def slice_model(**kwargs):
        calls.append(kwargs)
        return {"job_dir": "test"}
    def select(model, plate, **kwargs):
        assert kwargs["copies"] == 4
        assert kwargs["material"] == "PLA"
        return kwargs["slice_candidate"](plate, {"enable_support": True})
    monkeypatch.setattr(server, "slice_model", slice_model)
    monkeypatch.setattr(orientation, "choose_orientation", select)
    PrintBackend().prepare(draft)
    assert calls[0]["slots"] == ["A4"]
    assert calls[0]["process"] == QUALITIES["fine"]
    assert calls[0]["transform"] == {"orient": False, "arrange": False}
    assert calls[0]["process_overrides"]["enable_support"] is True


def test_original_orientation_does_not_run_trial_slices(tmp_path, monkeypatch):
    from bambu_mcp.supervisor.print_workflow import Draft, PrintBackend
    from tests.test_analysis import _make_box_triangles, _write_binary_stl
    _write_binary_stl(tmp_path / "input.stl", _make_box_triangles(0, 20, 0, 20, 0, 20))
    draft = Draft("manual", 111, tmp_path, "box.stl", orientation="original",
                  tray={"label": "A4", "color": "#FFFFFF", "material": "PLA"})
    monkeypatch.setattr(orientation, "choose_orientation", lambda *_a, **_kw: pytest.fail("Manual pose must be preserved"))
    image, overrides, _ = PrintBackend().prepare(draft)
    assert image.startswith(b"\x89PNG")
    assert not overrides.get("enable_support")
