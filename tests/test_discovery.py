import json
from unittest.mock import MagicMock

import pytest

from bambu_mcp import cli, server
from bambu_mcp.printer import client, discovery

MAC = "aa:bb:cc:00:11:22"
MACOS = "? (192.168.1.1) at 0:1b:2:3:4:5 on en0 ifscope [ethernet]\n? (192.168.1.52) at aa:bb:cc:00:11:22 on en0 ifscope [ethernet]\n"
LINUX = "? (10.0.0.7) at AA:BB:CC:00:11:22 [ether] on eth0\n"
INCOMPLETE = "? (192.168.1.9) at (incomplete) on en0 ifscope [ethernet]\n"


def arp(*outputs):
    return MagicMock(side_effect=[MagicMock(stdout=o) for o in outputs])


@pytest.mark.parametrize("text", ["aa-bb-cc-00-11-22", "AA:BB:CC:00:11:22", "aabb.cc00.1122", "aabbcc001122"])
def test_normalize(text):
    assert discovery.normalize_mac(text) == "aabbcc001122"


@pytest.mark.parametrize("text", ["", "aabbcc00112", "zz:bb:cc:00:11:22"])
def test_normalize_invalid(text):
    with pytest.raises(ValueError, match="printer_mac is not a valid MAC address") as exc:
        discovery.normalize_mac(text)
    assert text not in str(exc.value) or not text


def test_parse_macos_linux_incomplete(monkeypatch):
    monkeypatch.setattr(discovery.subprocess, "run", arp(MACOS, LINUX, INCOMPLETE))
    assert discovery._arp_lookup("aabbcc001122") == "192.168.1.52"
    assert discovery._arp_lookup("aabbcc001122") == "10.0.0.7"
    assert discovery._arp_lookup("aabbcc001122") is None


def test_wake_sweep_then_found(monkeypatch):
    monkeypatch.setattr(discovery.subprocess, "run", arp(INCOMPLETE, MACOS))
    monkeypatch.setattr(discovery.time, "sleep", lambda s: None)
    sock = MagicMock()
    sock.getsockname.return_value = ("192.168.1.10", 5)
    monkeypatch.setattr(discovery.socket, "socket", lambda *a: sock)
    assert discovery.find_ip_by_mac(MAC) == "192.168.1.52"
    sock.connect.assert_called_once_with(("192.0.2.1", 9))
    assert sock.sendto.call_count == 253
    sock.sendto.assert_any_call(b"", ("192.168.1.52", 9))


def test_arp_missing(monkeypatch):
    monkeypatch.setattr(discovery.subprocess, "run", MagicMock(side_effect=FileNotFoundError))
    monkeypatch.setattr(discovery.time, "sleep", lambda s: None)
    monkeypatch.setattr(discovery.socket, "socket", MagicMock(side_effect=OSError))
    assert discovery.find_ip_by_mac(MAC, timeout=0) is None


@pytest.fixture
def home(monkeypatch, tmp_path):
    for var in ("BAMBU_IP", "BAMBU_MAC", "BAMBU_SERIAL", "BAMBU_ACCESS_CODE"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("BAMBU_STUDIO_AI_HOME", str(tmp_path))

    def write(**cfg):
        (tmp_path / "config.json").write_text(json.dumps({"serial": "s", **cfg}))
    return write


def test_resolve_mac_only(monkeypatch, home):
    home(printer_mac=MAC)
    monkeypatch.setattr(server, "find_ip_by_mac", lambda mac: "10.0.0.7")
    assert server.resolve_printer_settings().ip == "10.0.0.7"
    monkeypatch.setattr(server, "find_ip_by_mac", lambda mac: None)
    with pytest.raises(client.PrinterUnreachableError, match="no device with the configured MAC"):
        server.resolve_printer_settings()


def test_resolve_both_falls_back(monkeypatch, home):
    home(printer_mac=MAC, printer_ip="10.0.0.9")
    monkeypatch.setattr(server, "find_ip_by_mac", lambda mac: None)
    assert server.resolve_printer_settings().ip == "10.0.0.9"


def test_resolve_ip_only_no_lookup(monkeypatch, home):
    home(printer_ip="10.0.0.9")
    monkeypatch.setattr(server, "find_ip_by_mac", lambda mac: pytest.fail("no lookup"))
    assert server.resolve_printer_settings().ip == "10.0.0.9"


def test_doctor_live_mac(monkeypatch, home, tmp_path, capsys):
    home(printer_mac=MAC)
    studio = tmp_path / "studio"
    studio.write_text("x")
    studio.chmod(0o755)
    monkeypatch.setenv("BAMBU_STUDIO_BIN", str(studio))
    monkeypatch.setattr("bambu_mcp.printer.discovery.find_ip_by_mac", lambda mac: "10.0.0.7")
    probed = []
    monkeypatch.setattr(client, "probe_port", lambda host, port, t: probed.append(host))
    cli.main(["doctor", "--live", "--json"])
    checks = {c["name"]: c for c in json.loads(capsys.readouterr().out)["checks"]}
    assert checks["mac"]["status"] == "ok" and "10.0.0.7" in checks["mac"]["detail"]
    assert set(probed) == {"10.0.0.7"}
