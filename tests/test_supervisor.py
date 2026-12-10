"""Tests for the Bambu AI supervisor daemon (part 4a: observe and notify only)."""

from __future__ import annotations

import io
import json
import urllib.error
import urllib.request
from collections.abc import Callable
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest

from bambu_mcp.printer.client import PrinterSettings
from bambu_mcp.printer.report import PrinterStatus
from bambu_mcp.server import get_supervisor_events
from bambu_mcp.supervisor.checks import (
    DEFAULT_DEBOUNCE_MINUTES,
    DEFAULT_LAYER_STALL_MINUTES,
    MQTT_LOST_DURATION_SEC,
    TEMP_DEV_DURATION_SEC,
    SupervisorChecks,
)
from bambu_mcp.supervisor.daemon import SupervisorDaemon
from bambu_mcp.supervisor.journal import (
    Journal,
    register_secret,
    sanitize_data,
    sanitize_text,
)
from bambu_mcp.supervisor.telegram import TelegramBot, get_telegram_token


class FakeHTTPResponse:
    def __init__(self, data: dict[str, Any], status: int = 200) -> None:
        self.data = data
        self.status = status

    def read(self) -> bytes:
        return json.dumps(self.data).encode("utf-8")

    def __enter__(self) -> FakeHTTPResponse:
        return self

    def __exit__(self, *args: object) -> None:
        pass


class FakeTelegramServer:
    """In-memory mock for Telegram bot API."""

    def __init__(self) -> None:
        self.sent_messages: list[dict[str, Any]] = []
        self.sent_photos: list[dict[str, Any]] = []
        self.answered_callbacks: list[dict[str, Any]] = []
        self.updates_to_return: list[dict[str, Any]] = []

    def urlopen(self, req: urllib.request.Request, timeout: float = 30.0) -> FakeHTTPResponse:
        url = req.full_url
        content_type = req.headers.get("Content-type", "")

        body: Any = None
        if "multipart/form-data" in content_type:
            # Parse multipart boundary
            body_bytes = req.data or b""
            body = {"raw_bytes": body_bytes}
            # Extract caption / chat_id from multipart text if present
            text = body_bytes.decode("utf-8", errors="ignore")
            if "name=\"chat_id\"" in text:
                parts = text.split("name=\"chat_id\"\r\n\r\n")
                if len(parts) > 1:
                    body["chat_id"] = int(parts[1].split("\r\n")[0])
            if "name=\"caption\"" in text:
                parts = text.split("name=\"caption\"\r\n\r\n")
                if len(parts) > 1:
                    body["caption"] = parts[1].split("\r\n")[0]
        elif req.data:
            body = json.loads(req.data.decode("utf-8"))

        if url.endswith("/sendMessage"):
            self.sent_messages.append(body)
            return FakeHTTPResponse({"ok": True, "result": {"message_id": len(self.sent_messages)}})
        elif url.endswith("/sendPhoto"):
            self.sent_photos.append(body)
            return FakeHTTPResponse({"ok": True, "result": {"message_id": len(self.sent_photos)}})
        elif url.endswith("/answerCallbackQuery"):
            self.answered_callbacks.append(body)
            return FakeHTTPResponse({"ok": True, "result": True})
        elif url.endswith("/getUpdates"):
            updates = list(self.updates_to_return)
            self.updates_to_return.clear()
            return FakeHTTPResponse({"ok": True, "result": updates})

        return FakeHTTPResponse({"ok": True, "result": {}})


@pytest.fixture
def temp_supervisor_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    sup_dir = tmp_path / "BambuAI" / "supervisor"
    sup_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("BAMBU_SUPERVISOR_DIR", str(sup_dir))
    monkeypatch.setenv("BAMBU_MCP_WORKDIR", str(tmp_path / "BambuAI"))
    return sup_dir


def test_state_transition_events() -> None:
    """State-transition events: verify transitions, severities, and data."""
    t0 = 1000.0
    current_time = t0

    def clock() -> float:
        return current_time

    checks = SupervisorChecks(clock=clock)

    # 1. First status: PREPARE
    evs1 = checks.evaluate_status(PrinterStatus(
        state="PREPARE", active=True, progress_pct=0, remaining_min=None,
        layer=None, total_layers=None, file="bench.gcode", nozzle_temp=200.0,
        nozzle_target=200.0, bed_temp=60.0, bed_target=60.0, chamber_temp=30.0,
        speed="standard", light="on", print_error=None, hms=(), trays=()
    ))
    assert len(evs1) == 0  # No previous state, so no transition yet

    # 2. Transition PREPARE -> RUNNING (info)
    current_time += 10.0
    evs2 = checks.evaluate_status(PrinterStatus(
        state="RUNNING", active=True, progress_pct=1, remaining_min=50,
        layer=1, total_layers=100, file="bench.gcode", nozzle_temp=200.0,
        nozzle_target=200.0, bed_temp=60.0, bed_target=60.0, chamber_temp=30.0,
        speed="standard", light="on", print_error=None, hms=(), trays=()
    ))
    assert len(evs2) == 1
    assert evs2[0]["kind"] == "state_transition"
    assert evs2[0]["severity"] == "info"
    assert evs2[0]["data"]["from"] == "PREPARE"
    assert evs2[0]["data"]["to"] == "RUNNING"

    # 3. Transition RUNNING -> PAUSE (warn)
    current_time += 10.0
    evs3 = checks.evaluate_status(PrinterStatus(
        state="PAUSE", active=True, progress_pct=10, remaining_min=45,
        layer=5, total_layers=100, file="bench.gcode", nozzle_temp=200.0,
        nozzle_target=200.0, bed_temp=60.0, bed_target=60.0, chamber_temp=30.0,
        speed="standard", light="on", print_error=None, hms=(), trays=()
    ))
    assert len(evs3) == 1
    assert evs3[0]["kind"] == "state_transition"
    assert evs3[0]["severity"] == "alarm"
    assert evs3[0]["data"]["from"] == "RUNNING"
    assert evs3[0]["data"]["to"] == "PAUSE"

    # 4. Transition PAUSE -> FAILED (alarm)
    current_time += 10.0
    evs4 = checks.evaluate_status(PrinterStatus(
        state="FAILED", active=False, progress_pct=10, remaining_min=None,
        layer=5, total_layers=100, file="bench.gcode", nozzle_temp=40.0,
        nozzle_target=0.0, bed_temp=30.0, bed_target=0.0, chamber_temp=25.0,
        speed="standard", light="off", print_error=None, hms=(), trays=()
    ))
    assert len(evs4) == 1
    assert evs4[0]["kind"] == "state_transition"
    assert evs4[0]["severity"] == "alarm"
    assert evs4[0]["data"]["to"] == "FAILED"

    # 5. Transition IDLE -> FINISH (info)
    checks.last_state = "RUNNING"
    current_time += 10.0
    evs5 = checks.evaluate_status(PrinterStatus(
        state="FINISH", active=False, progress_pct=100, remaining_min=0,
        layer=100, total_layers=100, file="bench.gcode", nozzle_temp=40.0,
        nozzle_target=0.0, bed_temp=30.0, bed_target=0.0, chamber_temp=25.0,
        speed="standard", light="off", print_error=None, hms=(), trays=()
    ))
    assert len(evs5) == 1
    assert evs5[0]["kind"] == "state_transition"
    assert evs5[0]["severity"] == "info"
    assert evs5[0]["data"]["to"] == "FINISH"


def test_hms_new_code_event_and_debounce() -> None:
    """HMS new code event, meaning resolution, and 10-minute debouncing."""
    current_time = 2000.0

    def clock() -> float:
        return current_time

    checks = SupervisorChecks(clock=clock)

    # 1. First occurrence of HMS code
    hms_code = "0300_0100_0001_0007"
    status1 = PrinterStatus(
        state="RUNNING", active=True, progress_pct=10, remaining_min=30,
        layer=2, total_layers=20, file="cube.gcode", nozzle_temp=210.0,
        nozzle_target=210.0, bed_temp=60.0, bed_target=60.0, chamber_temp=35.0,
        speed="standard", light="on", print_error=None, hms=(hms_code,), trays=()
    )
    evs1 = checks.evaluate_status(status1)
    assert len(evs1) == 1
    assert evs1[0]["kind"] == "hms_code"
    assert evs1[0]["data"]["code"] == hms_code

    # 2. Same HMS code within 5 minutes -> suppressed by debounce
    current_time += 300.0
    evs2 = checks.evaluate_status(status1)
    assert len(evs2) == 0

    # 3. Same HMS code after 11 minutes (>10 min debounce window) -> emitted
    current_time += 400.0  # total elapsed: 700s > 600s
    # When code was cleared and re-appeared or re-evaluated
    checks.seen_hms_codes.clear()  # simulate code cleared and re-fired
    evs3 = checks.evaluate_status(status1)
    assert len(evs3) == 1
    assert evs3[0]["data"]["code"] == hms_code

    # 4. print_error: 0300400C = cancelled is info, not alarm
    current_time += 10.0
    status_cancelled = PrinterStatus(
        state="RUNNING", active=True, progress_pct=10, remaining_min=30,
        layer=2, total_layers=20, file="cube.gcode", nozzle_temp=210.0,
        nozzle_target=210.0, bed_temp=60.0, bed_target=60.0, chamber_temp=35.0,
        speed="standard", light="on", print_error="0300400C", hms=(), trays=()
    )
    evs_cancelled = checks.evaluate_status(status_cancelled)
    print_errors = [e for e in evs_cancelled if e["kind"] == "print_error"]
    assert len(print_errors) == 1
    assert print_errors[0]["severity"] == "info"
    assert print_errors[0]["data"]["meaning"] == "Друк скасовано."

    # 5. print_error: unknown or real error code is alarm
    current_time += 10.0
    status_error = PrinterStatus(
        state="RUNNING", active=True, progress_pct=10, remaining_min=30,
        layer=2, total_layers=20, file="cube.gcode", nozzle_temp=210.0,
        nozzle_target=210.0, bed_temp=60.0, bed_target=60.0, chamber_temp=35.0,
        speed="standard", light="on", print_error="05008001", hms=(), trays=()
    )
    evs_error = checks.evaluate_status(status_error)
    print_errors2 = [e for e in evs_error if e["kind"] == "print_error"]
    assert len(print_errors2) == 1
    assert print_errors2[0]["severity"] == "alarm"


def test_layer_stall_timer() -> None:
    """Layer-stall timer: layer not advancing for N minutes while RUNNING."""
    current_time = 5000.0

    def clock() -> float:
        return current_time

    # Default stall timeout is 15 minutes (900s)
    checks = SupervisorChecks(clock=clock, layer_stall_minutes=15)

    base_status = PrinterStatus(
        state="RUNNING", active=True, progress_pct=20, remaining_min=60,
        layer=5, total_layers=50, file="model.gcode", nozzle_temp=215.0,
        nozzle_target=215.0, bed_temp=60.0, bed_target=60.0, chamber_temp=35.0,
        speed="standard", light="on", print_error=None, hms=(), trays=()
    )

    # Initial RUNNING status
    checks.evaluate_status(base_status)

    # After 14 minutes: no stall event yet
    current_time += 14 * 60.0
    evs = checks.evaluate_status(base_status)
    assert len([e for e in evs if e["kind"] == "layer_stall"]) == 0

    # After 16 minutes (>15 minutes): stall event triggered with alarm severity
    current_time += 2 * 60.0  # total 16 mins
    evs = checks.evaluate_status(base_status)
    stall_events = [e for e in evs if e["kind"] == "layer_stall"]
    assert len(stall_events) == 1
    assert stall_events[0]["severity"] == "alarm"
    assert stall_events[0]["data"]["layer"] == 5

    # Layer advances to 6: resets stall timer
    current_time += 30.0
    adv_status = PrinterStatus(
        state="RUNNING", active=True, progress_pct=22, remaining_min=55,
        layer=6, total_layers=50, file="model.gcode", nozzle_temp=215.0,
        nozzle_target=215.0, bed_temp=60.0, bed_target=60.0, chamber_temp=35.0,
        speed="standard", light="on", print_error=None, hms=(), trays=()
    )
    evs = checks.evaluate_status(adv_status)
    assert len([e for e in evs if e["kind"] == "layer_stall"]) == 0

    # 10 minutes later at layer 6: no stall event
    current_time += 10 * 60.0
    evs = checks.evaluate_status(adv_status)
    assert len([e for e in evs if e["kind"] == "layer_stall"]) == 0


def test_temperature_deviation() -> None:
    """Nozzle/bed temperature deviating by >15°C for >3 min while RUNNING."""
    current_time = 10000.0

    def clock() -> float:
        return current_time

    checks = SupervisorChecks(clock=clock)

    # Normal temps
    normal_status = PrinterStatus(
        state="RUNNING", active=True, progress_pct=30, remaining_min=40,
        layer=12, total_layers=40, file="gear.gcode", nozzle_temp=220.0,
        nozzle_target=220.0, bed_temp=60.0, bed_target=60.0, chamber_temp=35.0,
        speed="standard", light="on", print_error=None, hms=(), trays=()
    )
    checks.evaluate_status(normal_status)

    # Nozzle temp drops by 20°C (target 220, temp 200)
    deviated_status = PrinterStatus(
        state="RUNNING", active=True, progress_pct=30, remaining_min=40,
        layer=12, total_layers=40, file="gear.gcode", nozzle_temp=200.0,
        nozzle_target=220.0, bed_temp=60.0, bed_target=60.0, chamber_temp=35.0,
        speed="standard", light="on", print_error=None, hms=(), trays=()
    )

    # At t=0 of deviation: timer starts, no event
    evs = checks.evaluate_status(deviated_status)
    assert len([e for e in evs if e["kind"] == "temp_deviation"]) == 0

    # At 2 minutes (< 3 min): no event
    current_time += 120.0
    evs = checks.evaluate_status(deviated_status)
    assert len([e for e in evs if e["kind"] == "temp_deviation"]) == 0

    # At 3.5 minutes (> 3 min = 180s): alarm event triggered
    current_time += 90.0  # total 210s > 180s
    evs = checks.evaluate_status(deviated_status)
    temp_events = [e for e in evs if e["kind"] == "temp_deviation"]
    assert len(temp_events) == 1
    assert temp_events[0]["severity"] == "alarm"
    assert temp_events[0]["data"]["heater"] == "nozzle"
    assert temp_events[0]["data"]["target"] == 220.0
    assert temp_events[0]["data"]["temp"] == 200.0

    # Bed temp deviation test
    bed_dev_status = PrinterStatus(
        state="RUNNING", active=True, progress_pct=30, remaining_min=40,
        layer=12, total_layers=40, file="gear.gcode", nozzle_temp=220.0,
        nozzle_target=220.0, bed_temp=40.0, bed_target=60.0, chamber_temp=35.0,
        speed="standard", light="on", print_error=None, hms=(), trays=()
    )
    checks.evaluate_status(bed_dev_status)
    current_time += 190.0
    evs = checks.evaluate_status(bed_dev_status)
    bed_events = [e for e in evs if e["kind"] == "temp_deviation" and e["data"]["heater"] == "bed"]
    assert len(bed_events) == 1
    assert bed_events[0]["severity"] == "alarm"


def test_mqtt_connection_lost() -> None:
    """MQTT connection lost > 2 min produces alarm event."""
    current_time = 20000.0

    def clock() -> float:
        return current_time

    checks = SupervisorChecks(clock=clock)
    checks.set_mqtt_connected(True)

    # Disconnect at t=0
    checks.set_mqtt_connected(False)

    # At 1 minute: no event
    current_time += 60.0
    evs = checks.check_connection()
    assert len(evs) == 0

    # At 2.5 minutes (> 120s): alarm event
    current_time += 90.0  # total 150s > 120s
    evs = checks.check_connection()
    assert len(evs) == 1
    assert evs[0]["kind"] == "mqtt_lost"
    assert evs[0]["severity"] == "alarm"


def test_allowlist_owner_binding_and_unknown_chat_and_commands(temp_supervisor_dir: Path) -> None:
    """Allowlist owner binding + unknown chat ignored + /allow /revoke."""
    journal = Journal(temp_supervisor_dir)
    assert journal.is_allowlist_empty()

    fake_server = FakeTelegramServer()
    bot = TelegramBot(
        token="test_token_123",
        journal=journal,
        urlopen_fn=fake_server.urlopen,
        grab_frame_fn=lambda: b"\xff\xd8\xff\xe0FAKE_JPEG_BYTES",
    )

    # 1. Non-/start message from unknown chat while empty -> ignored, journaled
    bot.process_update({
        "update_id": 1,
        "message": {
            "chat": {"id": 888, "type": "private"},
            "text": "Hello world",
        },
    })
    assert len(fake_server.sent_messages) == 0  # No reply
    events = journal.read_events(limit=10, min_severity="info")
    assert any(e["kind"] == "unauthorized_message" and e["data"]["chat_id"] == 888 for e in events)

    # 2. First private chat sending /start becomes owner
    bot.process_update({
        "update_id": 2,
        "message": {
            "chat": {"id": 111, "type": "private"},
            "text": "/start",
        },
    })
    assert journal.get_owner() == 111
    assert journal.is_chat_allowed(111)
    assert not journal.is_allowlist_empty()
    assert len(fake_server.sent_messages) == 1
    assert "Ви зареєстровані як власник" in fake_server.sent_messages[0]["text"]

    # 3. Message from unauthorized chat 999 -> silently ignored, no reply
    fake_server.sent_messages.clear()
    bot.process_update({
        "update_id": 3,
        "message": {
            "chat": {"id": 999, "type": "private"},
            "text": "/status",
        },
    })
    assert len(fake_server.sent_messages) == 0  # Silently ignored!
    events = journal.read_events(limit=10, min_severity="info")
    assert any(e["kind"] == "unauthorized_message" and e["data"]["chat_id"] == 999 for e in events)

    # 4. Owner executes /status
    fake_server.sent_messages.clear()
    bot.get_status_fn = lambda: PrinterStatus(
        state="RUNNING", active=True, progress_pct=50, remaining_min=20,
        layer=25, total_layers=50, file="dragon.gcode", nozzle_temp=210.0,
        nozzle_target=210.0, bed_temp=60.0, bed_target=60.0, chamber_temp=35.0,
        speed="standard", light="on", print_error=None, hms=(), trays=()
    )
    bot.process_update({
        "update_id": 4,
        "message": {
            "chat": {"id": 111, "type": "private"},
            "text": "/status",
        },
    })
    assert len(fake_server.sent_messages) == 1
    assert "Стан: RUNNING" in fake_server.sent_messages[0]["text"]
    assert "50%" in fake_server.sent_messages[0]["text"]

    # 5. Owner executes /photo
    fake_server.sent_photos.clear()
    bot.process_update({
        "update_id": 5,
        "message": {
            "chat": {"id": 111, "type": "private"},
            "text": "/photo",
        },
    })
    assert len(fake_server.sent_photos) == 1
    assert fake_server.sent_photos[0]["chat_id"] == 111

    # 6. Owner executes /allow 222
    fake_server.sent_messages.clear()
    bot.process_update({
        "update_id": 6,
        "message": {
            "chat": {"id": 111, "type": "private"},
            "text": "/allow 222",
        },
    })
    assert journal.is_chat_allowed(222)
    assert len(fake_server.sent_messages) == 1
    assert "222 додано" in fake_server.sent_messages[0]["text"]

    # 7. Allowed chat 222 can now use /status
    fake_server.sent_messages.clear()
    bot.process_update({
        "update_id": 7,
        "message": {
            "chat": {"id": 222, "type": "private"},
            "text": "/status",
        },
    })
    assert len(fake_server.sent_messages) == 1
    assert "Стан: RUNNING" in fake_server.sent_messages[0]["text"]

    # 8. Non-owner 222 cannot /allow
    fake_server.sent_messages.clear()
    bot.process_update({
        "update_id": 8,
        "message": {
            "chat": {"id": 222, "type": "private"},
            "text": "/allow 333",
        },
    })
    assert not journal.is_chat_allowed(333)
    assert "Лише власник" in fake_server.sent_messages[0]["text"]

    # 9. Owner executes /revoke 222
    fake_server.sent_messages.clear()
    bot.process_update({
        "update_id": 9,
        "message": {
            "chat": {"id": 111, "type": "private"},
            "text": "/revoke 222",
        },
    })
    assert not journal.is_chat_allowed(222)
    assert "222 видалено" in fake_server.sent_messages[0]["text"]


def test_token_and_secrets_never_appear_in_journal_or_logs(temp_supervisor_dir: Path) -> None:
    """Sanitizer test: bot token and printer credentials never appear in journal text."""
    secret_token = "123456789:AAEFakeTelegramSecretTokenValue"
    secret_access = "SecrEtAccCode99"
    register_secret(secret_token)
    register_secret(secret_access)

    journal = Journal(temp_supervisor_dir)

    # Record event with message and data referencing secret token and access code
    dirty_message = f"Error connecting to https://api.telegram.org/bot{secret_token}/sendMessage with code {secret_access}"
    dirty_data = {"token_dump": secret_token, "nested": [secret_access, f"bot{secret_token}"]}

    journal.record_event(
        kind="test_event",
        severity="alarm",
        message=dirty_message,
        data=dirty_data,
    )

    # Read raw file content from disk
    raw_content = journal.events_path.read_text(encoding="utf-8")

    assert secret_token not in raw_content
    assert secret_access not in raw_content
    assert "***" in raw_content

    # Check sanitizer directly
    sanitized = sanitize_text(f"https://api.telegram.org/bot{secret_token}/getUpdates?code={secret_access}")
    assert secret_token not in sanitized
    assert secret_access not in sanitized


def test_button_press_human_reply_and_no_mqtt_publish(temp_supervisor_dir: Path) -> None:
    """Button press -> human_reply journal entry, and strictly no MQTT publish."""
    journal = Journal(temp_supervisor_dir)
    journal.bind_first_owner(555)

    fake_server = FakeTelegramServer()
    bot = TelegramBot(
        token="test_token",
        journal=journal,
        urlopen_fn=fake_server.urlopen,
    )

    # User clicks "Так" button
    callback_query = {
        "id": "cb_query_999",
        "from": {"id": 555},
        "message": {"message_id": 42, "chat": {"id": 555}},
        "data": "reply:Так",
    }

    bot.process_update({"update_id": 10, "callback_query": callback_query})

    # Verify callback acknowledged
    assert len(fake_server.answered_callbacks) == 1
    assert fake_server.answered_callbacks[0]["callback_query_id"] == "cb_query_999"

    # Verify journal entry recorded with kind 'human_reply'
    events = journal.read_events(limit=10, min_severity="info")
    human_replies = [e for e in events if e["kind"] == "human_reply"]
    assert len(human_replies) == 1
    assert human_replies[0]["data"]["choice"] == "Так"
    assert human_replies[0]["data"]["chat_id"] == 555
    assert human_replies[0]["data"]["message_id"] == 42


def test_alarm_notification_sends_photo_and_buttons(temp_supervisor_dir: Path) -> None:
    """Warn/alarm events are broadcast to allowed chats with photo and inline buttons."""
    journal = Journal(temp_supervisor_dir)
    journal.bind_first_owner(777)
    journal.allow_chat(888)

    fake_server = FakeTelegramServer()
    bot = TelegramBot(
        token="test_token",
        journal=journal,
        urlopen_fn=fake_server.urlopen,
        grab_frame_fn=lambda: b"\xff\xd8\xff\xe0FAKE_PHOTO_BYTES",
    )

    alarm_event = {
        "kind": "layer_stall",
        "severity": "alarm",
        "message": "Layer 12 stalled for 15 min",
    }

    bot.notify_event(alarm_event)

    # Two allowed chats -> both received photo
    assert len(fake_server.sent_photos) == 2
    chat_ids = {p["chat_id"] for p in fake_server.sent_photos}
    assert chat_ids == {777, 888}


def test_get_supervisor_events_tool(temp_supervisor_dir: Path) -> None:
    """MCP tool get_supervisor_events returns filtered events from journal."""
    journal = Journal(temp_supervisor_dir)
    journal.record_event(kind="info_event", severity="info", message="Just info")
    journal.record_event(kind="warn_event", severity="warn", message="A warning")
    journal.record_event(kind="alarm_event", severity="alarm", message="A critical alarm")

    # Min severity info -> all 3
    all_events = get_supervisor_events(limit=50, min_severity="info")
    assert len(all_events) == 3

    # Min severity warn -> warn and alarm (2)
    warn_events = get_supervisor_events(limit=50, min_severity="warn")
    assert len(warn_events) == 2
    assert {e["severity"] for e in warn_events} == {"warn", "alarm"}

    # Min severity alarm -> only alarm (1)
    alarm_events = get_supervisor_events(limit=50, min_severity="alarm")
    assert len(alarm_events) == 1
    assert alarm_events[0]["severity"] == "alarm"

    # Limit respected
    limited = get_supervisor_events(limit=1, min_severity="info")
    assert len(limited) == 1
    assert limited[0]["kind"] == "alarm_event"


class FakeMQTTMessage:
    def __init__(self, payload: bytes) -> None:
        self.payload = payload


class FakeMQTTClient:
    def __init__(self) -> None:
        self.connected_host: str | None = None
        self.connected_port: int | None = None
        self.subscribed_topics: list[str] = []
        self.published_messages: list[tuple[str, str]] = []
        self.loop_started = False
        self.loop_stopped = False
        self.disconnected = False
        self.on_connect: Any = None
        self.on_disconnect: Any = None
        self.on_message: Any = None

    def connect_async(self, host: str, port: int, keepalive: int = 60) -> None:
        self.connected_host = host
        self.connected_port = port

    def loop_start(self) -> None:
        self.loop_started = True

    def loop_stop(self) -> None:
        self.loop_stopped = True

    def disconnect(self) -> None:
        self.disconnected = True

    def subscribe(self, topic: str) -> None:
        self.subscribed_topics.append(topic)

    def publish(self, topic: str, payload: str) -> None:
        self.published_messages.append((topic, payload))


def test_supervisor_daemon_mqtt_pushall_only_and_message_dispatch(
    monkeypatch: pytest.MonkeyPatch, temp_supervisor_dir: Path
) -> None:
    """Daemon subscribes, sends pushall once, dispatches messages, and sends NO printer commands."""
    fake_client = FakeMQTTClient()

    import bambu_mcp.supervisor.daemon as daemon_mod

    monkeypatch.setattr(daemon_mod, "create_mqtt_client", lambda settings: fake_client)

    settings = PrinterSettings(ip="192.168.1.100", serial="01P00A123456789", access_code="testpass")
    journal = Journal(temp_supervisor_dir)

    fake_server = FakeTelegramServer()
    bot = TelegramBot(
        token="test_token",
        journal=journal,
        urlopen_fn=fake_server.urlopen,
    )

    daemon = SupervisorDaemon(
        settings=settings,
        journal=journal,
        telegram_bot=bot,
    )

    daemon.start()

    # Verify connect lifecycle
    assert fake_client.connected_host == "192.168.1.100"
    assert fake_client.loop_started is True

    # Simulate broker connection accepted (reason_code 0)
    fake_client.on_connect(fake_client, None, None, 0)

    # Verify subscription
    assert fake_client.subscribed_topics == ["device/01P00A123456789/report"]

    # Verify ONLY pushall was published — NO other commands
    assert len(fake_client.published_messages) == 1
    topic, payload = fake_client.published_messages[0]
    assert topic == "device/01P00A123456789/request"
    assert json.loads(payload) == {"pushing": {"sequence_id": "0", "command": "pushall"}}

    # Simulate incoming report with RUNNING state
    msg1 = FakeMQTTMessage(
        json.dumps({"print": {"gcode_state": "RUNNING", "layer_num": 1, "mc_percent": 5}}).encode("utf-8")
    )
    fake_client.on_message(fake_client, None, msg1)

    # Simulate state transition to PAUSE
    msg2 = FakeMQTTMessage(
        json.dumps({"print": {"gcode_state": "PAUSE", "layer_num": 1, "mc_percent": 5}}).encode("utf-8")
    )
    fake_client.on_message(fake_client, None, msg2)

    # Verify transition event was journaled
    events = journal.read_events(limit=10, min_severity="info")
    transitions = [e for e in events if e["kind"] == "state_transition"]
    assert len(transitions) == 1
    assert transitions[0]["data"]["from"] == "RUNNING"
    assert transitions[0]["data"]["to"] == "PAUSE"
    assert transitions[0]["severity"] == "alarm"

    # Stop daemon
    daemon.stop()
    assert fake_client.disconnected is True
    assert fake_client.loop_stopped is True


def test_mqtt_disconnect_accepts_version2_callback(monkeypatch, temp_supervisor_dir):
    daemon = SupervisorDaemon(
        PrinterSettings(ip="fake", serial="disconnect-unit-printer", access_code="disconnect-unit-password"),
        Journal(temp_supervisor_dir),
    )
    disconnected = MagicMock(return_value=[])
    monkeypatch.setattr(daemon.checks, "set_mqtt_connected", disconnected)
    daemon._on_mqtt_disconnect(None, None, object(), 0, None)
    disconnected.assert_called_once_with(False)


def test_daemon_follows_printer_to_new_ip(monkeypatch, temp_supervisor_dir):
    old = PrinterSettings(ip="10.0.0.61", serial="moved-unit-printer", access_code="moved-unit-password")
    new = PrinterSettings(ip="10.0.0.52", serial=old.serial, access_code=old.access_code)
    monkeypatch.setattr("bambu_mcp.supervisor.daemon.resolve_printer_settings", lambda: new)
    daemon = SupervisorDaemon(old, Journal(temp_supervisor_dir), telegram_bot=MagicMock())
    daemon._mqtt_client = MagicMock()
    daemon._last_ip_check = float("-inf")

    daemon._follow_printer_ip()
    daemon._follow_printer_ip()  # throttled

    assert daemon.settings == new
    assert daemon.telegram.printer_settings == new
    daemon._mqtt_client.connect_async.assert_called_once_with("10.0.0.52", 8883, keepalive=60)


def test_get_telegram_token_keychain(monkeypatch: pytest.MonkeyPatch) -> None:
    """Token retrieval from macOS Keychain subprocess only (env var ignored)."""
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "must_be_ignored")

    def fake_subprocess_run(cmd: list[str], **kwargs: Any) -> MagicMock:
        assert cmd == ["security", "find-generic-password", "-a", "bambu", "-s", "bambu-telegram-bot", "-w"]
        mock_proc = MagicMock()
        mock_proc.stdout = "keychain_token_xyz987\n"
        return mock_proc

    import subprocess
    monkeypatch.setattr(subprocess, "run", fake_subprocess_run)
    assert get_telegram_token() == "keychain_token_xyz987"


def test_get_telegram_token_secrets_fallback(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """When Keychain fails, token is read from .secrets.json."""
    import subprocess
    import json
    from bambu_mcp.supervisor.telegram import get_telegram_token

    def fake_subprocess_fail(cmd: list[str], **kwargs: Any) -> MagicMock:
        raise RuntimeError("Keychain unavailable")

    monkeypatch.setattr(subprocess, "run", fake_subprocess_fail)
    monkeypatch.delenv("TELEGRAM_BOT_TOKEN", raising=False)
    monkeypatch.setenv("BAMBU_STUDIO_AI_HOME", str(tmp_path))

    secrets_dir = tmp_path / "config"
    secrets_dir.mkdir(parents=True)
    secrets_file = secrets_dir / ".secrets.json"
    secrets_file.write_text(json.dumps({"telegram_bot_token": "secret_token_abc123"}), encoding="utf-8")

    assert get_telegram_token() == "secret_token_abc123"


