import ast
import json
from pathlib import Path

import pytest

from bambu_mcp import cli, registry, server


NAMES = """list_presets get_preset_settings slice_model check_model analyze_model recommend_settings handoff_to_official_studio get_slice_result get_plate_preview get_gcode_preview preflight_check cleanup_jobs get_ams_state get_printer_status get_ai_detectors get_camera_frame get_print_feedback get_supervisor_events supervisor_status catalog_add catalog_search catalog_get catalog_update catalog_remove search_models list_print_objects pause_print resume_print stop_print skip_objects set_chamber_light set_print_speed set_ai_detector start_print""".split()


def test_help_and_registry(capsys):
    assert set(registry.TOOLS) == set(NAMES)
    with pytest.raises(SystemExit) as exc:
        cli.main(["--help"])
    assert exc.value.code == 0
    output = capsys.readouterr().out
    assert all(name.replace("_", "-") in output for name in NAMES)


def test_harmless_command(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("BAMBU_MCP_WORKDIR", str(tmp_path))
    assert cli.main(["catalog-search"]) == 0
    assert json.loads(capsys.readouterr().out) == []


def test_types_and_images(tmp_path, monkeypatch, capsys):
    seen = {}
    def fake(count: int, enabled: bool, values: list, options: dict):
        seen.update(count=count, enabled=enabled, values=values, options=options)
        return {"nested": [registry.Image(data=b"image", format="png")]}
    monkeypatch.setitem(registry.TOOLS, "fake", fake)
    assert cli.main(["--out-dir", str(tmp_path), "fake", "--count", "3", "--enabled", "yes", "--values", "[1,2]", "--options", '{"a":1}']) == 0
    image = json.loads(capsys.readouterr().out)["nested"][0]
    assert seen == {"count": 3, "enabled": True, "values": [1, 2], "options": {"a": 1}}
    assert Path(image["image_path"]).read_bytes() == b"image"
    assert image["format"] == "png"


def test_errors(monkeypatch, capsys):
    def fake(required: str):
        raise ValueError("secret 123456789")
    monkeypatch.setitem(registry.TOOLS, "fake", fake)
    monkeypatch.setenv("BAMBU_ACCESS_CODE", "secret")
    monkeypatch.setenv("BAMBU_SERIAL", "123456789")
    assert cli.main(["fake", "--required", "x"]) == 1
    err = capsys.readouterr().err
    assert "secret" not in err and "123456789" not in err and "Traceback" not in err
    assert json.loads(err)["error"].startswith("ValueError:")
    with pytest.raises(SystemExit) as exc:
        cli.main(["fake"])
    assert exc.value.code == 2


def test_gate_no_network(monkeypatch, capsys):
    monkeypatch.delenv("BAMBU_ALLOW_COMMANDS", raising=False)
    def fail(*args, **kwargs):
        pytest.fail("network attempted")
    monkeypatch.setattr(server, "read_report", fail)
    assert cli.main(["pause-print"]) == 1
    assert "commands disabled" in json.loads(capsys.readouterr().err)["error"]


def test_no_mcp_imports():
    for path in (Path(__file__).parents[1] / "src/bambu_mcp").rglob("*.py"):
        tree = ast.parse(path.read_text())
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                assert all(alias.name.split(".")[0] != "mcp" for alias in node.names), path
            if isinstance(node, ast.ImportFrom):
                assert not node.module or node.module.split(".")[0] != "mcp", path
