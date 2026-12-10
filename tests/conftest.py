from __future__ import annotations

from pathlib import Path

import pytest
import socket
import subprocess

from bambu_mcp import server


@pytest.fixture(autouse=True)
def forbid_live_io(monkeypatch):
    """Fail closed if a test accidentally reaches a real service or Keychain."""
    def forbidden(*args, **kwargs):
        raise AssertionError("Live network access is forbidden in tests")

    monkeypatch.setattr(socket.socket, "connect", forbidden)
    monkeypatch.setattr(socket.socket, "connect_ex", forbidden)
    original_run = subprocess.run

    def local_run(args, *a, **kw):
        if isinstance(args, (list, tuple)) and args and Path(str(args[0])).name == "security":
            raise AssertionError("Live Keychain access is forbidden in tests")
        return original_run(args, *a, **kw)

    monkeypatch.setattr(subprocess, "run", local_run)


@pytest.fixture(autouse=True)
def isolate_bambu_workdir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("BAMBU_MCP_WORKDIR", str(tmp_path))
    server._preset_cache = None
    yield tmp_path
    server._preset_cache = None
@pytest.fixture(autouse=True)
def mock_command_probe(monkeypatch):
    """Existing command tests use fake MQTT clients and must never reach the network."""
    import bambu_mcp.printer.commands as commands
    monkeypatch.setattr(commands, "probe_port", lambda *args, **kwargs: None)
