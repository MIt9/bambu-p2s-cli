import json
import struct
from pathlib import Path

import pytest

from bambu_mcp import cli, config, server
from bambu_mcp.supervisor.journal import get_supervisor_dir


@pytest.fixture
def settings(tmp_path, monkeypatch):
    directory = tmp_path / "settings"
    directory.mkdir()
    monkeypatch.setenv("BAMBU_STUDIO_AI_HOME", str(directory))
    monkeypatch.delenv("BAMBU_MCP_WORKDIR", raising=False)
    monkeypatch.delenv("BAMBU_SUPERVISOR_DIR", raising=False)
    return directory


def test_shared_relative_paths_independent_of_cwd(settings, monkeypatch, tmp_path):
    (settings / "config.json").write_text(json.dumps({"workdir": "data", "studio_bin": "runtime/studio"}))
    monkeypatch.chdir(tmp_path)
    assert server.get_workdir() == settings / "data"
    assert get_supervisor_dir() == settings / "data/supervisor"
    assert server.get_studio_bin() == settings / "runtime/studio"
    monkeypatch.chdir(settings)
    assert server.get_workdir() == settings / "data"
    monkeypatch.setenv("BAMBU_MCP_WORKDIR", str(tmp_path / "override"))
    assert get_supervisor_dir() == tmp_path / "override/supervisor"


@pytest.mark.parametrize("contents", ["{bad", "[]", '"secret-value"'])
def test_invalid_config_reports_no_contents(settings, contents):
    (settings / "config.json").write_text(contents)
    with pytest.raises(ValueError) as error:
        config.load_config()
    assert contents not in str(error.value)


def test_init_preserves_existing_configuration(settings):
    assert cli.initialize() == 0
    path = settings / "config.json"
    path.write_text('{"printer_ip":"existing"}')
    assert cli.initialize() == 0
    assert path.read_text() == '{"printer_ip":"existing"}'


def test_doctor_missing_dependencies_no_secrets(settings, monkeypatch, capsys):
    (settings / "config.json").write_text(json.dumps({"studio_bin": "absent", "access_code": "NEVER-PRINT"}))
    monkeypatch.setattr(cli.shutil, "which", lambda _: None)
    assert cli.doctor() == 1
    output = capsys.readouterr().out
    assert "ERROR" in output
    assert "NEVER-PRINT" not in output


def test_studio_discovery_prefers_bundled_then_official(settings):
    assert config.default_studio_bin() == Path("/Applications/BambuStudio.app/Contents/MacOS/BambuStudio")
    executable = settings / "runtime/BambuStudio.app/Contents/MacOS/BambuStudio"
    executable.parent.mkdir(parents=True)
    executable.touch()
    assert config.default_studio_bin() == executable


def test_doctor_rejects_arm_binary_on_intel(settings, monkeypatch, capsys):
    executable = settings / "studio"
    executable.write_bytes(b"\xcf\xfa\xed\xfe" + struct.pack("<I", 0x0100000C))
    executable.chmod(0o700)
    (settings / "config.json").write_text(json.dumps({"studio_bin": "studio", "printer_ip": "example", "serial": "hidden"}))
    monkeypatch.setattr(cli.platform, "system", lambda: "Darwin")
    monkeypatch.setattr(cli.platform, "machine", lambda: "x86_64")
    assert cli.doctor() == 1
    assert "ERROR: Studio architecture: arm64" in capsys.readouterr().out


def test_universal_binary_supports_both_architectures(tmp_path):
    path = tmp_path / "universal"
    path.write_bytes(b"\xca\xfe\xba\xbe" + struct.pack(">I", 2) +
                     struct.pack(">IIIII", 0x01000007, 0, 0, 0, 0) +
                     struct.pack(">IIIII", 0x0100000C, 0, 0, 0, 0))
    assert cli.binary_architectures(path) == {"x86_64", "arm64"}


def test_default_user_datadir_order(settings, monkeypatch, tmp_path):
    home = tmp_path / "home"
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setattr(config, "__file__", str(tmp_path / "a/b/c/config.py"))
    assert config.default_user_datadir() == settings / "studio-data"
    official = home / "Library/Application Support/BambuStudio"
    official.mkdir(parents=True)
    assert config.default_user_datadir() == official
    (tmp_path / ".studio-data").mkdir()
    assert config.default_user_datadir() == tmp_path / ".studio-data"
