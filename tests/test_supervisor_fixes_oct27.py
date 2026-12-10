"""Tests for supervisor bug fixes implemented on 2026-10-27:
1. vision: callback security checks (group chat & user_id mismatch rejection).
2. ctl:clear_status answers callback query exactly once.
3. clear_status prevents re-triggering finish events and duplicate milestone photos.
4. Calibration parameter clamping, chat binding, and material inference break.
"""

import time
from unittest.mock import MagicMock

import pytest

from bambu_mcp.printer.client import PrinterSettings
from bambu_mcp.printer.report import parse_status
from bambu_mcp.supervisor import daemon as mod
from bambu_mcp.supervisor.calibration_workflow import CalibrationSession
from bambu_mcp.supervisor.checks import SupervisorChecks
from bambu_mcp.supervisor.journal import Journal
from bambu_mcp.supervisor.telegram import TelegramBot


def test_vision_callback_rejected_in_group_chat(tmp_path):
    """Vision approval callbacks must be rejected if executed from a group or supergroup."""
    journal = Journal(tmp_path / "supervisor")
    journal.bind_first_owner(123)
    journal.allow_chat(-100555)  # Group is in allowed chats
    bot = TelegramBot("fake_token", journal)

    answers = []
    bot.answer_callback_query = lambda q, text="": answers.append((q, text))
    approval_mock = MagicMock(return_value="OK")
    bot.approval_fn = approval_mock

    # Group callback attempt
    bot.process_update({
        "callback_query": {
            "id": "q_group",
            "from": {"id": 123},
            "message": {
                "message_id": 1,
                "chat": {"id": -100555, "type": "supergroup"},
            },
            "data": "vision:rec_123:Так",
        }
    })

    assert approval_mock.call_count == 0
    assert any("Керування доступне лише в особистому чаті" in text for _, text in answers)


def test_vision_callback_rejected_when_user_id_mismatched(tmp_path):
    """Vision approval callbacks must be rejected if user_id != chat_id in private chat."""
    journal = Journal(tmp_path / "supervisor")
    journal.bind_first_owner(123)
    bot = TelegramBot("fake_token", journal)

    answers = []
    bot.answer_callback_query = lambda q, text="": answers.append((q, text))
    approval_mock = MagicMock(return_value="OK")
    bot.approval_fn = approval_mock

    # Mismatched user clicking in private chat
    bot.process_update({
        "callback_query": {
            "id": "q_user",
            "from": {"id": 999},  # Attacker or non-owner
            "message": {
                "message_id": 1,
                "chat": {"id": 123, "type": "private"},
            },
            "data": "vision:rec_123:Так",
        }
    })

    assert approval_mock.call_count == 0
    assert any("Керування доступне лише в особистому чаті" in text for _, text in answers)


def test_clear_status_answers_callback_query_exactly_once(tmp_path, monkeypatch):
    """ctl:clear_status must answer callback query once with 'Очищено'."""
    monkeypatch.setenv("BAMBU_ALLOW_COMMANDS", "1")
    journal = Journal(tmp_path / "supervisor")
    journal.bind_first_owner(123)
    bot = TelegramBot("fake_token", journal)

    answers = []
    bot.answer_callback_query = lambda q, text="": answers.append((q, text))
    bot.send_message = lambda chat, text, reply_markup=None: {"ok": True}
    clear_mock = MagicMock()
    bot.clear_job_fn = clear_mock
    bot.get_status_fn = lambda: parse_status({"gcode_state": "IDLE"})

    bot.process_update({
        "callback_query": {
            "id": "q_clear",
            "from": {"id": 123},
            "message": {
                "message_id": 1,
                "chat": {"id": 123, "type": "private"},
            },
            "data": "ctl:clear_status",
        }
    })

    assert clear_mock.call_count == 1
    # Exactly one answer for q_clear
    query_answers = [text for q, text in answers if q == "q_clear"]
    assert query_answers == ["Очищено"]


def test_clear_status_prevents_duplicate_finish_milestone(tmp_path):
    """After clearing status, repeated MQTT reports with FINISH must not re-trigger finish milestone or events."""
    now = [1000.0]
    checks = SupervisorChecks(clock=lambda: now[0])
    journal = Journal(tmp_path / "supervisor")
    journal.bind_first_owner(123)
    settings = PrinterSettings(ip="127.0.0.1", serial="P2S123", access_code="secret")
    bot = TelegramBot("fake_token", journal, settings)

    milestone_photos = []
    bot.send_milestone_photo = lambda caption: milestone_photos.append(caption)

    daemon = mod.SupervisorDaemon(settings, journal, bot, checks)

    # 1. Start print
    daemon.feed_report({"gcode_state": "RUNNING", "gcode_file": "dragon.gcode", "layer_num": 1, "total_layer_num": 100})
    assert len(milestone_photos) == 0

    # 2. Print finishes
    daemon.feed_report({"gcode_state": "FINISH", "gcode_file": "dragon.gcode", "layer_num": 100, "total_layer_num": 100})
    assert len(milestone_photos) == 1
    assert "завершено" in milestone_photos[0].lower()

    # 3. User clicks clear status
    daemon.clear_finished_job()
    assert checks.last_state == "IDLE"
    assert checks.last_status.state == "IDLE"

    # 4. Incoming MQTT messages from printer still carrying FINISH
    events1 = daemon.feed_report({"gcode_state": "FINISH", "gcode_file": "dragon.gcode", "layer_num": 100, "total_layer_num": 100})
    events2 = daemon.feed_report({"gcode_state": "FINISH", "gcode_file": "dragon.gcode", "layer_num": 100, "total_layer_num": 100})

    # Milestone photo must not be sent again!
    assert len(milestone_photos) == 1
    # Telemetry remains IDLE
    assert checks.last_status.state == "IDLE"
    assert not any(e.get("kind") == "state_transition" and e.get("data", {}).get("to") == "FINISH" for e in events1 + events2)


@pytest.fixture
def bot_and_workflow(tmp_path, monkeypatch):
    monkeypatch.setenv("BAMBU_MCP_WORKDIR", str(tmp_path / "workdir"))
    journal = Journal(tmp_path / "supervisor")
    journal.bind_first_owner(12345)
    bot = TelegramBot("123456:FAKE_TOKEN_FOR_CALIB", journal)
    messages = []
    callback_answers = []

    def fake_send_message(chat_id, text, reply_markup=None):
        msg = {"chat_id": chat_id, "text": text, "reply_markup": reply_markup}
        messages.append(msg)
        return {"ok": True, "result": {"message_id": len(messages)}}

    def fake_answer_callback(query_id, text=""):
        callback_answers.append((query_id, text))
        return {"ok": True}

    bot.send_message = fake_send_message
    bot.answer_callback_query = fake_answer_callback
    bot.download_document = MagicMock(return_value=b"\xff\xd8\xff\xe0" + b"\x00" * 100)

    # Mock print_workflow
    mock_pw = MagicMock()
    mock_pw._drafts = {}
    mock_pw.backend.ams.return_value = [{"label": "A1", "material": "PETG", "color": "#FF0000"}]
    bot.print_workflow = mock_pw

    return bot, bot.calibration_workflow, mock_pw, messages, callback_answers, tmp_path / "workdir"


def test_calibration_clamping_and_chat_binding(bot_and_workflow):
    """Verify K-factor and bed temp clamping, chat binding, and photo clearing."""
    bot, calib_wf, _, messages, callback_answers, workdir = bot_and_workflow

    with pytest.MonkeyPatch.context() as mp:
        # Mock vision to return extreme K-factor and bed delta
        fake_result = {
            "flow_ratio_delta": 0.50,  # Base 0.98 + 0.50 = 1.48 -> clamped to 1.30
            "k_factor": 2.5,          # Extreme -> clamped to 0.10
            "bed_temperature_delta": 80.0, # Base 70 + 80 = 150 -> clamped to 100
            "overhang_fan_speed_delta": 0.0,
            "bridge_speed_delta": 0.0,
            "reason": "Extreme test",
        }
        mp.setattr("bambu_mcp.supervisor.vision.evaluate_calibration", lambda *a, **kw: fake_result)

        # Trigger analysis
        session = CalibrationSession(chat_id=12345, test_type="cube", material="PETG")
        calib_wf._sessions[12345] = session
        workdir.mkdir(parents=True, exist_ok=True)
        fake_frame = workdir / "test_frame.jpg"
        fake_frame.write_bytes(b"\xff\xd8\xff\xe0")
        session.photos.append(fake_frame)

        calib_wf._trigger_analysis(12345)
        # Wait for executor thread to finish
        calib_wf._executor.shutdown(wait=True)

        assert len(calib_wf._proposals) == 1
        token, prop = next(iter(calib_wf._proposals.items()))

        overrides = prop["overrides"]
        assert overrides["filament_flow_ratio"] == 1.30
        assert overrides["k_value"] == 0.10
        assert overrides["hot_plate_temp"] == 100
        assert prop["chat_id"] == 12345

        # Photos must be cleared after analysis
        assert len(session.photos) == 0

        # Try to apply proposal from a different chat_id
        calib_wf.handle_callback(99999, 1, "q_foreign", f"calib:apply:{token}")
        assert any("іншого чату" in text for q, text in callback_answers if q == "q_foreign")

        # Now apply from authorized chat
        calib_wf.handle_callback(12345, 1, "q_auth", f"calib:apply:{token}")
        assert any("застосовано" in text.lower() for q, text in callback_answers if q == "q_auth")


def test_material_inference_picks_latest_own_command(bot_and_workflow):
    """Verify reverse search stops at the newest own_command instead of oldest."""
    bot, calib_wf, _, _, _, _ = bot_and_workflow

    # Record older event: PLA
    bot.journal.record_event("own_command", data={"command": "start_print", "presets_used": {"filaments": ["Bambu PLA Basic"]}})
    # Record newer event: PETG
    bot.journal.record_event("own_command", data={"command": "start_print", "presets_used": {"filaments": ["Generic PETG 333"]}})

    test_type, material = calib_wf._resolve_recent_test_type_and_material(12345)
    assert material == "PETG"


def test_main_menu_keyboard_has_calibration_button():
    """Verify [ 🎯 Калібрування ] is present in MAIN_MENU_KEYBOARD."""
    from bambu_mcp.supervisor.telegram import MAIN_MENU_KEYBOARD
    all_buttons = [btn["text"] for row in MAIN_MENU_KEYBOARD["keyboard"] for btn in row]
    assert "🎯 Калібрування" in all_buttons


def test_quick_menu_calibration_button(bot_and_workflow):
    """Clicking the text button 🎯 Калібрування or Калібрувати opens the calibration menu."""
    bot, calib_wf, _, messages, _, _ = bot_and_workflow

    # User clicks button "🎯 Калібрування"
    bot.process_update({"message": {"chat": {"id": 12345, "type": "private"}, "text": "🎯 Калібрування"}})
    assert len(messages) >= 1
    assert "Калібрування 3D-друку" in messages[-1]["text"]

    # Also works for "Калібрувати"
    bot.process_update({"message": {"chat": {"id": 12345, "type": "private"}, "text": "Калібрувати"}})
    assert "Калібрування 3D-друку" in messages[-1]["text"]
