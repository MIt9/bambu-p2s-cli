import json
import socket
import ssl
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock

import pytest

from bambu_mcp import cli, registry, server
from bambu_mcp.printer import client
from bambu_mcp.supervisor.journal import Journal


@pytest.mark.parametrize("failure, expected", [(socket.timeout(), "does not answer"),
                                              (ConnectionRefusedError(), "is closed")])
def test_probe_failures(monkeypatch, failure, expected):
    monkeypatch.setattr(socket, "create_connection", MagicMock(side_effect=failure))
    with pytest.raises(client.PrinterUnreachableError, match=expected):
        client.probe_port("192.0.2.1", 8883, 10)
    socket.create_connection.assert_called_once_with(("192.0.2.1", 8883), timeout=3.0)


def test_report_after_probe(monkeypatch):
    sock = MagicMock()
    monkeypatch.setattr(socket, "create_connection", MagicMock(return_value=sock))
    mqtt = MagicMock()
    monkeypatch.setattr(client, "create_mqtt_client", lambda settings: mqtt)
    monkeypatch.setattr(client.threading.Event, "wait", lambda self, timeout: True)
    assert client.read_report(client.PrinterSettings("192.0.2.1", "serial", "code")) == {}
    mqtt.connect_async.assert_called_once()
    sock.__exit__.assert_called_once()


@pytest.mark.parametrize("exception, code", [
    (client.PrinterUnreachableError("offline"), "printer_unreachable"),
    (client.PrinterAuthError("auth"), "auth_failed"),
    (server.PrinterNotConfiguredError("missing"), "not_configured"),
])
def test_error_codes(monkeypatch, capsys, exception, code):
    def fail():
        raise exception
    monkeypatch.setitem(registry.TOOLS, "test_fail", fail)
    assert cli.main(["test-fail"]) == 1
    assert json.loads(capsys.readouterr().err)["code"] == code


def test_disabled_code(monkeypatch, capsys):
    monkeypatch.delenv("BAMBU_ALLOW_COMMANDS", raising=False)
    assert cli.main(["pause-print"]) == 1
    assert json.loads(capsys.readouterr().err)["code"] == "commands_disabled"


@pytest.mark.parametrize("bad_port, expected", [(8883, 1), (990, 0)])
def test_doctor_live(monkeypatch, tmp_path, capsys, bad_port, expected):
    studio = tmp_path / "studio"
    studio.write_text("test")
    studio.chmod(0o755)
    monkeypatch.setenv("BAMBU_STUDIO_BIN", str(studio))
    monkeypatch.setenv("BAMBU_IP", "192.0.2.1")
    monkeypatch.setenv("BAMBU_SERIAL", "serial")
    monkeypatch.setattr(cli.platform, "system", lambda: "Linux")
    def probe(ip, port, timeout):
        if port == bad_port:
            raise client.PrinterUnreachableError("offline")
    monkeypatch.setattr(client, "probe_port", probe)
    assert cli.main(["doctor", "--live", "--json"]) == expected
    data = json.loads(capsys.readouterr().out)
    assert data["ok"] == (expected == 0)
    assert any(c["status"] == "unreachable" for c in data["checks"])


def test_supervisor_status(tmp_path, monkeypatch):
    monkeypatch.setattr(server, "get_workdir", lambda: tmp_path)
    assert server.supervisor_status()["events_total"] == 0
    journal = Journal(tmp_path / "supervisor")
    journal.append_event({"ts": (datetime.now(timezone.utc) - timedelta(days=2)).isoformat(),
                          "kind": "old", "severity": "info"})
    result = server.supervisor_status()
    assert result["journal_exists"] and result["events_total"] == 1
    assert result["last_event_kind"] == "old" and "stale" in result["note"]


def test_tls_context(monkeypatch, tmp_path):
    monkeypatch.setenv("BAMBU_STUDIO_AI_HOME", str(tmp_path))
    monkeypatch.delenv("BAMBU_PRINTER_CA_FILE", raising=False)
    assert client.printer_tls_context()[0].verify_mode == ssl.CERT_NONE
    monkeypatch.setenv("BAMBU_PRINTER_CA_FILE", str(tmp_path / "missing"))
    with pytest.raises(ValueError, match="Printer certificate file not found"):
        client.printer_tls_context()
    pem = tmp_path / "ca.pem"
    pem.write_text(TEST_CA_PEM)
    monkeypatch.setenv("BAMBU_PRINTER_CA_FILE", str(pem))
    context, verifying = client.printer_tls_context()
    assert verifying and context.verify_mode == ssl.CERT_REQUIRED


# Self-signed throwaway certificate (CN=TESTSERIAL, no private key kept).
TEST_CA_PEM = """-----BEGIN CERTIFICATE-----
MIIBgDCCASegAwIBAgIUXTDAVvoFhzQOinYcTyO1vuro4TQwCgYIKoZIzj0EAwIw
FTETMBEGA1UEAwwKVEVTVFNFUklBTDAgFw0yNjExMTUxNjMwMDRaGA8yMTI2MTAy
MjE2MzAwNFowFTETMBEGA1UEAwwKVEVTVFNFUklBTDBZMBMGByqGSM49AgEGCCqG
SM49AwEHA0IABKAY+ocK7g4xJbqZDOAlooQ9XlVoFxP5+GjG/fEr5JjqIhU8ZfOg
WJbedCt6ie6e3K27Jrt9PKIX5cmd+zzNvryjUzBRMB0GA1UdDgQWBBR/pcofIdcc
vBdEwAY/EvMb86Bn3DAfBgNVHSMEGDAWgBR/pcofIdccvBdEwAY/EvMb86Bn3DAP
BgNVHRMBAf8EBTADAQH/MAoGCCqGSM49BAMCA0cAMEQCIEaISJ/3XAA+fyIghkFS
0KhdzTLR1CMPMnM+7kq+YzYDAiA6gWmYercRvxgNMuxkAwMkDgCEyZe6NMaoluaR
2OA5ew==
-----END CERTIFICATE-----
"""


def test_no_report_code(monkeypatch, capsys):
    def fail():
        raise client.PrinterConnectionError("no report")
    monkeypatch.setitem(registry.TOOLS, "test_fail", fail)
    assert cli.main(["test-fail"]) == 1
    assert json.loads(capsys.readouterr().err)["code"] == "printer_no_report"


def test_doctor_plain_text_unchanged(monkeypatch, tmp_path, capsys):
    studio = tmp_path / "studio"
    studio.write_text("test")
    studio.chmod(0o755)
    monkeypatch.setenv("BAMBU_STUDIO_BIN", str(studio))
    monkeypatch.setenv("BAMBU_IP", "192.0.2.1")
    monkeypatch.setenv("BAMBU_SERIAL", "serial")
    monkeypatch.setattr(cli.platform, "system", lambda: "Linux")
    monkeypatch.setattr(cli.shutil, "which", lambda name: None)
    monkeypatch.setattr(client, "probe_port", lambda *a, **k: pytest.fail("plain doctor must not probe"))
    assert cli.main(["doctor"]) == 0
    lines = capsys.readouterr().out.splitlines()
    assert [line.split(":")[0] for line in lines[:6]] == ["Host", "Config", "Workdir", "Supervisor", "Studio", "Presets"]
    assert lines[6:] == [
        "OK: Bambu Studio executable",
        "OPTIONAL MISSING: ffmpeg",
        "OPTIONAL MISSING: claude",
        "OK: printer IP and serial configured",
        "Access code, Keychain, Studio CLI capabilities and live connectivity are not checked.",
    ]
