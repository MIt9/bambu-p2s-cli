"""Unit tests for BambuTunnel6000 protocol and chunked upload on port 6000."""

from __future__ import annotations

import hashlib
import json
import struct
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest

from bambu_mcp.printer.client import PrinterConnectionError, PrinterSettings
from bambu_mcp.printer.tunnel6000 import (
    HEADER_SIZE,
    MAGIC_CLIENT_CTRL,
    MAGIC_CLIENT_LOGIN,
    MAGIC_SERVER_CTRL,
    MAGIC_SERVER_LOGIN_ACK,
    MAGIC_SERVER_REJECT,
    BambuTunnel6000,
    build_login_payload,
    build_setup_payload,
    pack_header,
    unpack_header,
    upload_file_tunnel6000,
)


def _make_server_frame(magic: int, seq: int, payload: bytes) -> bytes:
    hdr = pack_header(len(payload), magic, seq)
    return hdr + payload


def _make_ctrl_json_frame(seq: int, cmdtype: int, result: int, reply: dict[str, Any] | None = None) -> bytes:
    doc: dict[str, Any] = {
        "mtype": 12289,
        "cmdtype": cmdtype,
        "sequence": seq,
        "result": result,
    }
    if reply is not None:
        doc["reply"] = reply
    payload = json.dumps(doc).encode("utf-8")
    return _make_server_frame(MAGIC_SERVER_CTRL, seq, payload)


class FakeSocket:
    """Mock socket that verifies pipeline behavior and returns staged responses."""

    def __init__(self, incoming_data: bytes = b"") -> None:
        self.in_buf = bytearray(incoming_data)
        self.out_buf = bytearray()
        self.sent_frames: list[tuple[int, int, int, bytes]] = []  # (len, magic, seq, payload)
        self.allow_recv_during_chunks = True
        self.chunk_transmission_active = False

    def stage_bytes(self, data: bytes) -> None:
        self.in_buf.extend(data)

    def recv(self, n: int) -> bytes:
        if self.chunk_transmission_active and not self.allow_recv_during_chunks:
            raise AssertionError("CRITICAL VIOLATION: Socket read/poll attempted during chunk transmission!")
        if not self.in_buf:
            return b""
        chunk = bytes(self.in_buf[:n])
        del self.in_buf[:n]
        return chunk

    def sendall(self, data: bytes) -> None:
        self.out_buf.extend(data)
        # Parse frames from sent data
        while len(data) >= HEADER_SIZE:
            payload_len, magic, seq, _ = unpack_header(data[:HEADER_SIZE])
            frame_len = HEADER_SIZE + payload_len
            if len(data) < frame_len:
                break
            payload = data[HEADER_SIZE:frame_len]
            self.sent_frames.append((payload_len, magic, seq, payload))

            # Detect chunk frame transmission
            if magic == MAGIC_CLIENT_CTRL and b"\n\n" in payload:
                json_part = payload.split(b"\n\n", 1)[0]
                try:
                    envelope = json.loads(json_part.decode("utf-8"))
                    req = envelope.get("req", {})
                    if envelope.get("cmdtype") == 5 and "frag_id" in req:
                        if "file_md5" in req:
                            # Last chunk sent, chunk transmission over
                            self.chunk_transmission_active = False
                        else:
                            # First or intermediate chunk sent, chunk transmission active
                            self.chunk_transmission_active = True
                except Exception:
                    pass

            data = data[frame_len:]

    def settimeout(self, timeout: float) -> None:
        pass

    def close(self) -> None:
        pass


def test_frame_header_pack_unpack():
    hdr = pack_header(100, MAGIC_CLIENT_CTRL, 42)
    assert len(hdr) == 16
    payload_len, magic, seq, res = unpack_header(hdr)
    assert payload_len == 100
    assert magic == MAGIC_CLIENT_CTRL
    assert seq == 42
    assert res == 0

    with pytest.raises(ValueError, match="Header must be 16 bytes"):
        unpack_header(b"short")


def test_login_payload_bytes_exact():
    # Exactly 16 bytes: 8 bytes username NUL-padded + 8 bytes access code NUL-padded
    payload = build_login_payload(username="bblp", access_code="12345678")
    assert len(payload) == 16
    assert payload == b"bblp\x00\x00\x00\x0012345678"

    payload_short = build_login_payload(username="bblp", access_code="abc")
    assert len(payload_short) == 16
    assert payload_short == b"bblp\x00\x00\x00\x00abc\x00\x00\x00\x00\x00"


def test_setup_json_exact():
    payload = build_setup_payload(pid="testpid", ver="02.08.04.61")
    doc = json.loads(payload.decode("utf-8"))
    assert doc == {
        "sequence": 0,
        "mtype": 12291,
        "req": {
            "t_av": 0,
            "mtype": 12289,
            "peer_t": 3,
            "pid": "testpid",
            "ver": "02.08.04.61",
        },
    }


def test_login_and_setup_handshake():
    fake_sock = FakeSocket()
    # Stage login ACK (4 zero bytes payload)
    fake_sock.stage_bytes(_make_server_frame(MAGIC_SERVER_LOGIN_ACK, 1, b"\x00\x00\x00\x00"))
    # Stage setup ACK
    setup_ack = json.dumps({"mtype": 12291, "sequence": 0, "result": 0, "reply": {}}).encode("utf-8")
    fake_sock.stage_bytes(_make_server_frame(MAGIC_SERVER_CTRL, 2, setup_ack))

    tunnel = BambuTunnel6000(ip="127.0.0.1", access_code="SuperSecretCode", serial="TEST123")
    tunnel.connect(sock=fake_sock, auto_handshake=True)

    assert len(fake_sock.sent_frames) == 2
    # Frame 1: Login
    len1, magic1, seq1, payload1 = fake_sock.sent_frames[0]
    assert magic1 == MAGIC_CLIENT_LOGIN
    assert payload1 == b"bblp\x00\x00\x00\x00SuperSec"  # Truncated to 8 chars

    # Frame 2: Setup
    len2, magic2, seq2, payload2 = fake_sock.sent_frames[1]
    assert magic2 == MAGIC_CLIENT_CTRL
    setup_doc = json.loads(payload2.decode("utf-8"))
    assert setup_doc["mtype"] == 12291
    assert setup_doc["req"]["ver"] == "02.08.04.61"


def test_rejection_magic_raises_error():
    fake_sock = FakeSocket()
    # Stage rejection frame
    fake_sock.stage_bytes(_make_server_frame(MAGIC_SERVER_REJECT, 1, b"\xff\xff\xff\xff\x00\x00\x00\x00"))

    tunnel = BambuTunnel6000(ip="127.0.0.1", access_code="SECRET_CODE")
    with pytest.raises(PrinterConnectionError, match="Printer rejected request"):
        tunnel.connect(sock=fake_sock, auto_handshake=True)


def test_access_code_never_in_error_text():
    secret = "TopSecretCode99"
    fake_sock = FakeSocket()
    # Simulate an error that might contain the secret
    fake_sock.recv = MagicMock(side_effect=RuntimeError(f"Connection failed for password {secret}"))

    tunnel = BambuTunnel6000(ip="127.0.0.1", access_code=secret)
    with pytest.raises(PrinterConnectionError) as exc_info:
        tunnel.connect(sock=fake_sock, auto_handshake=False)
        tunnel.login()

    err_str = str(exc_info.value)
    assert secret not in err_str
    assert "***" in err_str


@pytest.mark.parametrize("init_result", [1, 19])
def test_upload_success_both_result_1_and_19(init_result: int):
    """Test chunked upload where init returns 1 (new file) or 19 (overwrite). Both must proceed."""
    fake_sock = FakeSocket()
    fake_sock.allow_recv_during_chunks = False  # Enforce NO reads between chunks

    # Create test data > 255 KiB to ensure multiple chunks (e.g. 300 KiB)
    chunk_kib = 255
    chunk_bytes = chunk_kib * 1024  # 261120 bytes
    total_data = b"X" * (chunk_bytes + 5000)
    expected_md5 = hashlib.md5(total_data).hexdigest().lower()

    # Stage:
    # 1. Login ACK
    fake_sock.stage_bytes(_make_server_frame(MAGIC_SERVER_LOGIN_ACK, 1, b"\x00\x00\x00\x00"))
    # 2. Setup ACK
    setup_ack = json.dumps({"mtype": 12291, "sequence": 0, "result": 0}).encode("utf-8")
    fake_sock.stage_bytes(_make_server_frame(MAGIC_SERVER_CTRL, 2, setup_ack))
    # 3. Upload init reply with result 1 or 19, chunk_size 255
    fake_sock.stage_bytes(_make_ctrl_json_frame(1, cmdtype=5, result=init_result, reply={"chunk_size": chunk_kib, "offset": 0}))
    # 4. Terminal reply (result 0)
    fake_sock.stage_bytes(_make_ctrl_json_frame(1, cmdtype=5, result=0))

    tunnel = BambuTunnel6000(ip="127.0.0.1", access_code="testcode")
    tunnel.connect(sock=fake_sock, auto_handshake=True)

    # Perform upload
    tunnel.upload(storage="emmc", name="model.gcode.3mf", data_or_path=total_data)

    # Inspect sent frames
    # Frames: [0]=login, [1]=setup, [2]=init, [3]=chunk0, [4]=chunk1
    upload_frames = fake_sock.sent_frames[2:]
    assert len(upload_frames) == 3

    # Check init frame
    init_frame = upload_frames[0]
    assert init_frame[1] == MAGIC_CLIENT_CTRL
    init_doc = json.loads(init_frame[3].decode("utf-8"))
    assert init_doc["cmdtype"] == 5
    assert init_doc["req"]["storage"] == "emmc"
    assert init_doc["req"]["path"] == "model.gcode.3mf"
    assert init_doc["req"]["total"] == len(total_data)

    # Check chunk 0
    chunk0_frame = upload_frames[1]
    assert b"\n\n" in chunk0_frame[3]
    c0_json, c0_bytes = chunk0_frame[3].split(b"\n\n", 1)
    c0_doc = json.loads(c0_json.decode("utf-8"))
    assert c0_doc["req"]["frag_id"] == 0
    assert c0_doc["req"]["offset"] == 0
    assert c0_doc["req"]["size"] == chunk_bytes
    assert len(c0_bytes) == chunk_bytes
    assert "file_md5" not in c0_doc["req"]  # Only on last chunk!

    # Check chunk 1 (last chunk)
    chunk1_frame = upload_frames[2]
    c1_json, c1_bytes = chunk1_frame[3].split(b"\n\n", 1)
    c1_doc = json.loads(c1_json.decode("utf-8"))
    assert c1_doc["req"]["frag_id"] == 1
    assert c1_doc["req"]["offset"] == chunk_bytes
    assert c1_doc["req"]["size"] == 5000
    assert len(c1_bytes) == 5000
    assert c1_doc["req"]["file_md5"] == expected_md5


def test_upload_asserts_no_reads_between_chunks():
    """Verify that if something attempts to recv between chunks, an error is detected."""
    fake_sock = FakeSocket()
    fake_sock.allow_recv_during_chunks = False

    chunk_bytes = 255 * 1024
    total_data = b"A" * (chunk_bytes * 2)

    fake_sock.stage_bytes(_make_server_frame(MAGIC_SERVER_LOGIN_ACK, 1, b""))
    setup_ack = json.dumps({"mtype": 12291, "sequence": 0, "result": 0}).encode("utf-8")
    fake_sock.stage_bytes(_make_server_frame(MAGIC_SERVER_CTRL, 2, setup_ack))
    fake_sock.stage_bytes(_make_ctrl_json_frame(1, cmdtype=5, result=1, reply={"chunk_size": 255}))
    fake_sock.stage_bytes(_make_ctrl_json_frame(1, cmdtype=5, result=0))

    tunnel = BambuTunnel6000(ip="127.0.0.1", access_code="testcode")
    tunnel.connect(sock=fake_sock, auto_handshake=True)

    # During normal upload, this succeeds because NO recv is called between chunks!
    tunnel.upload(storage="emmc", name="test.gcode.3mf", data_or_path=total_data)


def test_upload_terminal_reply_non_zero_raises_error():
    fake_sock = FakeSocket()
    fake_sock.stage_bytes(_make_server_frame(MAGIC_SERVER_LOGIN_ACK, 1, b""))
    setup_ack = json.dumps({"mtype": 12291, "sequence": 0, "result": 0}).encode("utf-8")
    fake_sock.stage_bytes(_make_server_frame(MAGIC_SERVER_CTRL, 2, setup_ack))
    fake_sock.stage_bytes(_make_ctrl_json_frame(1, cmdtype=5, result=1, reply={"chunk_size": 255}))
    # Terminal reply with error code -9203
    fake_sock.stage_bytes(_make_ctrl_json_frame(1, cmdtype=5, result=-9203))

    tunnel = BambuTunnel6000(ip="127.0.0.1", access_code="testcode")
    tunnel.connect(sock=fake_sock, auto_handshake=True)

    with pytest.raises(PrinterConnectionError, match="Upload failed with terminal result -9203"):
        tunnel.upload(storage="emmc", name="test.gcode.3mf", data_or_path=b"small data")


def test_media_ability():
    fake_sock = FakeSocket()
    fake_sock.stage_bytes(_make_server_frame(MAGIC_SERVER_LOGIN_ACK, 1, b""))
    setup_ack = json.dumps({"mtype": 12291, "sequence": 0, "result": 0}).encode("utf-8")
    fake_sock.stage_bytes(_make_server_frame(MAGIC_SERVER_CTRL, 2, setup_ack))
    # Media ability reply
    fake_sock.stage_bytes(
        _make_ctrl_json_frame(
            1,
            cmdtype=7,
            result=0,
            reply={"storage": ["emmc", "udisk"], "api_version": 3},
        )
    )

    tunnel = BambuTunnel6000(ip="127.0.0.1", access_code="testcode")
    tunnel.connect(sock=fake_sock, auto_handshake=True)

    storages = tunnel.media_ability()
    assert storages == ["emmc", "udisk"]
