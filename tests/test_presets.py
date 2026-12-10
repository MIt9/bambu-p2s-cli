import json
from pathlib import Path

import pytest

from bambu_mcp import server
from bambu_mcp.presets import export_presets


def write(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data))


def test_resolve_and_export(tmp_path, monkeypatch, caplog):
    contents = tmp_path / "BambuStudio.app/Contents"
    binary = contents / "MacOS/BambuStudio"
    binary.parent.mkdir(parents=True)
    binary.touch()
    root = contents / "Resources/profiles"
    index = {f"{kind}_list": [] for kind in ("machine", "process", "filament")}

    def add(kind, entry, data):
        name = f"{kind}/{len(index[kind + '_list'])}.json"
        index[kind + "_list"].append({"name": entry, "sub_path": name})
        write(root / "BBL" / name, data)

    add("machine", "parent", {"name": "parent", "value": "parent", "instantiation": "false"})
    add("machine", "frag1", {"name": "", "value": "fragment", "only_fragment": 1})
    add("machine", "frag2", {"name": "", "value": "fragment2"})
    add("machine", "child", {"name": "child", "inherits": "parent", "include": ["frag1", "frag2"], "value": "own", "host_type": "override", "instantiation": "true", "print_host": "secret"})
    add("machine", "single", {"name": "single", "inherits": "parent", "include": "frag1", "instantiation": "true"})
    add("machine", "missing", {"name": "missing", "inherits": "unknown", "instantiation": "true"})
    add("filament", "base", {"name": "base", "filament_id": "id", "instantiation": "false"})
    add("filament", "fil", {"name": "fil", "inherits": "base", "instantiation": "true"})
    write(root / "BBL.json", index)
    userdir = tmp_path / "userdata"
    write(userdir / "user/u/machine/base/base.json", {"name": "userbase", "custom": 1})
    write(userdir / "user/u/machine/custom.json", {"name": "custom", "inherits": "child", "value": "user"})
    write(userdir / "user/u/machine/bad.json", {"name": "bad", "inherits": "absent"})
    write(userdir / "user/default/machine/ignored.json", {"name": "ignored"})
    monkeypatch.setenv("BAMBU_STUDIO_BIN", str(binary))
    monkeypatch.setenv("BAMBU_USER_DATADIR", str(userdir))
    monkeypatch.setenv("BAMBU_MCP_WORKDIR", str(tmp_path / "work"))
    dest, rows = server._get_presets(refresh=True)
    manifest = json.loads((dest / "manifest.json").read_text())
    assert manifest == {"version": 2, "vendor": "BBL", "profiles": rows}
    by_name = {row["name"]: row for row in rows}
    assert set(by_name) == {"child", "single", "fil", "userbase", "custom"}
    def config(name):
        return json.loads((dest / by_name[name]["file"]).read_text())
    assert config("child")["value"] == "own"
    assert config("child")["host_type"] == "override"
    assert config("single")["value"] == "fragment"
    assert config("child")["only_fragment"] == 1
    assert "print_host" not in config("child")
    assert config("fil")["filament_id"] == "id"
    assert "pressure_advance" in config("fil")
    assert config("custom")["value"] == "user"
    assert by_name["custom"]["source"] == "user" and by_name["custom"]["user_id"] == "u"
    assert config("custom")["from"] == "user"
    assert "unknown parent" in caplog.text


@pytest.mark.skipif(not Path("/Applications/BambuStudio.app").exists(), reason="Studio not installed")
def test_live_studio_profiles(tmp_path):
    binary = Path("/Applications/BambuStudio.app/Contents/MacOS/BambuStudio")
    rows = export_presets(binary, tmp_path / "user", tmp_path / "out")
    machine = next(r for r in rows if r["name"] == "Bambu Lab P2S 0.4 nozzle" and r["type"] == "machine")
    config = json.loads((tmp_path / "out" / machine["file"]).read_text())
    assert "256x256" in str(config["printable_area"])
    assert config["machine_start_gcode"]
    filaments = [json.loads((tmp_path / "out" / r["file"]).read_text()) for r in rows if r["type"] == "filament" and "P2S" in r["name"]]
    assert any(float(f["filament_density"][0] if isinstance(f["filament_density"], list) else f["filament_density"]) > 0 for f in filaments)


def _export(tmp_path, parent_data, user_presets, kind="filament"):
    contents = tmp_path / "S.app/Contents"
    binary = contents / "MacOS/S"
    binary.parent.mkdir(parents=True)
    binary.touch()
    root = contents / "Resources/profiles"
    index = {f"{k}_list": [] for k in ("machine", "process", "filament")}
    index[kind + "_list"].append({"name": "p", "sub_path": f"{kind}/p.json"})
    write(root / "BBL/" / f"{kind}/p.json", {"name": "p", "instantiation": "true", **parent_data})
    write(root / "BBL.json", index)
    for name, data in user_presets.items():
        write(tmp_path / f"ud/user/u/{kind}/{name}.json", {"name": name, **data})
    rows = export_presets(binary, tmp_path / "ud", tmp_path / "out")
    return {r["name"]: json.loads((tmp_path / "out" / r["file"]).read_text()) for r in rows}


def test_user_nil_keeps_parent_element(tmp_path):
    out = _export(tmp_path, {"filament_flow_ratio": ["0.95"] * 3},
                  {"c": {"inherits": "p", "filament_flow_ratio": ["1.045", "nil", "nil"]}})
    assert out["c"]["filament_flow_ratio"] == ["1.045", "0.95", "0.95"]


def test_user_variants_mapped_by_name(tmp_path):
    out = _export(tmp_path, {"filament_extruder_variant": ["A", "B", "C"], "x": ["1", "2", "3"]},
                  {"c": {"inherits": "p", "filament_extruder_variant": ["C", "A"], "x": ["9", "nil"]},
                   "d": {"inherits": "p", "filament_extruder_variant": ["Z", "B"], "x": ["8", "7"]}})
    assert out["c"]["filament_extruder_variant"] == ["A", "B", "C"]
    assert out["c"]["x"] == ["1", "2", "9"]
    assert out["d"]["x"] == ["1", "7", "3"]  # Z unknown to parent: dropped


def test_user_base_preset_gets_all_defaults(tmp_path):
    defaults = json.loads((Path(__file__).parent.parent / "src/bambu_mcp/resources/preset_defaults.json").read_text())["defaults"]["filament"]
    out = _export(tmp_path, {}, {"b": {"inherits": "", "custom": 1}})
    assert all(k in out["b"] for k in defaults) and out["b"]["custom"] == 1
    assert out["b"]["close_additional_fan_first_x_layers"] == defaults["close_additional_fan_first_x_layers"]
    assert out["b"]["filament_id"] == ""


def test_legacy_close_fan_key(tmp_path):
    out = _export(tmp_path, {}, {"b": {"inherits": "", "close_fan_the_first_x_layers": ["5"]},
                                 "c": {"inherits": "", "close_fan_the_first_x_layers": ["5"], "close_additional_fan_first_x_layers": ["2"]}})
    assert out["b"]["close_additional_fan_first_x_layers"] == ["5"]
    assert out["c"]["close_additional_fan_first_x_layers"] == ["2"]
