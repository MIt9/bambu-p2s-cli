from __future__ import annotations

import os
from contextlib import contextmanager
import json
import socket
import ssl
import subprocess
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from bambu_mcp.registry import Image

from bambu_mcp import server
from bambu_mcp.printer import (
    PrinterConnectionError,
    PrinterSettings,
    grab_frame,
)


@pytest.fixture(autouse=True)
def isolate_camera_configuration(tmp_path, monkeypatch, request):
    if request.node.name == "test_camera_live":
        return
    monkeypatch.setenv("BAMBU_STUDIO_AI_HOME", str(tmp_path))
    monkeypatch.delenv("BAMBU_CAMERA_CA_FILE", raising=False)
    monkeypatch.delenv("BAMBU_CAMERA_VERIFY_HOST", raising=False)


@pytest.fixture
def mock_printer_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    monkeypatch.setenv("BAMBU_IP", "192.168.1.100")
    monkeypatch.setenv("BAMBU_SERIAL", "01P00A123456789")
    monkeypatch.setenv("BAMBU_ACCESS_CODE", "testaccess123")
    monkeypatch.setenv("BAMBU_MCP_WORKDIR", str(tmp_path))
    monkeypatch.setenv("BAMBU_STUDIO_AI_HOME", str(tmp_path))
    return tmp_path


# ---------------------------------------------------------------------------
# 1. Argv construction and width scaling
# ---------------------------------------------------------------------------


def test_camera_argv_construction_with_scale(mock_printer_env: Path, monkeypatch: pytest.MonkeyPatch):
    captured_argv: list[str] = []
    captured_timeout: float | None = None

    def fake_run(argv, capture_output=True, text=True, timeout=None):
        nonlocal captured_argv, captured_timeout
        captured_argv = list(argv)
        captured_timeout = timeout
        out_file = Path(argv[-1])
        out_file.parent.mkdir(parents=True, exist_ok=True)
        out_file.write_bytes(b"\xff\xd8\xff\xe0" + b"\x00" * 32)
        return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")

    monkeypatch.setattr(subprocess, "run", fake_run)

    image = server.get_camera_frame(width=960, timeout=15)
    assert isinstance(image, Image)
    assert image.path is not None
    assert image.path.is_file()
    assert image.path.read_bytes().startswith(b"\xff\xd8")

    assert "-rtsp_transport" in captured_argv
    idx = captured_argv.index("-rtsp_transport")
    assert captured_argv[idx + 1] == "tcp"

    assert "rtsps://bblp:testaccess123@192.168.1.100:322/streaming/live/1" in captured_argv

    assert "-frames:v" in captured_argv
    f_idx = captured_argv.index("-frames:v")
    assert captured_argv[f_idx + 1] == "1"

    assert "-vf" in captured_argv
    vf_idx = captured_argv.index("-vf")
    assert captured_argv[vf_idx + 1] == "scale=960:-2"

    assert captured_timeout == 15.0


def test_camera_argv_no_width(mock_printer_env: Path, monkeypatch: pytest.MonkeyPatch):
    captured_argv: list[str] = []

    def fake_run(argv, capture_output=True, text=True, timeout=None):
        nonlocal captured_argv
        captured_argv = list(argv)
        out_file = Path(argv[-1])
        out_file.parent.mkdir(parents=True, exist_ok=True)
        out_file.write_bytes(b"\xff\xd8\xff\xe0" + b"\x00" * 32)
        return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")

    monkeypatch.setattr(subprocess, "run", fake_run)

    image = server.get_camera_frame(width=None)
    assert isinstance(image, Image)
    assert "-vf" not in captured_argv


# ---------------------------------------------------------------------------
# 2. Width range validation
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("bad_width", [159, 1921, 0, -1, "960", True, False, 100.0])
def test_camera_width_out_of_range(mock_printer_env: Path, bad_width):
    with pytest.raises(ValueError) as excinfo:
        server.get_camera_frame(width=bad_width)  # type: ignore[arg-type]
    assert "width must be an integer between 160 and 1920" in str(excinfo.value)


# ---------------------------------------------------------------------------
# 3. Security: access code never leaked on failure
# ---------------------------------------------------------------------------


def test_camera_ffmpeg_failure_sanitizes_access_code(
    mock_printer_env: Path, monkeypatch: pytest.MonkeyPatch
):
    secret_code = "SUPER_SECRET_LAN_CODE_98765"
    monkeypatch.setenv("BAMBU_ACCESS_CODE", secret_code)

    def fake_run(argv, capture_output=True, text=True, timeout=None):
        stderr = (
            f"[rtsp @ 0x123] rtsps://bblp:{secret_code}@192.168.1.100:322/streaming/live/1: Connection refused"
        )
        return subprocess.CompletedProcess(argv, 1, stdout="", stderr=stderr)

    monkeypatch.setattr(subprocess, "run", fake_run)

    with pytest.raises(PrinterConnectionError) as excinfo:
        server.get_camera_frame()

    err_msg = str(excinfo.value)
    assert secret_code not in err_msg
    assert "camera unreachable — enable 'LAN Only Liveview' on the printer screen" in err_msg


def test_camera_timeout_sanitizes_access_code(
    mock_printer_env: Path, monkeypatch: pytest.MonkeyPatch
):
    secret_code = "SUPER_SECRET_LAN_CODE_98765"
    monkeypatch.setenv("BAMBU_ACCESS_CODE", secret_code)

    def fake_run(argv, capture_output=True, text=True, timeout=None):
        raise subprocess.TimeoutExpired(
            cmd=argv,
            timeout=20,
            stderr=f"Connection to bblp:{secret_code}@192.168.1.100 timed out",
        )

    monkeypatch.setattr(subprocess, "run", fake_run)

    with pytest.raises(PrinterConnectionError) as excinfo:
        server.get_camera_frame()

    err_msg = str(excinfo.value)
    assert secret_code not in err_msg
    assert "camera unreachable — enable 'LAN Only Liveview' on the printer screen" in err_msg


def test_camera_empty_file_error(mock_printer_env: Path, monkeypatch: pytest.MonkeyPatch):
    def fake_run(argv, capture_output=True, text=True, timeout=None):
        out_file = Path(argv[-1])
        out_file.parent.mkdir(parents=True, exist_ok=True)
        out_file.write_bytes(b"")  # 0 bytes
        return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")

    monkeypatch.setattr(subprocess, "run", fake_run)

    with pytest.raises(PrinterConnectionError) as excinfo:
        server.get_camera_frame()
    assert "empty output file" in str(excinfo.value)


# ---------------------------------------------------------------------------
# 4. Retention cleanup (keeps only latest 20 files)
# ---------------------------------------------------------------------------


def test_camera_cleanup_keeps_20_files(mock_printer_env: Path, monkeypatch: pytest.MonkeyPatch):
    camera_dir = mock_printer_env / "camera"
    camera_dir.mkdir(parents=True, exist_ok=True)

    base_time = 1000000.0
    for i in range(25):
        dummy = camera_dir / f"old_frame_{i:02d}.jpg"
        dummy.write_bytes(b"\xff\xd8\xff\xe0dummy")
        file_mtime = base_time + i
        os.utime(dummy, (file_mtime, file_mtime))

    assert len(list(camera_dir.glob("*.jpg"))) == 25

    def fake_run(argv, capture_output=True, text=True, timeout=None):
        out_file = Path(argv[-1])
        out_file.parent.mkdir(parents=True, exist_ok=True)
        out_file.write_bytes(b"\xff\xd8\xff\xe0" + b"\x00" * 32)
        now = base_time + 100
        os.utime(out_file, (now, now))
        return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")

    monkeypatch.setattr(subprocess, "run", fake_run)

    image = server.get_camera_frame()
    assert image.path is not None
    assert image.path.is_file()

    remaining_files = sorted(camera_dir.glob("*.jpg"), key=lambda p: p.stat().st_mtime)
    assert len(remaining_files) == 20
    # Oldest 6 files (00 to 05) were pruned
    for i in range(6):
        assert not (camera_dir / f"old_frame_{i:02d}.jpg").exists()
    # Newest ones (06 to 24) plus newly added file exist
    for i in range(6, 25):
        assert (camera_dir / f"old_frame_{i:02d}.jpg").exists()
    assert image.path.exists()


# ---------------------------------------------------------------------------
# 5. Missing configuration and ffmpeg handling
# ---------------------------------------------------------------------------


def test_camera_missing_config(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    monkeypatch.delenv("BAMBU_IP", raising=False)
    monkeypatch.delenv("BAMBU_SERIAL", raising=False)
    monkeypatch.delenv("BAMBU_ACCESS_CODE", raising=False)
    monkeypatch.setenv("BAMBU_STUDIO_AI_HOME", str(tmp_path))

    with pytest.raises(ValueError) as excinfo:
        server.get_camera_frame()

    msg = str(excinfo.value)
    assert "Printer not configured" in msg
    assert "ip" in msg
    assert "serial" in msg
    assert "access_code" in msg


def test_camera_missing_ffmpeg(mock_printer_env: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr("shutil.which", lambda cmd: None)
    monkeypatch.setattr("pathlib.Path.is_file", lambda self: False)

    settings = PrinterSettings(ip="192.168.1.100", serial="01P00A123456789", access_code="12345678")
    with pytest.raises(RuntimeError) as excinfo:
        grab_frame(settings, mock_printer_env / "out.jpg")
    assert "ffmpeg not found" in str(excinfo.value)


def test_camera_pinned_connection_uses_loopback_and_tcp_only(mock_printer_env, monkeypatch):
    from bambu_mcp.printer import camera

    certificate = mock_printer_env / "camera.pem"
    certificate.write_text("test certificate")
    (mock_printer_env / "config.json").write_text(json.dumps({
        "camera_ca_file": "camera.pem", "camera_verify_host": "01P00A123456789"}))
    observed = {}

    @contextmanager
    def bridge(settings, ca_file, verify_host, timeout):
        observed.update(ca_file=ca_file, verify_host=verify_host)
        yield "rtsp://bblp:testaccess123@127.0.0.1:12345/streaming/live/1"
        observed["closed"] = True

    def fake_run(argv, **kwargs):
        observed["argv"] = argv
        Path(argv[-1]).write_bytes(b"\xff\xd8image")
        return subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr(camera, "_verified_rtsp_bridge", bridge)
    monkeypatch.setattr(subprocess, "run", fake_run)
    server.get_camera_frame()
    assert observed["closed"]
    assert observed["ca_file"] == certificate
    assert observed["verify_host"] == "01P00A123456789"
    argv = observed["argv"]
    assert argv[argv.index("-protocol_whitelist")+1] == "tcp"
    assert "-tls_verify" not in argv  # TLS is verified by the bridge, never disabled in ffmpeg.


def test_camera_pin_requires_expected_printer_identity(mock_printer_env):
    from bambu_mcp.printer.camera import _verified_rtsp_bridge
    settings = PrinterSettings(ip="fake", serial="expected", access_code="secret")
    with pytest.raises(ValueError, match="must match"):
        with _verified_rtsp_bridge(settings, mock_printer_env / "missing.pem", "other", 1):
            pass


def test_camera_missing_pin_fails_closed(mock_printer_env, monkeypatch):
    (mock_printer_env / "config.json").write_text(json.dumps({"camera_ca_file": "missing.pem"}))
    monkeypatch.setattr(subprocess, "run", lambda *a, **kw: pytest.fail("must not start ffmpeg"))
    with pytest.raises(ValueError, match="certificate file not found"):
        server.get_camera_frame()


def test_camera_malformed_pin_fails_before_network_or_ffmpeg(mock_printer_env, monkeypatch):
    from bambu_mcp.printer import camera
    pin = mock_printer_env / "invalid.pem"
    pin.write_text("not a certificate")
    (mock_printer_env / "config.json").write_text(json.dumps({"camera_ca_file": str(pin)}))
    monkeypatch.setattr(subprocess, "run", lambda *a, **kw: pytest.fail("must not start ffmpeg"))
    monkeypatch.setattr(camera.socket, "socket", lambda *a, **kw: pytest.fail("must not open listener"))
    with pytest.raises(ssl.SSLError):
        server.get_camera_frame()


def test_camera_timeout_closes_verified_bridge(mock_printer_env, monkeypatch):
    from bambu_mcp.printer import camera
    pin = mock_printer_env / "pin.pem"
    pin.write_text("test certificate")
    (mock_printer_env / "config.json").write_text(json.dumps({"camera_ca_file": str(pin)}))
    closed = []

    @contextmanager
    def bridge(*_args):
        try:
            yield "rtsp://bblp:testaccess123@127.0.0.1:12345/streaming/live/1"
        finally:
            closed.append(True)

    def timeout(argv, **kwargs):
        raise subprocess.TimeoutExpired(argv, kwargs["timeout"], stderr="testaccess123 timed out")

    monkeypatch.setattr(camera, "_verified_rtsp_bridge", bridge)
    monkeypatch.setattr(subprocess, "run", timeout)
    with pytest.raises(PrinterConnectionError) as error:
        server.get_camera_frame(timeout=1)
    assert closed == [True]
    assert "testaccess123" not in str(error.value)


def test_rtsp_framing_rewrites_only_request_line():
    from bambu_mcp.printer.camera import _rtsp_requests
    prefix, remote = b"rtsp://127.0.0.1:1234", b"rtsps://printer:322"
    original = (b"DESCRIBE rtsp://127.0.0.1:1234/streaming/live/1 RTSP/1.0\r\n"
                b'Authorization: Digest uri="rtsp://127.0.0.1:1234/streaming/live/1", response="abc"\r\n\r\n')
    data = bytearray(original[:30])
    assert _rtsp_requests(data, prefix, remote) == []
    data.extend(original[30:])
    result = _rtsp_requests(data, prefix, remote)
    assert result[0].startswith(b"DESCRIBE rtsps://printer:322/streaming/live/1 RTSP/1.0")
    assert b'uri="rtsp://127.0.0.1:1234/streaming/live/1"' in result[0]
    assert not data


def test_rtsp_framing_preserves_sdp_lengths_and_rtp():
    from bambu_mcp.printer.camera import _rtsp_requests
    body = b"a=control:rtsps://printer/streaming/live/1/track1\r\n"
    response = b"RTSP/1.0 200 OK\r\nContent-Length: " + str(len(body)).encode() + b"\r\n\r\n" + body
    frame = b"$\x00\x00\x06binary"
    data = bytearray(response[:-4])
    assert not _rtsp_requests(data, b"local", b"remote")
    data.extend(response[-4:] + frame[:3])
    assert _rtsp_requests(data, b"local", b"remote") == [response]
    data.extend(frame[3:])
    assert _rtsp_requests(data, b"local", b"remote") == [frame]


@pytest.mark.parametrize("content", [b"RTSP/1.0 301 Moved\r\nLocation: rtsps://other/\r\n\r\n",
                                     b"OPTIONS / RTSP/1.0\r\nContent-Length: 1048577\r\n\r\n",
                                     b"x" * 65537])
def test_rtsp_framing_rejects_escape_and_excessive_buffers(content):
    from bambu_mcp.printer.camera import _rtsp_requests
    with pytest.raises(ValueError):
        _rtsp_requests(bytearray(content), b"local", b"remote")


def test_verified_bridge_closes_worker_and_verifies_hostname(mock_printer_env, monkeypatch):
    from bambu_mcp.printer import camera

    client, client_peer = socket.socketpair()
    upstream, upstream_peer = socket.socketpair()
    values = {}

    class Listener:
        def bind(self, address):
            values["bind"] = address
        def listen(self, count):
            assert count == 1
        def settimeout(self, timeout):
            pass
        def getsockname(self):
            return ("127.0.0.1", 1234)
        def accept(self):
            return client, ("127.0.0.1", 5678)
        def close(self):
            values["listener_closed"] = True

    class VerifiedSocket:
        def __getattr__(self, name):
            return getattr(upstream, name)
        def do_handshake(self):
            values["handshake"] = True
        def pending(self):
            return 0

    context = SimpleNamespace(verify_flags=0)
    def wrap(raw, server_hostname, do_handshake_on_connect):
        values["hostname"] = server_hostname
        assert not do_handshake_on_connect
        return VerifiedSocket()
    context.wrap_socket = wrap
    def verified_context(cafile):
        values["cafile"] = cafile
        return context
    monkeypatch.setattr(camera.ssl, "create_default_context", verified_context)
    monkeypatch.setattr(camera.socket, "socket", lambda *_args: Listener())
    monkeypatch.setattr(camera.socket, "create_connection", lambda *_args, **_kw: upstream)
    settings = PrinterSettings(ip="printer", serial="device-serial", access_code="secret")
    try:
        with camera._verified_rtsp_bridge(settings, mock_printer_env / "pin.pem", settings.serial, 3) as url:
            assert "127.0.0.1:1234" in url
            client_peer.sendall(b"OPTIONS rtsp://127.0.0.1:1234/test RTSP/1.0\r\n\r\n")
            upstream_peer.settimeout(2)
            assert upstream_peer.recv(4096) == b"OPTIONS rtsps://printer:322/test RTSP/1.0\r\n\r\n"
            upstream_peer.sendall(b"RTSP/1.0 200 OK\r\n\r\n")
            client_peer.settimeout(2)
            assert client_peer.recv(4096) == b"RTSP/1.0 200 OK\r\n\r\n"
        assert values["bind"] == ("127.0.0.1", 0)
        assert values["hostname"] == settings.serial
        assert values["handshake"] and values["listener_closed"]
        assert context.verify_flags & ssl.VERIFY_X509_PARTIAL_CHAIN
        assert context.hostname_checks_common_name
        assert not any(t.name == "camera-verified-tls" and t.is_alive() for t in threading.enumerate())
    finally:
        client_peer.close()
        upstream_peer.close()


# ---------------------------------------------------------------------------
# 6. Live printer test (gated by BAMBU_LIVE=1)
# ---------------------------------------------------------------------------


@pytest.mark.skipif(
    os.environ.get("BAMBU_LIVE") != "1",
    reason="Live printer test skipped unless BAMBU_LIVE=1 is set",
)
def test_camera_live():
    image = server.get_camera_frame()
    assert isinstance(image, Image)
    assert image.path is not None
    assert image.path.is_file()
    data = image.path.read_bytes()
    assert len(data) > 0
    assert data[:2] == b"\xff\xd8"
