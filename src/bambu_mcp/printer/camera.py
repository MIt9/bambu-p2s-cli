from __future__ import annotations

import os
from contextlib import contextmanager, nullcontext
import select
import shutil
import socket
import ssl
import subprocess
import threading
import time
from pathlib import Path

from .. import config as app_config
from .client import PrinterConnectionError, PrinterSettings


def _find_ffmpeg() -> str:
    """Locate ffmpeg binary in PATH or fallback to Homebrew location."""
    found = shutil.which("ffmpeg")
    if found:
        return found
    brew_path = Path("/opt/homebrew/bin/ffmpeg")
    if brew_path.is_file():
        return str(brew_path)
    raise RuntimeError("ffmpeg not found: install ffmpeg (e.g. 'brew install ffmpeg') to capture camera frames")


def _sanitize_camera_error(text: str, access_code: str | None = None) -> str:
    """Ensure access code never appears in error messages or logs."""
    if not text:
        return ""
    if access_code and access_code in text:
        text = text.replace(access_code, "***")
    env_code = os.environ.get("BAMBU_ACCESS_CODE")
    if env_code and env_code in text:
        text = text.replace(env_code, "***")
    return text


def _rtsp_requests(buffer: bytearray, local_prefix: bytes, remote_prefix: bytes) -> list[bytes]:
    """Frame RTSP/RTCP; rewrite request lines only and reject redirects out of the bridge."""
    messages = []
    while buffer:
        if buffer[0] == ord("$"):
            if len(buffer) < 4:
                break
            size = 4 + int.from_bytes(buffer[2:4], "big")
            if len(buffer) < size:
                break
            messages.append(bytes(buffer[:size]))
            del buffer[:size]
            continue
        end = buffer.find(b"\r\n\r\n")
        if end < 0:
            if len(buffer) > 65536:
                raise ValueError("RTSP request headers exceed limit")
            break
        header_size = end + 4
        length = 0
        for line in buffer[:end].split(b"\r\n")[1:]:
            if line.lower().startswith(b"content-length:"):
                length = int(line.split(b":", 1)[1])
        if not 0 <= length <= 1024 * 1024:
            raise ValueError("RTSP request body exceeds limit")
        total = header_size + length
        if len(buffer) < total:
            break
        first, separator, rest = bytes(buffer[:total]).partition(b"\r\n")
        if first.startswith(b"RTSP/") and first.split(b" ", 2)[1].startswith(b"3"):
            raise ValueError("Camera redirect outside the verified TLS bridge is not allowed")
        messages.append(first.replace(local_prefix, remote_prefix) + separator + rest)
        del buffer[:total]
    return messages


@contextmanager
def _verified_rtsp_bridge(settings: PrinterSettings, ca_file: Path, verify_host: str, timeout: float):
    """One loopback client, remote verified TLS; works around Apple rejecting CN-only certs."""
    if verify_host != settings.serial:
        raise ValueError("camera_verify_host must match the configured printer serial")
    context = ssl.create_default_context(cafile=str(ca_file))
    context.verify_flags |= ssl.VERIFY_X509_PARTIAL_CHAIN
    # Bambu's device certificate uses its serial in CN and has no subjectAltName.
    context.hostname_checks_common_name = True
    stop = threading.Event()
    opened: list[socket.socket] = []
    errors: list[Exception] = []
    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    listener.bind(("127.0.0.1", 0))
    listener.listen(1)
    listener.settimeout(0.25)
    local_prefix = f"rtsp://127.0.0.1:{listener.getsockname()[1]}".encode()
    remote_prefix = f"rtsps://{settings.ip}:322".encode()

    def relay():
        try:
            deadline = time.monotonic() + timeout
            while not stop.is_set() and time.monotonic() < deadline:
                try:
                    client, _ = listener.accept()
                    break
                except socket.timeout:
                    continue
            else:
                return
            opened.append(client)
            raw = socket.create_connection((settings.ip, 322), timeout=min(timeout, 5))
            opened.append(raw)
            upstream = context.wrap_socket(raw, server_hostname=verify_host, do_handshake_on_connect=False)
            opened.append(upstream)
            upstream.do_handshake()
            client.settimeout(1)
            upstream.settimeout(1)
            buffers = {client: bytearray(), upstream: bytearray()}
            while not stop.is_set() and time.monotonic() < deadline:
                ready, _, _ = select.select([client, upstream], [], [], 0.25)
                if upstream.pending() and upstream not in ready:
                    ready.append(upstream)
                for source in ready:
                    try:
                        data = source.recv(65536)
                    except socket.timeout:
                        continue
                    if not data:
                        return
                    buffers[source].extend(data)
                    for message in _rtsp_requests(buffers[source], local_prefix, remote_prefix):
                        (upstream if source is client else client).sendall(message)
        except Exception as exc:
            if not stop.is_set() and not isinstance(exc, (ConnectionResetError, BrokenPipeError)):
                errors.append(exc)
        finally:
            for stream in opened:
                stream.close()

    thread = threading.Thread(target=relay, name="camera-verified-tls", daemon=True)
    thread.start()
    try:
        yield f"rtsp://bblp:{settings.access_code}@127.0.0.1:{listener.getsockname()[1]}/streaming/live/1"
    finally:
        stop.set()
        listener.close()
        for stream in opened:
            try:
                stream.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
        thread.join(timeout=6)
        if errors:
            error = errors[0]
            detail = type(error).__name__
            if isinstance(error, OSError) and isinstance(error.errno, int):
                detail += f" (errno {error.errno})"
            raise PrinterConnectionError("Camera verified TLS connection failed: " + detail) from None


def _camera_connection(settings: PrinterSettings, timeout: float):
    configuration = app_config.load_config()
    ca_setting = os.environ.get("BAMBU_CAMERA_CA_FILE") or configuration.get("camera_ca_file")
    host = os.environ.get("BAMBU_CAMERA_VERIFY_HOST") or configuration.get("camera_verify_host")
    if not ca_setting:
        if host:
            raise ValueError("camera_verify_host requires camera_ca_file")
        return nullcontext(f"rtsps://bblp:{settings.access_code}@{settings.ip}:322/streaming/live/1")
    ca_file = app_config.path_setting("BAMBU_CAMERA_CA_FILE", "camera_ca_file", str(ca_setting))
    if not ca_file.is_file():
        raise ValueError("Camera certificate file not found")
    return _verified_rtsp_bridge(settings, ca_file, str(host or settings.serial), timeout)


def grab_frame(
    settings: PrinterSettings,
    out_path: Path,
    timeout: float = 20,
    width: int | None = None,
) -> Path:
    """Capture a single JPEG frame from the printer's chamber camera RTSPS stream.

    Args:
        settings: Printer connection settings containing IP and access code.
        out_path: Destination path for the captured JPEG frame.
        timeout: Maximum seconds to wait for ffmpeg to complete (default: 20).
        width: Optional output image width in pixels (160..1920). Height scales proportionally.

    Returns:
        The out_path pointing to the captured JPEG.

    Raises:
        ValueError: If width is not an integer between 160 and 1920.
        RuntimeError: If ffmpeg is not found on the system.
        PrinterConnectionError: If the camera is unreachable, timed out, or produced an empty frame.
    """
    if width is not None:
        if not isinstance(width, int) or isinstance(width, bool) or not (160 <= width <= 1920):
            raise ValueError(f"width must be an integer between 160 and 1920, got {width!r}")

    ffmpeg_bin = _find_ffmpeg()
    out_path.parent.mkdir(parents=True, exist_ok=True)

    # ponytail: access code is visible in local process argv for the ~3 s ffmpeg runs; acceptable on a single-user Mac, move to an RTSP client lib if that changes.
    argv = [
        ffmpeg_bin,
        "-nostdin",
        "-loglevel",
        "error",
        "-rtsp_transport",
        "tcp",
    ]

    try:
        with _camera_connection(settings, timeout) as url:
            if url.startswith("rtsp://bblp:"):
                argv.extend(["-protocol_whitelist", "tcp"])
            argv.extend(["-i", url])
            if width is not None:
                argv.extend(["-vf", f"scale={width}:-2"])
            argv.extend(["-frames:v", "1", "-q:v", "3", "-y", str(out_path)])
            proc = subprocess.run(argv, capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired as exc:
        raw_err = exc.stderr if isinstance(exc.stderr, str) else ""
        cleaned_err = _sanitize_camera_error(raw_err, settings.access_code).strip()
        msg = "camera unreachable — enable 'LAN Only Liveview' on the printer screen (timeout)"
        if cleaned_err:
            msg = f"{msg}: {cleaned_err}"
        raise PrinterConnectionError(_sanitize_camera_error(msg, settings.access_code)) from None

    if proc.returncode != 0:
        cleaned_err = _sanitize_camera_error(proc.stderr or "", settings.access_code).strip()
        stderr_lower = cleaned_err.lower()
        is_unreachable = any(
            pattern in stderr_lower
            for pattern in (
                "connection refused",
                "timed out",
                "timeout",
                "operation timed out",
                "connection reset",
                "failed to connect",
                "no route to host",
                "network is unreachable",
            )
        )
        if is_unreachable:
            msg = (
                f"camera unreachable — enable 'LAN Only Liveview' on the printer screen ({cleaned_err})"
                if cleaned_err
                else "camera unreachable — enable 'LAN Only Liveview' on the printer screen"
            )
        else:
            msg = f"Failed to capture camera frame: {cleaned_err}" if cleaned_err else "Failed to capture camera frame"
        raise PrinterConnectionError(_sanitize_camera_error(msg, settings.access_code))

    if not out_path.is_file() or out_path.stat().st_size == 0:
        raise PrinterConnectionError("camera unreachable — enable 'LAN Only Liveview' on the printer screen (empty output file)")

    return out_path
