"""Tests for interactive AMS card, /ams command, menu button, and calibration trigger."""

import json
from dataclasses import replace
from pathlib import Path
import time
import pytest

from bambu_mcp.printer.report import PrinterStatus, Tray, parse_status
from bambu_mcp.server import save_calibration_overrides
from bambu_mcp.supervisor.journal import Journal
from bambu_mcp.supervisor.telegram import MAIN_MENU_KEYBOARD, TelegramBot


@pytest.fixture
def ams_env(tmp_path, monkeypatch):
    monkeypatch.setenv("BAMBU_ALLOW_COMMANDS", "1")
    monkeypatch.setenv("BAMBU_MCP_WORKDIR", str(tmp_path / "workdir"))
    journal = Journal(tmp_path / "supervisor")
    journal.bind_first_owner(111)

    bot = TelegramBot("fake-bot-token", journal)
    messages: list[dict] = []
    edits: list[dict] = []
    deletes: list[dict] = []
    acknowledgements: list[tuple[str, str]] = []

    bot.send_message = lambda chat, text, reply_markup=None: (
        messages.append({"chat_id": chat, "text": text, "reply_markup": reply_markup}),
        {"ok": True, "result": {"message_id": len(messages)}},
    )[1]

    bot.edit_message_text = lambda chat, msg_id, text, reply_markup=None: (
        edits.append({"chat_id": chat, "message_id": msg_id, "text": text, "reply_markup": reply_markup}),
        {"ok": True},
    )[1]

    bot.delete_message = lambda chat, msg_id: (
        deletes.append({"chat_id": chat, "message_id": msg_id}),
        {"ok": True},
    )[1]

    bot.answer_callback_query = lambda query, text="": acknowledgements.append((query, text))

    state = {
        "status": parse_status({
            "gcode_state": "IDLE",
            "ams": {
                "tray_now": 255,
                "ams": [
                    {
                        "id": 0,
                        "tray": [
                            {"id": 0, "tray_type": "PLA", "tray_sub_brands": "Bambu PLA Basic", "tray_color": "FFFFFFFF", "remain": 85},
                            {"id": 1, "tray_type": "", "remain": 0},
                            {"id": 2, "tray_type": "", "remain": 0},
                            {"id": 3, "tray_type": "", "remain": 0},
                        ],
                    }
                ],
            },
            "vt_tray": {"tray_type": ""},
        }),
    }

    bot.status_fn = lambda: state["status"]
    return bot, state, messages, edits, deletes, acknowledgements, tmp_path / "workdir"


def send_cmd(bot: TelegramBot, text: str, chat: int = 111, chat_type: str = "private") -> None:
    bot.process_update({"message": {"chat": {"id": chat, "type": chat_type}, "text": text}})


def send_cb(bot: TelegramBot, data: str, chat: int = 111, user: int | None = None, chat_type: str = "private", msg_id: int = 10) -> None:
    bot.process_update({
        "callback_query": {
            "id": "query_test",
            "from": {"id": chat if user is None else user},
            "message": {"message_id": msg_id, "chat": {"id": chat, "type": chat_type}},
            "data": data,
        }
    })


def test_main_menu_keyboard_has_ams_button():
    """Verify [ 🧵 AMS ] is present in MAIN_MENU_KEYBOARD."""
    all_buttons = [btn["text"] for row in MAIN_MENU_KEYBOARD["keyboard"] for btn in row]
    assert "🧵 AMS" in all_buttons


def test_quick_menu_ams_button(ams_env):
    """Clicking the menu button 🧵 AMS opens the AMS card."""
    bot, _, messages, _, _, _, _ = ams_env
    send_cmd(bot, "🧵 AMS")
    assert len(messages) == 1
    last = messages[-1]
    assert "🧵 Стан AMS та котушок філаменту:" in last["text"]
    assert "Слот A1: Bambu PLA Basic" in last["text"]


def test_ams_command_occupied_trays_uncalibrated(ams_env):
    """Test /ams card rendering with an occupied tray without calibration overrides."""
    bot, _, messages, _, _, _, _ = ams_env
    send_cmd(bot, "/ams")

    assert len(messages) == 1
    text = messages[0]["text"]
    assert "🧵 Стан AMS та котушок філаменту:" in text
    assert "Слот A1: Bambu PLA Basic" in text
    assert "#FFFFFF" in text
    assert "85%" in text
    assert "⚪ Базовий профіль" in text
    assert "Слот A2: [Пусто]" in text
    assert "Слот A3: [Пусто]" in text
    assert "Слот A4: [Пусто]" in text
    assert "Слот Ext (External Spool): [Пусто]" in text

    # Verify inline keyboard
    keyboard = messages[0]["reply_markup"]["inline_keyboard"]
    callbacks = [btn["callback_data"] for row in keyboard for btn in row]
    texts = [btn["text"] for row in keyboard for btn in row]

    assert "ams:calib:0:0" in callbacks
    assert "🎯 Калібрувати A1" in texts
    assert "ams:refresh" in callbacks
    assert "ams:close" in callbacks


def test_ams_command_empty_trays(ams_env):
    """Test /ams card rendering when all slots are empty."""
    bot, state, messages, _, _, _, _ = ams_env
    state["status"] = parse_status({"gcode_state": "IDLE"})
    send_cmd(bot, "/ams")

    assert len(messages) == 1
    text = messages[0]["text"]
    assert "🧵 Стан AMS та котушок філаменту:" in text
    assert "Слот A1: [Пусто]" in text
    assert "Слот A2: [Пусто]" in text
    assert "Слот A3: [Пусто]" in text
    assert "Слот A4: [Пусто]" in text
    assert "Слот Ext (External Spool): [Пусто]" in text

    keyboard = messages[0]["reply_markup"]["inline_keyboard"]
    callbacks = [btn["callback_data"] for row in keyboard for btn in row]
    # No calib buttons
    assert not any(cb.startswith("ams:calib:") for cb in callbacks)
    assert "ams:refresh" in callbacks
    assert "ams:close" in callbacks


def test_ams_command_calibrated_overrides(ams_env):
    """Test /ams card displays calibration parameters when overrides exist."""
    bot, state, messages, _, _, _, workdir = ams_env
    save_calibration_overrides(
        "PETG",
        {"filament_flow_ratio": 0.94, "k_value": 0.038, "hot_plate_temp": 75},
        workdir=workdir,
    )

    state["status"] = parse_status({
        "ams": {
            "tray_now": 1,  # Slot A2 feeding
            "ams": [
                {
                    "id": 0,
                    "tray": [
                        {"id": 0, "tray_type": "PLA", "tray_sub_brands": "PLA Basic", "remain": 100},
                        {"id": 1, "tray_type": "PETG", "tray_sub_brands": "Generic PETG", "tray_color": "00FF00FF", "remain": 50},
                    ],
                }
            ],
        }
    })

    send_cmd(bot, "/ams")
    assert len(messages) == 1
    text = messages[0]["text"]

    # Slot A2 is active (feeding) and calibrated
    assert "Слот A2: Generic PETG 🟢 Подається" in text
    assert "⚙️ Калібровано: Flow: 0.94 | K: 0.038 | Bed: 75°C" in text

    # Slot A1 is not calibrated
    assert "Слот A1: PLA Basic" in text
    assert "⚪ Базовий профіль" in text


def test_ams_command_external_spool_occupied(ams_env):
    """Test /ams card with loaded external spool."""
    bot, state, messages, _, _, _, _ = ams_env
    state["status"] = parse_status({
        "ams": {"tray_now": 254},
        "vt_tray": {"tray_type": "TPU", "tray_sub_brands": "Generic TPU", "tray_color": "0000FFFF", "remain": 70},
    })

    send_cmd(bot, "/ams")
    assert len(messages) == 1
    text = messages[0]["text"]

    assert "Слот Ext (External Spool): Generic TPU 🟢 Подається" in text
    assert "#0000FF" in text
    assert "70%" in text

    keyboard = messages[0]["reply_markup"]["inline_keyboard"]
    callbacks = [btn["callback_data"] for row in keyboard for btn in row]
    assert "ams:calib:ext:0" in callbacks


def test_ams_status_unavailable(ams_env):
    """Resilient behavior when printer status is None or fails."""
    bot, _, messages, _, _, _, _ = ams_env
    bot.status_fn = lambda: None

    send_cmd(bot, "/ams")
    assert len(messages) == 1
    text = messages[0]["text"]
    assert "🧵 Стан AMS та котушок філаменту:" in text
    assert "⚠️ Дані стану принтера недоступні" in text

    keyboard = messages[0]["reply_markup"]["inline_keyboard"]
    callbacks = [btn["callback_data"] for row in keyboard for btn in row]
    assert "ams:refresh" in callbacks
    assert "ams:close" in callbacks


def test_ams_refresh_callback(ams_env):
    """ams:refresh updates existing message with fresh printer status."""
    bot, state, messages, edits, _, acknowledgements, _ = ams_env
    send_cmd(bot, "/ams")
    assert len(messages) == 1

    # Update printer state with slot A2 now loaded
    state["status"] = parse_status({
        "ams": {
            "tray_now": 255,
            "ams": [
                {
                    "id": 0,
                    "tray": [
                        {"id": 0, "tray_type": "PLA", "tray_sub_brands": "Bambu PLA Basic", "tray_color": "FFFFFFFF", "remain": 85},
                        {"id": 1, "tray_type": "ABS", "tray_sub_brands": "eSUN ABS", "tray_color": "112233FF", "remain": 90},
                    ],
                }
            ],
        }
    })

    send_cb(bot, "ams:refresh", msg_id=messages[0].get("message_id", 1))

    assert any(a[1] == "Оновлено" for a in acknowledgements)
    assert len(edits) == 1
    edited_text = edits[0]["text"]
    assert "Слот A2: eSUN ABS" in edited_text
    assert "#112233" in edited_text

    callbacks = [btn["callback_data"] for row in edits[0]["reply_markup"]["inline_keyboard"] for btn in row]
    assert "ams:calib:0:1" in callbacks


def test_ams_close_callback(ams_env):
    """ams:close deletes message and acknowledges callback."""
    bot, _, messages, _, deletes, acknowledgements, _ = ams_env
    send_cmd(bot, "/ams")
    msg_id = 42
    send_cb(bot, "ams:close", msg_id=msg_id)

    assert any(a[1] == "Закрито" for a in acknowledgements)
    assert len(deletes) == 1
    assert deletes[0]["message_id"] == msg_id


def test_ams_calib_callback_triggers_workflow(ams_env):
    """ams:calib:0:0 triggers calibration workflow preselecting the slot filament."""
    bot, _, messages, _, _, acknowledgements, _ = ams_env
    send_cmd(bot, "/ams")
    messages.clear()

    send_cb(bot, "ams:calib:0:0")

    # Acknowledges callback with filament name
    assert any("Bambu PLA Basic" in a[1] for a in acknowledgements)

    # Calibration menu was dispatched
    assert len(messages) == 1
    calib_msg = messages[0]
    assert "Калібрування 3D-друку" in calib_msg["text"]
    assert "Bambu PLA Basic" in calib_msg["text"]
    callbacks = [btn["callback_data"] for row in calib_msg["reply_markup"]["inline_keyboard"] for btn in row]
    assert "calib:test:cube" in callbacks
    assert "calib:close" in callbacks


def test_ams_callback_rejected_in_group(ams_env):
    """AMS callbacks are rejected when clicked in group chats."""
    bot, _, _, _, deletes, acknowledgements, _ = ams_env
    send_cb(bot, "ams:close", chat_type="group")
    assert any("особистому чаті" in a[1] for a in acknowledgements)
    assert len(deletes) == 0
