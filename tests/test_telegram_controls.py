"""Live-control behavior with fake transport and command execution only."""

from dataclasses import replace
import time

import pytest

from bambu_mcp.printer.report import PrinterStatus, parse_status
from bambu_mcp.supervisor.journal import Journal
from bambu_mcp.supervisor.telegram import MAIN_MENU_KEYBOARD, TelegramBot


@pytest.fixture
def controls(tmp_path, monkeypatch):
    monkeypatch.setenv("BAMBU_ALLOW_COMMANDS", "1")
    journal = Journal(tmp_path / "supervisor")
    journal.bind_first_owner(111)
    bot = TelegramBot("fake-bot-token", journal)
    messages, acknowledgements, commands = [], [], []
    bot.send_message = lambda chat, text, reply_markup=None: messages.append(
        {"chat_id": chat, "text": text, "reply_markup": reply_markup})
    bot.answer_callback_query = lambda query, text="": acknowledgements.append((query, text))
    state = {"status": parse_status({"gcode_state": "RUNNING", "subtask_name": "dragon",
                                    "mc_remaining_time": 85, "mc_percent": 20,
                                    "layer_num": 20, "total_layer_num": 100}),
             "observed": time.time()}
    bot.get_status_fn = lambda: state["status"]
    bot.status_observed_at_fn = lambda: state["observed"]

    def execute(command, expected):
        commands.append((command, expected.file))
        return {"sent": True, "ack": {"result": "success"}}

    bot.runtime_command_fn = execute
    return bot, state, messages, commands


def command(bot, text, chat=111, chat_type="private"):
    bot.process_update({"message": {"chat": {"id": chat, "type": chat_type}, "text": text}})


def callback(bot, data, chat=111, user=None, chat_type="private"):
    bot.process_update({"callback_query": {"id": "query", "from": {"id": chat if user is None else user},
                                           "message": {"message_id": 1, "chat": {"id": chat, "type": chat_type}},
                                           "data": data}})


def confirm_data(messages):
    return messages[-1]["reply_markup"]["inline_keyboard"][0][0]["callback_data"]


def test_status_eta_and_inline_controls(controls):
    bot, _, messages, commands = controls
    command(bot, "/status")
    assert "1 год 25 хв" in messages[-1]["text"]
    assert "Орієнтовне завершення" in messages[-1]["text"]
    assert "Дані отримано" in messages[-1]["text"]
    buttons = [b["text"] for row in messages[-1]["reply_markup"]["inline_keyboard"] for b in row]
    assert buttons[:4] == ["Статус", "Камера", "Пауза", "Зупинити"]
    assert not commands


def test_paused_status_has_remaining_without_false_finish_time(controls):
    bot, state, messages, _ = controls
    state["status"] = replace(state["status"], state="PAUSE")
    command(bot, "/status")
    assert "Залишилось: 1 год 25 хв" in messages[-1]["text"]
    assert "Орієнтовне завершення" not in messages[-1]["text"]


def test_unknown_and_stale_status_have_no_finish_estimate_or_controls(controls):
    bot, state, messages, _ = controls
    for observed in (None, time.time() - 121):
        state["observed"] = observed
        command(bot, "/status")
        assert "Орієнтовне завершення" not in messages[-1]["text"]
        assert len(messages[-1]["reply_markup"]["inline_keyboard"]) == 1


def test_stop_requires_explicit_confirmation_consumed_once(controls):
    bot, _, messages, commands = controls
    command(bot, "/stop")
    data = confirm_data(messages)
    assert not commands
    callback(bot, data)
    callback(bot, data)
    assert commands == [("stop", "dragon")]
    assert "неактуальна" in messages[-1]["text"]


def test_stop_expiry_and_job_replacement_rejected(controls):
    bot, state, messages, commands = controls
    command(bot, "/stop")
    data = confirm_data(messages)
    token = data.split(":")[-1]
    bot._stop_confirmations[token]["expires"] = time.time() - 1
    callback(bot, data)
    assert not commands
    command(bot, "/stop")
    data = confirm_data(messages)
    state["status"] = replace(state["status"], file="another")
    callback(bot, data)
    assert not commands


def test_same_name_new_lifecycle_rejects_old_stop(controls):
    bot, _, messages, commands = controls
    command(bot, "/stop")
    data = confirm_data(messages)
    bot.journal.record_event("state_transition", data={"from": "PREPARE", "to": "RUNNING"})
    callback(bot, data)
    assert not commands


def test_switch_disabled_no_runtime_call(controls, monkeypatch):
    bot, _, messages, commands = controls
    command(bot, "/stop")
    data = confirm_data(messages)
    monkeypatch.setenv("BAMBU_ALLOW_COMMANDS", "0")
    callback(bot, data)
    command(bot, "/pause")
    assert not commands
    assert "вимкнено" in messages[-1]["text"]


def test_pause_runs_only_on_fresh_running_status(controls):
    bot, state, _, commands = controls
    command(bot, "/pause")
    assert commands == [("pause", "dragon")]
    state["status"] = replace(state["status"], state="PAUSE")
    command(bot, "/pause")
    state["status"] = replace(state["status"], state="RUNNING")
    state["observed"] = time.time() - 121
    command(bot, "/pause")
    assert len(commands) == 1


def test_other_chat_or_group_cannot_confirm(controls):
    bot, _, messages, commands = controls
    bot.journal.allow_chat(222)
    bot.journal.allow_chat(-100)
    command(bot, "/stop")
    data = confirm_data(messages)
    callback(bot, data, chat=222)
    callback(bot, data, user=222)
    callback(bot, data, chat=-100, user=111, chat_type="group")
    command(bot, "/pause", chat=-100, chat_type="group")
    assert not commands


def test_stop_cancel_and_layer_regression_rejected(controls):
    bot, state, messages, commands = controls
    command(bot, "/stop")
    data = confirm_data(messages)
    callback(bot, data.replace(":confirm:", ":cancel:"))
    callback(bot, data)
    assert not commands
    command(bot, "/stop")
    data = confirm_data(messages)
    state["status"] = replace(state["status"], layer=1)
    callback(bot, data)
    assert not commands


def test_default_runtime_precondition_rejects_fresh_report_for_other_job(controls, monkeypatch):
    from bambu_mcp import server

    bot, _, messages, _ = controls
    bot.runtime_command_fn = None
    checked = []

    def fake_execute(command_name, builder, args, precondition):
        with pytest.raises(ValueError):
            precondition({"gcode_state": "RUNNING", "subtask_name": "changed", "total_layer_num": 100})
        checked.append(command_name)
        return {"sent": False}

    monkeypatch.setattr(server, "_execute_command_tool", fake_execute)
    command(bot, "/pause")
    assert checked == ["pause"]
    assert "не надіслано" in messages[-1]["text"]


def test_quick_menu_status_button(controls):
    bot, _, messages, _ = controls
    for text in ("📊 Статус", "Статус", "статус"):
        command(bot, text)
        assert "1 год 25 хв" in messages[-1]["text"]
        buttons = [b["text"] for row in messages[-1]["reply_markup"]["inline_keyboard"] for b in row]
        assert "Статус" in buttons


def test_quick_menu_camera_button(controls):
    bot, _, messages, _ = controls
    photos = []
    bot.send_photo = lambda chat, photo, caption="", reply_markup=None: photos.append(
        {"chat_id": chat, "photo": photo, "caption": caption}
    ) or {"ok": True}
    bot.grab_frame_fn = lambda: b"camera_frame_data"

    for text in ("📸 Камера", "Камера", "камера", "фото", "📸 фото"):
        command(bot, text)
        assert len(photos) > 0
        assert photos[-1]["chat_id"] == 111
        assert photos[-1]["photo"] == b"camera_frame_data"
        assert "Поточний кадр" in photos[-1]["caption"]


def test_status_inline_camera_and_status_buttons(controls):
    bot, _, messages, _ = controls
    photos = []
    acks = []
    bot.send_photo = lambda chat, photo, caption="", reply_markup=None: photos.append(
        {"chat_id": chat, "photo": photo, "caption": caption}
    ) or {"ok": True}
    bot.answer_callback_query = lambda query, text="": acks.append((query, text))
    bot.grab_frame_fn = lambda: b"camera_frame_data"

    # 1. Clicking ctl:photo by owner
    callback(bot, "ctl:photo", chat=111)
    assert len(photos) == 1
    assert photos[-1]["chat_id"] == 111
    assert acks[-1][1] == "📸 Отримую фото..."

    # 2. Clicking ctl:photo by allowed second user on forwarded message (chat=111, user=222)
    bot.journal.allow_chat(222)
    callback(bot, "ctl:photo", chat=111, user=222)
    assert len(photos) == 2
    assert photos[-1]["chat_id"] == 222
    assert acks[-1][1] == "📸 Отримую фото..."

    # 3. Clicking ctl:photo by unauthorized user (333)
    callback(bot, "ctl:photo", chat=111, user=333)
    assert len(photos) == 2  # No new photo sent
    assert acks[-1][1] == "Доступ заборонено"

    # 4. Clicking ctl:status by allowed user
    callback(bot, "ctl:status", chat=222, user=222)
    assert acks[-1][1] == "📊 Оновлюю статус..."
    assert messages[-1]["chat_id"] == 222


def test_quick_menu_search_button(controls):
    bot, _, messages, _ = controls
    for text in ("🔍 Пошук", "Пошук", "пошук"):
        command(bot, text)
        assert "Пошук 3D-моделей" in messages[-1]["text"]
        assert "/search" in messages[-1]["text"]


def test_quick_menu_stop_button(controls):
    bot, _, messages, commands = controls
    for text in ("🛑 Зупинка", "Зупинка", "зупинка"):
        command(bot, text)
        data = confirm_data(messages)
        callback(bot, data)
        assert commands[-1] == ("stop", "dragon")


def test_quick_menu_stop_in_group_rejected(controls):
    bot, _, messages, commands = controls
    bot.journal.allow_chat(-100)
    command(bot, "🛑 Зупинка", chat=-100, chat_type="group")
    assert not commands
    assert "лише в особистому чаті" in messages[-1]["text"]

    command(bot, "Зупинка", chat=-100, chat_type="group")
    assert not commands
    assert "лише в особистому чаті" in messages[-1]["text"]


def test_start_and_help_include_main_menu_keyboard(controls):
    bot, _, messages, _ = controls
    command(bot, "/start")
    assert messages[-1]["reply_markup"] == MAIN_MENU_KEYBOARD
    assert "Бот спостереження Bambu AI активний" in messages[-1]["text"]

    command(bot, "/help")
    assert messages[-1]["reply_markup"] == MAIN_MENU_KEYBOARD
    assert "Бот спостереження Bambu AI активний" in messages[-1]["text"]


def test_first_owner_registration_includes_main_menu_keyboard(tmp_path):
    journal = Journal(tmp_path / "empty_sup")
    bot = TelegramBot("fake-bot-token", journal)
    messages = []
    bot.send_message = lambda chat, text, reply_markup=None: messages.append(
        {"chat_id": chat, "text": text, "reply_markup": reply_markup}
    )
    bot.process_update({"message": {"chat": {"id": 999, "type": "private"}, "text": "/start"}})
    assert len(messages) == 1
    assert messages[0]["reply_markup"] == MAIN_MENU_KEYBOARD
    assert "зареєстровані як власник" in messages[0]["text"]


def test_status_finish_has_clear_button_and_clears_status(controls):
    bot, _, messages, _ = controls
    cleared = []
    finish_status = PrinterStatus(
        state="FINISH",
        active=False,
        progress_pct=100,
        layer=20,
        total_layers=20,
        file="cube.3mf",
        nozzle_temp=25.0,
        nozzle_target=0.0,
        bed_temp=25.0,
        bed_target=0.0,
        chamber_temp=25.0,
        remaining_min=0,
        speed=None,
        light="off",
        print_error=None,
        hms=(),
        trays=(),
    )
    current_status = [finish_status]
    bot.get_status_fn = lambda: current_status[0]

    def do_clear():
        cleared.append(True)
        current_status[0] = replace(
            finish_status,
            state="IDLE",
            file=None,
            progress_pct=None,
            layer=None,
            total_layers=None,
        )

    bot.clear_job_fn = do_clear
    command(bot, "/status")
    assert "Стан: Друк завершено (FINISH) ✅" in messages[-1]["text"]
    assert "cube.3mf" in messages[-1]["text"]
    markup = messages[-1]["reply_markup"]["inline_keyboard"]
    assert any(b["text"] == "🧹 Очистити статус" for row in markup for b in row)

    # Click clear status
    callback(bot, "ctl:clear_status")
    assert cleared == [True]
    assert any("Статус друку очищено" in m["text"] for m in messages)
    assert "Стан: Вільний (IDLE) 🟢" in messages[-1]["text"]


def test_idle_status_has_no_stale_print_telemetry(controls):
    bot, _, messages, _ = controls
    idle_status = PrinterStatus(
        state="IDLE",
        active=False,
        progress_pct=None,
        layer=None,
        total_layers=None,
        file=None,
        nozzle_temp=25.0,
        nozzle_target=0.0,
        bed_temp=25.0,
        bed_target=0.0,
        chamber_temp=25.0,
        remaining_min=None,
        speed=None,
        light="off",
        print_error=None,
        hms=(),
        trays=(),
    )
    bot.get_status_fn = lambda: idle_status
    command(bot, "/status")
    text = messages[-1]["text"]
    assert "Стан: Вільний (IDLE) 🟢" in text
    assert "немає активного друку" in text
    assert "Шар:" not in text
    assert "Прогрес:" not in text


def test_status_failed_has_clear_button_and_clears_status(controls):
    bot, _, messages, _ = controls
    cleared = []
    failed_status = PrinterStatus(
        state="FAILED",
        active=False,
        progress_pct=99,
        layer=360,
        total_layers=360,
        file="perehodnik.stl",
        nozzle_temp=140.0,
        nozzle_target=0.0,
        bed_temp=61.0,
        bed_target=0.0,
        chamber_temp=30.0,
        remaining_min=0,
        speed=None,
        light="off",
        print_error=None,
        hms=(),
        trays=(),
    )
    current_status = [failed_status]
    bot.get_status_fn = lambda: current_status[0]

    def do_clear():
        cleared.append(True)
        current_status[0] = replace(
            failed_status,
            state="IDLE",
            file=None,
            progress_pct=None,
            layer=None,
            total_layers=None,
        )

    bot.clear_job_fn = do_clear
    command(bot, "/status")
    assert "Стан: Зупинено / Помилка (FAILED) 🛑" in messages[-1]["text"]
    assert "perehodnik.stl" in messages[-1]["text"]
    markup = messages[-1]["reply_markup"]["inline_keyboard"]
    assert any(b["text"] == "🧹 Очистити статус" for row in markup for b in row)

    # Click clear status
    callback(bot, "ctl:clear_status")
    assert cleared == [True]
    assert any("Статус друку очищено" in m["text"] for m in messages)
    assert "Стан: Вільний (IDLE) 🟢" in messages[-1]["text"]


def test_status_99_final_layer_shows_100_percent(controls):
    bot, _, messages, _ = controls
    status = PrinterStatus(
        state="RUNNING",
        active=True,
        progress_pct=99,
        layer=360,
        total_layers=360,
        file="perehodnik.stl",
        nozzle_temp=220.0,
        nozzle_target=0.0,
        bed_temp=60.0,
        bed_target=0.0,
        chamber_temp=30.0,
        remaining_min=0,
        speed="standard",
        light="off",
        print_error=None,
        hms=(),
        trays=(),
    )
    bot.get_status_fn = lambda: status
    command(bot, "/status")
    assert "Прогрес: 100% (завершення)" in messages[-1]["text"]


def test_notify_failed_event_has_clear_button(controls):
    bot, _, messages, _ = controls
    bot.notify_event({
        "kind": "state_transition",
        "severity": "alarm",
        "message": "Print failed: transitioned to FAILED",
        "data": {"from": "PAUSE", "to": "FAILED", "file": "test.3mf"},
    })
    assert len(messages) == 1
    assert "Друк test.3mf зупинено" in messages[0]["text"]
    markup = messages[0]["reply_markup"]["inline_keyboard"]
    assert any(b["text"] == "🧹 Очистити статус" for row in markup for b in row)
    assert not any(b["text"] == "Стоп" for row in markup for b in row)


def test_paused_status_offers_resume(controls):
    bot, state, messages, commands = controls
    state["status"] = replace(state["status"], state="PAUSE")
    command(bot, "/status")
    buttons = {b["text"]: b["callback_data"] for row in messages[-1]["reply_markup"]["inline_keyboard"] for b in row}
    assert "Пауза" not in buttons
    callback(bot, buttons["▶️ Продовжити"])
    assert commands == [("resume", "dragon")]
    assert messages[-1]["text"] == "▶️ Друк продовжено."
    callback(bot, buttons["▶️ Продовжити"])  # token consumed once
    assert commands == [("resume", "dragon")]


def test_running_status_offers_speed_levels(controls):
    bot, state, messages, commands = controls
    command(bot, "/status")
    buttons = {b["text"]: b["callback_data"] for row in messages[-1]["reply_markup"]["inline_keyboard"] for b in row}
    assert {"🐢 Тихо", "⚡ Спорт"} <= {t.removeprefix("✓ ") for t in buttons}
    callback(bot, buttons["⚡ Спорт"])
    assert commands == [("speed_sport", "dragon")]
    assert messages[-1]["text"] == "Швидкість: ⚡ Спорт."


def test_new_job_drops_previous_layer_and_long_first_layer_is_not_a_stall():
    from bambu_mcp.supervisor.checks import SupervisorChecks

    t = [0.0]
    checks = SupervisorChecks(clock=lambda: t[0])
    checks.feed_report({"gcode_state": "RUNNING", "subtask_name": "old", "layer_num": 185, "mc_percent": 99})
    checks.feed_report({"gcode_state": "FINISH", "mc_percent": 100})
    checks.feed_report({"gcode_state": "PREPARE", "subtask_name": "drawer_case"})
    assert checks.last_status.layer is None and checks.last_status.progress_pct is None
    checks.feed_report({"gcode_state": "RUNNING", "layer_num": 1, "mc_percent": 1})
    for minute in range(1, 40):  # 39 min on layer 1 while % keeps moving
        t[0] = minute * 60.0
        events = checks.feed_report({"mc_percent": 1 + minute // 5})
        assert not any(e["kind"] == "layer_stall" for e in events)


