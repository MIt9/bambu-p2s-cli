"""TLS port 6000 tunnel client for Bambu Lab printers (BambuTunnelLocal).

Implements login, setup, RPC, media ability check, and chunked model upload
to internal eMMC storage over implicit TLS on port 6000.
"""

from __future__ import annotations

import hashlib
import json
import socket
import ssl
import struct
import uuid
from pathlib import Path
from typing import Any

from bambu_mcp.printer.client import PrinterConnectionError, PrinterSettings, printer_tls_context

PORT = 6000
MAGIC_CLIENT_LOGIN = 0x0101013F
MAGIC_SERVER_LOGIN_ACK = 0x0001013F
MAGIC_CLIENT_CTRL = 0x0102013F
MAGIC_SERVER_CTRL = 0x0002013F
MAGIC_SERVER_REJECT = 0x0003013F

HEADER_FORMAT = "<IIII"
HEADER_SIZE = 16
DEFAULT_TIMEOUT_S = 30.0
DEFAULT_CHUNK_SIZE_KIB = 255


def pack_header(payload_len: int, magic: int, seq: int) -> bytes:
    """Pack 16-byte little-endian header: <I payload_len><I magic><I seq><I 0>."""
    return struct.pack(HEADER_FORMAT, payload_len, magic, seq, 0)


def unpack_header(header_bytes: bytes) -> tuple[int, int, int, int]:
    """Unpack 16-byte little-endian header into (payload_len, magic, seq, reserved)."""
    if len(header_bytes) != HEADER_SIZE:
        raise ValueError(f"Header must be {HEADER_SIZE} bytes, got {len(header_bytes)}")
    return struct.unpack(HEADER_FORMAT, header_bytes)


def build_login_payload(username: str = "bblp", access_code: str = "") -> bytes:
    """Build 16-byte login payload: 8 bytes username NUL-padded + 8 bytes access code NUL-padded."""
    u = username.encode("ascii")[:8].ljust(8, b"\x00")
    a = access_code.encode("ascii")[:8].ljust(8, b"\x00")
    return u + a


def build_setup_payload(pid: str | None = None, ver: str = "02.08.04.61") -> bytes:
    """Build setup JSON bytes for StartStreamEx (mtype 12291)."""
    client_pid = pid if pid is not None else uuid.uuid4().hex[:8]
    doc = {
        "sequence": 0,
        "mtype": 12291,
        "req": {
            "t_av": 0,
            "mtype": 12289,
            "peer_t": 3,
            "pid": client_pid,
            "ver": ver,
        },
    }
    return json.dumps(doc, separators=(",", ":")).encode("utf-8")


class BambuTunnel6000:
    """TLS client for Bambu Lab printer port 6000."""

    def __init__(
        self,
        ip: str,
        access_code: str,
        serial: str = "",
        timeout: float = DEFAULT_TIMEOUT_S,
        port: int = PORT,
    ) -> None:
        self.ip = ip
        self.access_code = access_code
        self.serial = serial
        self.timeout = timeout
        self.port = port

        self._sock: socket.socket | ssl.SSLSocket | None = None
        self._frame_seq = 0
        self._rpc_seq = 0

    @classmethod
    def from_settings(
        cls, settings: PrinterSettings, timeout: float = DEFAULT_TIMEOUT_S
    ) -> BambuTunnel6000:
        return cls(
            ip=settings.ip,
            access_code=settings.access_code,
            serial=settings.serial,
            timeout=timeout,
        )

    def _next_frame_seq(self) -> int:
        self._frame_seq += 1
        return self._frame_seq

    def _next_rpc_seq(self) -> int:
        self._rpc_seq += 1
        return self._rpc_seq

    def _sanitize_error(self, exc: Exception) -> PrinterConnectionError:
        msg = str(exc)
        if self.access_code and self.access_code in msg:
            msg = msg.replace(self.access_code, "***")
        if isinstance(exc, PrinterConnectionError):
            return PrinterConnectionError(msg)
        return PrinterConnectionError(f"Port 6000 error: {msg}")

    def _read_exact(self, n: int) -> bytes:
        if self._sock is None:
            raise PrinterConnectionError("Tunnel is not connected")
        buf = bytearray()
        while len(buf) < n:
            chunk = self._sock.recv(n - len(buf))
            if not chunk:
                raise PrinterConnectionError(
                    f"Unexpected EOF while reading from printer port {self.port} "
                    f"(got {len(buf)} of {n} bytes)"
                )
            buf.extend(chunk)
        return bytes(buf)

    def _read_frame(self) -> tuple[int, int, bytes]:
        header_bytes = self._read_exact(HEADER_SIZE)
        payload_len, magic, seq, _ = unpack_header(header_bytes)
        payload = self._read_exact(payload_len) if payload_len > 0 else b""
        if magic == MAGIC_SERVER_REJECT:
            raise PrinterConnectionError(
                f"Printer rejected request on port {self.port} (magic 0x{magic:08X})"
            )
        return magic, seq, payload

    def _send_frame(self, magic: int, payload: bytes) -> int:
        if self._sock is None:
            raise PrinterConnectionError("Tunnel is not connected")
        seq = self._next_frame_seq()
        hdr = pack_header(len(payload), magic, seq)
        self._sock.sendall(hdr + payload)
        return seq

    def connect(
        self,
        sock: socket.socket | ssl.SSLSocket | None = None,
        auto_handshake: bool = True,
    ) -> None:
        """Establish TLS connection and optionally perform login & setup."""
        try:
            if sock is not None:
                self._sock = sock
            else:
                raw_sock = socket.create_connection(
                    (self.ip, self.port), timeout=self.timeout
                )
                ctx, _ = printer_tls_context()
                server_hostname = self.serial if self.serial else self.ip
                self._sock = ctx.wrap_socket(raw_sock, server_hostname=server_hostname)

            if self.timeout is not None and hasattr(self._sock, "settimeout"):
                self._sock.settimeout(self.timeout)

            if auto_handshake:
                self.login()
                self.setup()
        except Exception as exc:
            self.close()
            if isinstance(exc, ssl.SSLCertVerificationError):
                raise PrinterConnectionError("Tunnel certificate verification failed") from None
            raise self._sanitize_error(exc) from None

    def login(self) -> None:
        """Step 1 login: send credentials and verify ack frame."""
        try:
            payload = build_login_payload("bblp", self.access_code)
            self._send_frame(MAGIC_CLIENT_LOGIN, payload)
            magic, seq, _ = self._read_frame()
            if magic != MAGIC_SERVER_LOGIN_ACK:
                raise PrinterConnectionError(
                    f"Unexpected login ack magic: 0x{magic:08X} "
                    f"(expected 0x{MAGIC_SERVER_LOGIN_ACK:08X})"
                )
        except Exception as exc:
            raise self._sanitize_error(exc) from None

    def setup(self) -> None:
        """Step 2 setup: send StartStreamEx setup JSON and verify result 0."""
        try:
            payload = build_setup_payload()
            self._send_frame(MAGIC_CLIENT_CTRL, payload)
            magic, seq, reply_payload = self._read_frame()
            if magic != MAGIC_SERVER_CTRL:
                raise PrinterConnectionError(
                    f"Unexpected setup reply magic: 0x{magic:08X} "
                    f"(expected 0x{MAGIC_SERVER_CTRL:08X})"
                )
            try:
                reply = json.loads(reply_payload.decode("utf-8"))
            except Exception as e:
                raise PrinterConnectionError(f"Malformed setup reply JSON: {e}") from None

            if not isinstance(reply, dict) or reply.get("result") != 0:
                raise PrinterConnectionError(
                    f"Setup rejected with result: {reply.get('result') if isinstance(reply, dict) else reply}"
                )
        except Exception as exc:
            raise self._sanitize_error(exc) from None

    def send_rpc(
        self,
        cmdtype: int,
        req: dict[str, Any],
        sequence: int | None = None,
        extra_binary: bytes = b"",
    ) -> int:
        """Send RPC frame with CTRL magic, returning sequence ID."""
        if sequence is None:
            sequence = self._next_rpc_seq()
        envelope = {
            "mtype": 12289,
            "cmdtype": cmdtype,
            "sequence": sequence,
            "req": req,
        }
        json_bytes = json.dumps(envelope, separators=(",", ":")).encode("utf-8")
        if extra_binary:
            payload = json_bytes + b"\n\n" + extra_binary
        else:
            payload = json_bytes
        self._send_frame(MAGIC_CLIENT_CTRL, payload)
        return sequence

    def read_rpc_reply(
        self,
        expected_cmdtype: int,
        expected_sequence: int,
    ) -> tuple[dict[str, Any], bytes]:
        """Read frames until matching (cmdtype, sequence) reply is received, draining stale ones."""
        while True:
            magic, seq, payload = self._read_frame()
            if magic != MAGIC_SERVER_CTRL:
                continue
            if b"\n\n" in payload:
                json_part, binary_part = payload.split(b"\n\n", 1)
            else:
                json_part = payload
                binary_part = b""
            try:
                data = json.loads(json_part.decode("utf-8"))
            except Exception:
                continue
            if not isinstance(data, dict):
                continue
            if (
                data.get("cmdtype") == expected_cmdtype
                and data.get("sequence") == expected_sequence
            ):
                return data, binary_part

    def rpc(
        self,
        cmdtype: int,
        req: dict[str, Any],
        extra_binary: bytes = b"",
    ) -> tuple[dict[str, Any], bytes]:
        """Send an RPC and await matching reply."""
        try:
            seq = self.send_rpc(cmdtype, req, extra_binary=extra_binary)
            return self.read_rpc_reply(cmdtype, seq)
        except Exception as exc:
            raise self._sanitize_error(exc) from None

    def media_ability(self) -> list[str]:
        """Query storage media abilities (cmdtype 7)."""
        try:
            seq = self.send_rpc(7, {"api_version": 3, "peer": "studio", "peer_t": 3})
            data, _ = self.read_rpc_reply(7, seq)
            if data.get("result") != 0:
                raise PrinterConnectionError(
                    f"media_ability failed with result: {data.get('result')}"
                )
            reply = data.get("reply", {})
            if isinstance(reply, dict):
                storages = reply.get("storage") or reply.get("upload_storage") or []
                if isinstance(storages, list):
                    return [str(s) for s in storages]
            elif isinstance(reply, list):
                return [str(s) for s in reply]
            return []
        except Exception as exc:
            raise self._sanitize_error(exc) from None

    def upload(
        self, storage: str, name: str, data_or_path: bytes | bytearray | str | Path
    ) -> None:
        """Upload file or bytes to storage using chunked pipeline on port 6000.

        Protocol:
          1. Init: cmdtype 5, total bytes. Reply result 1 (continue) or 19 (file exists -> overwrite).
          2. Chunks: send ALL chunks back-to-back WITHOUT reading socket. MD5 on last chunk only.
          3. Final reply: exactly one terminal reply with result 0 = success.
        """
        try:
            if isinstance(data_or_path, (str, Path)):
                file_path = Path(data_or_path)
                if not file_path.is_file():
                    raise FileNotFoundError(f"Local file does not exist: {file_path}")
                data = file_path.read_bytes()
            elif isinstance(data_or_path, (bytes, bytearray)):
                data = bytes(data_or_path)
            else:
                raise ValueError(
                    f"Invalid data_or_path type: {type(data_or_path).__name__}"
                )

            total_bytes = len(data)
            file_md5 = hashlib.md5(data).hexdigest().lower()

            seq = self._next_rpc_seq()

            # 1. Init
            init_req = {
                "type": "model",
                "storage": storage,
                "path": name,
                "total": total_bytes,
            }
            self.send_rpc(5, init_req, sequence=seq)
            init_reply, _ = self.read_rpc_reply(5, seq)
            res = init_reply.get("result")
            if res not in (1, 19):
                raise PrinterConnectionError(
                    f"Upload init rejected with result {res}: {init_reply}"
                )

            reply_body = init_reply.get("reply", {})
            chunk_size_kib = (
                reply_body.get("chunk_size", DEFAULT_CHUNK_SIZE_KIB)
                if isinstance(reply_body, dict)
                else DEFAULT_CHUNK_SIZE_KIB
            )
            chunk_size_bytes = int(chunk_size_kib) * 1024
            if chunk_size_bytes <= 0:
                chunk_size_bytes = DEFAULT_CHUNK_SIZE_KIB * 1024

            # 2. Chunks
            if total_bytes == 0:
                chunks = [(0, 0, b"")]
            else:
                chunks = []
                offset = 0
                frag_id = 0
                while offset < total_bytes:
                    chunk = data[offset : offset + chunk_size_bytes]
                    chunks.append((frag_id, offset, chunk))
                    offset += len(chunk)
                    frag_id += 1

            total_frags = len(chunks)
            for idx, (frag_id, off, chunk_bytes) in enumerate(chunks):
                is_last = idx == total_frags - 1
                chunk_req: dict[str, Any] = {
                    "frag_id": frag_id,
                    "offset": off,
                    "size": len(chunk_bytes),
                }
                if is_last:
                    chunk_req["file_md5"] = file_md5

                envelope = {
                    "mtype": 12289,
                    "cmdtype": 5,
                    "sequence": seq,
                    "req": chunk_req,
                }
                json_bytes = json.dumps(envelope, separators=(",", ":")).encode("utf-8")
                payload = json_bytes + b"\n\n" + chunk_bytes
                self._send_frame(MAGIC_CLIENT_CTRL, payload)

            # 3. Terminal reply
            term_reply, _ = self.read_rpc_reply(5, seq)
            term_res = term_reply.get("result")
            if term_res != 0:
                raise PrinterConnectionError(
                    f"Upload failed with terminal result {term_res}: {term_reply}"
                )
        except Exception as exc:
            raise self._sanitize_error(exc) from None

    def close(self) -> None:
        """Close underlying socket connection."""
        if self._sock is not None:
            try:
                self._sock.close()
            except Exception:
                pass
            self._sock = None

    def __enter__(self) -> BambuTunnel6000:
        return self

    def __exit__(self, exc_type: object, exc_val: object, exc_tb: object) -> None:
        self.close()


def upload_file_tunnel6000(
    settings: PrinterSettings,
    local_path: str | Path,
    remote_name: str,
    storage: str = "emmc",
    timeout: float = 60.0,
) -> None:
    """Upload a file to printer via port 6000 tunnel."""
    tunnel = BambuTunnel6000.from_settings(settings, timeout=timeout)
    with tunnel:
        tunnel.connect()
        tunnel.upload(storage, remote_name, local_path)
