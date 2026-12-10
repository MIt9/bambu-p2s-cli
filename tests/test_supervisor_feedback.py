"""Supervisor command and feedback regressions; every external boundary is fake."""
from datetime import datetime, timezone
from unittest.mock import Mock

import pytest

from bambu_mcp import server
from bambu_mcp.printer.client import PrinterSettings
from bambu_mcp.supervisor.checks import SupervisorChecks
from bambu_mcp.supervisor.daemon import SupervisorDaemon
from bambu_mcp.supervisor.journal import Journal
from bambu_mcp.supervisor.telegram import TelegramBot, FEEDBACK_ANSWERS


@pytest.fixture
def rig(tmp_path, monkeypatch):
    monkeypatch.delenv("BAMBU_ALLOW_COMMANDS", raising=False)
    journal = Journal(tmp_path / "supervisor")
    journal.bind_first_owner(1)
    settings = PrinterSettings(ip="fake", serial="fake-serial", access_code="fake-secret")
    checks = SupervisorChecks(clock=lambda: 1000)
    bot = TelegramBot("fake-token", journal, settings, lambda: checks.last_status,
                      grab_frame_fn=lambda: b"photo", urlopen_fn=Mock(side_effect=AssertionError("HTTP forbidden")))
    bot.api_call = Mock(return_value={"ok": True})
    daemon = SupervisorDaemon(settings, journal, bot, checks)
    return journal, checks, bot, daemon


def feed(rig, state, now=1000, **report):
    _, checks, _, daemon = rig
    daemon._dispatch_events(checks.feed_report({"gcode_state": state, "gcode_file": "part.3mf", **report}, now))


@pytest.mark.parametrize("source,age,own", [("mcp", 90, True), ("supervisor", 1, True),
                                            ("mcp", 91, False), ("other", 1, False), ("mcp", -1, False)])
def test_pause_attribution(rig, source, age, own):
    journal, _, bot, _ = rig
    feed(rig, "RUNNING")
    journal.record_event("own_command", data={"command": "pause", "source": source},
                         ts=datetime.fromtimestamp(1001-age, timezone.utc).isoformat())
    feed(rig, "PAUSE", 1001, print_error=0x0300400C)
    event = next(e for e in journal.read_events() if e["kind"] == "state_transition")
    assert event["severity"] == ("info" if own else "alarm")
    assert event["message"].startswith("paused by us" if own else "Printer paused by itself")
    if own:
        bot.api_call.assert_not_called()
    else:
        photo = next(c for c in bot.api_call.call_args_list if c.args[0] == "sendPhoto")
        assert [b["text"] for b in photo.kwargs["params"]["reply_markup"]["inline_keyboard"][0]] == ["Статус", "Камера"]
        caption = photo.kwargs["params"]["caption"]
        assert "Принтер сам поставив друк на паузу" in caption and "• Друк скасовано." in caption
        assert "0300400C" in event["message"]
        # The code is explained once, in the pause message, not as a second alert.
        assert sum(c.args[0] == "sendPhoto" for c in bot.api_call.call_args_list) == 1


@pytest.mark.parametrize("enabled", [False, True])
def test_auto_pause_once_and_reset(rig, monkeypatch, enabled):
    import bambu_mcp.supervisor.daemon as mod
    journal, _, _, daemon = rig
    sender = Mock(return_value={})
    monkeypatch.setattr(mod, "send_command", sender)
    if enabled:
        monkeypatch.setenv("BAMBU_ALLOW_COMMANDS", "1")
    feed(rig, "RUNNING", layer_num=1)
    feed(rig, "RUNNING", 2000, layer_num=1)
    feed(rig, "RUNNING", 3000, layer_num=1)
    feed(rig, "PAUSE", 3001)
    feed(rig, "RUNNING", 3002)
    feed(rig, "RUNNING", 4003, layer_num=1)
    assert sender.call_count == int(enabled)
    if enabled:
        assert sender.call_args.args[1]["print"]["command"] == "pause"
        assert any(e["kind"] == "auto_pause" for e in journal.read_events(limit=0))
    else:
        assert any("commands disabled, not paused" in e["message"] for e in journal.read_events(limit=0))
    feed(rig, "FINISH", 4004)
    feed(rig, "RUNNING", 4005)
    feed(rig, "RUNNING", 5006, layer_num=1)
    assert sender.call_count == 2 * int(enabled)


@pytest.mark.parametrize("enabled,light", [(True, "off"), (False, "off"), (True, "on")])
def test_photo_light_order(rig, monkeypatch, enabled, light):
    import bambu_mcp.supervisor.telegram as mod
    journal, checks, bot, _ = rig
    checks.feed_report({"lights_report": [{"node": "chamber_light", "mode": light}]})
    calls = []
    monkeypatch.setattr(mod, "send_command", lambda s, p, **kw: calls.append(p["system"]["led_mode"]))
    monkeypatch.setattr(mod.time, "sleep", lambda seconds: calls.append(seconds))
    bot.grab_frame_fn = lambda: calls.append("photo") or b"photo"
    if enabled:
        monkeypatch.setenv("BAMBU_ALLOW_COMMANDS", "1")
    assert bot._capture_photo() == b"photo"
    assert calls == (["on", 2, "photo"] if enabled and light == "off" else ["photo"])
    assert len(journal.read_events()) == (1 if enabled and light == "off" else 0)


def test_finish_feedback_and_note(rig, monkeypatch):
    journal, _, bot, _ = rig
    journal.allow_chat(2)
    metadata = {"command": "start_print", "source": "mcp", "file": "part.3mf", "job_dir": "/job/one",
                "presets_used": {"process": "quality"}, "process_overrides": {"sparse_infill_density": "15%"}}
    journal.record_event("own_command", data=metadata)
    feed(rig, "RUNNING")
    feed(rig, "FINISH", 1001)
    photos = [c for c in bot.api_call.call_args_list if c.args[0] == "sendPhoto"]
    assert len(photos) == 2
    params = photos[0].kwargs["params"]
    assert params["caption"] == "Друк part.3mf завершено. Як результат?"
    rows = params["reply_markup"]["inline_keyboard"]
    assert [[b["text"] for b in row] for row in rows] == [["ok", "інше"], ["підтримки", "спагеті"], ["відклеїлось"]]
    buttons = [b for row in rows for b in row]
    # A later start of the same file must not steal this prompt's job linkage.
    journal.record_event("own_command", data={**metadata, "job_dir": "/job/two"})
    for message_id, answer in enumerate(FEEDBACK_ANSWERS, 1):
        button = next(b for b in buttons if b["text"] == answer)
        bot.process_update({"callback_query": {"id": "cb", "message": {"message_id": message_id, "chat": {"id": 1}, "caption": params["caption"]}, "data": button["callback_data"]}})
    bot.process_update({"message": {"chat": {"id": 1}, "text": "rough surface"}})
    entries = server.get_print_feedback()
    assert len(entries) == 6
    assert entries[-1]["data"]["note"] == "rough surface"
    for entry in entries:
        assert entry["data"]["job_dir"] == "/job/one"
        assert entry["data"]["presets_used"] == metadata["presets_used"]
    assert sum(c.args[0] == "answerCallbackQuery" for c in bot.api_call.call_args_list) == 5


def test_other_note_expiry_and_commands(rig, monkeypatch):
    import bambu_mcp.supervisor.telegram as mod
    journal, _, bot, _ = rig
    feed(rig, "RUNNING")
    feed(rig, "FINISH", 1001)
    params = next(c for c in bot.api_call.call_args_list if c.args[0] == "sendPhoto").kwargs["params"]
    button = params["reply_markup"]["inline_keyboard"][0][1]
    monkeypatch.setattr(mod.time, "time", lambda: 100)
    bot.process_update({"callback_query": {"id": "cb", "message": {"chat": {"id": 1}}, "data": button["callback_data"]}})
    bot.process_update({"message": {"chat": {"id": 1}, "text": "/status"}})
    assert 1 in bot._pending_notes
    monkeypatch.setattr(mod.time, "time", lambda: 1901)
    bot.process_update({"message": {"chat": {"id": 1}, "text": "too late"}})
    assert not any("note" in e["data"] for e in journal.read_events() if e["kind"] == "print_feedback")


@pytest.mark.parametrize("photo", [True, False])
@pytest.mark.parametrize("answer", [*FEEDBACK_ANSWERS, "Так", "Ні", "Стоп"])
def test_callback_edits_original_once(rig, photo, answer):
    journal, _, bot, _ = rig
    feedback = answer in FEEDBACK_ANSWERS
    if feedback:
        journal.record_event("feedback_prompt", data={"feedback_id": "prompt", "chats": [1]})
    message = {"message_id": 42, "chat": {"id": 1},
               ("caption" if photo else "text"): "Original message"}
    callback = {"id": "cb1", "message": message,
                "data": f"feedback:prompt:{answer}" if feedback else f"reply:{answer}"}
    bot.process_update({"callback_query": callback})
    edits = [c for c in bot.api_call.call_args_list if c.args[0].startswith("editMessage")]
    assert [c.args[0] for c in edits] == ["editMessageReplyMarkup", "editMessageCaption" if photo else "editMessageText"]
    assert edits[0].kwargs["params"] == {"chat_id": 1, "message_id": 42, "reply_markup": {"inline_keyboard": []}}
    assert edits[1].kwargs["params"] == {"chat_id": 1, "message_id": 42,
                                           ("caption" if photo else "text"): f"Original message\n✓ {answer}"}
    # Journal-backed deduplication must also survive a bot restart and a different choice.
    restarted = TelegramBot("fake-token", journal, urlopen_fn=Mock(side_effect=AssertionError("HTTP forbidden")))
    restarted.api_call = Mock(return_value={"ok": True})
    restarted.process_update({"callback_query": {**callback, "id": "cb2", "data": "reply:Ні"}})
    assert [c.args[0] for c in restarted.api_call.call_args_list] == ["answerCallbackQuery"]
    entries = [e for e in journal.read_events() if e["kind"] in ("print_feedback", "human_reply")]
    assert len(entries) == 1
    assert entries[0]["data"]["answer" if feedback else "choice"] == answer
    # Telegram message IDs are scoped to a chat.
    journal.allow_chat(2)
    bot.process_update({"callback_query": {"id": "cb3", "message": {**message, "chat": {"id": 2}}, "data": "reply:Так"}})
    assert len([e for e in journal.read_events() if e["kind"] in ("print_feedback", "human_reply")]) == 2


@pytest.mark.parametrize("trigger", ["hms", "temperature", "cancel"])
def test_auto_pause_code_checks(rig, monkeypatch, trigger):
    import bambu_mcp.supervisor.daemon as mod
    journal, _, _, _ = rig
    monkeypatch.setenv("BAMBU_ALLOW_COMMANDS", "1")
    sender = Mock(return_value={})
    monkeypatch.setattr(mod, "send_command", sender)
    feed(rig, "RUNNING")
    if trigger == "hms":
        feed(rig, "RUNNING", 1001, hms=[{"attr": 0x03000100, "code": 0x00010007}])
    elif trigger == "cancel":
        feed(rig, "RUNNING", 1001, hms=[{"attr": 0, "code": 0x0300400C}])
    else:
        feed(rig, "RUNNING", 1001, nozzle_temper=180, nozzle_target_temper=220)
        feed(rig, "RUNNING", 1182)
    assert sender.call_count == (0 if trigger == "cancel" else 1)
    if trigger != "cancel":
        assert sender.call_args.args[1]["print"]["command"] == "pause"
        assert any(e["kind"] == "auto_pause" for e in journal.read_events())


@pytest.mark.parametrize("level,name,severity", [
    (1, "fatal", "alarm"), (2, "serious", "alarm"), (3, "common", "warn"),
    (4, "info", "info"), (0, "unknown", "warn"), (5, "unknown", "warn"),
    (65535, "unknown", "warn"),
])
def test_hms_levels(rig, monkeypatch, level, name, severity):
    import bambu_mcp.supervisor.daemon as mod
    journal, _, bot, _ = rig
    monkeypatch.setenv("BAMBU_ALLOW_COMMANDS", "1")
    sender = Mock(return_value={})
    monkeypatch.setattr(mod, "send_command", sender)
    feed(rig, "RUNNING")
    feed(rig, "RUNNING", 1001, hms=[{"attr": 0x03000100, "code": (level << 16) | 7}])
    event = next(e for e in journal.read_events() if e["kind"] == "hms_code")
    assert event["severity"] == severity
    assert event["data"]["level_name"] == name
    assert f"[{name}]" in event["message"]
    assert sender.call_count == int(severity == "alarm")
    photos = [c for c in bot.api_call.call_args_list if c.args[0] == "sendPhoto"]
    assert len(photos) == int(severity != "info")
    if photos:
        params = photos[0].kwargs["params"]
        assert params["reply_markup"]["inline_keyboard"][0][0]["text"] == "Статус"
        # Unknown code: point to Bambu's help page instead of a bare hex code.
        assert "https://e.bambulab.com/index.php?e=03000100" in params["caption"]


@pytest.mark.parametrize("code,severity", [(0, None), (0x0300400C, "info"), (0x05008001, "alarm")])
def test_print_error_never_auto_pauses(rig, monkeypatch, code, severity):
    import bambu_mcp.supervisor.daemon as mod
    journal, _, _, _ = rig
    monkeypatch.setenv("BAMBU_ALLOW_COMMANDS", "1")
    sender = Mock()
    monkeypatch.setattr(mod, "send_command", sender)
    feed(rig, "RUNNING", print_error=code)
    errors = [e for e in journal.read_events() if e["kind"] == "print_error"]
    assert [e["severity"] for e in errors] == ([severity] if severity else [])
    sender.assert_not_called()


def test_failed_auto_pause_is_not_retried(rig, monkeypatch):
    import bambu_mcp.supervisor.daemon as mod
    journal, _, _, _ = rig
    monkeypatch.setenv("BAMBU_ALLOW_COMMANDS", "1")
    sender = Mock(side_effect=RuntimeError("fake-secret send failure"))
    monkeypatch.setattr(mod, "send_command", sender)
    feed(rig, "RUNNING", layer_num=1)
    feed(rig, "RUNNING", 2000)
    feed(rig, "RUNNING", 3000)
    assert sender.call_count == 1
    entries = journal.read_events()
    assert not any(e["kind"] == "own_command" for e in entries)
    assert "fake-secret" not in str(entries)


def test_auto_pause_limit_survives_restart(rig, monkeypatch):
    import bambu_mcp.supervisor.daemon as mod
    journal, checks, bot, daemon = rig
    monkeypatch.setenv("BAMBU_ALLOW_COMMANDS", "1")
    sender = Mock(return_value={})
    monkeypatch.setattr(mod, "send_command", sender)
    feed(rig, "RUNNING", layer_num=1)
    feed(rig, "RUNNING", 2000)
    restarted = SupervisorDaemon(daemon.settings, journal, bot, checks)
    restarted._dispatch_events(checks.feed_report({"gcode_state": "RUNNING"}, 3000))
    assert sender.call_count == 1


def test_short_jobs_each_receive_feedback(rig):
    _, _, bot, _ = rig
    feed(rig, "RUNNING")
    feed(rig, "FINISH", 1001)
    feed(rig, "RUNNING", 1002)
    feed(rig, "FINISH", 1003)
    assert sum(c.args[0] == "sendPhoto" for c in bot.api_call.call_args_list) == 2


def test_feedback_links_reported_subtask(rig):
    journal, _, _, _ = rig
    journal.record_event("own_command", data={"command": "start_print", "source": "mcp",
                         "file": "part.gcode.3mf", "subtask_name": "part", "job_dir": "/job"})
    feed(rig, "RUNNING", subtask_name="part")
    feed(rig, "FINISH", 1001)
    prompt = next(e for e in journal.read_events() if e["kind"] == "feedback_prompt")
    assert prompt["data"]["job_dir"] == "/job"
    assert prompt["data"]["file"] == "part.gcode.3mf"


def test_mcp_failed_send_has_no_marker(tmp_path, monkeypatch):
    monkeypatch.setenv("BAMBU_ALLOW_COMMANDS", "1")
    monkeypatch.setattr(server, "resolve_printer_settings", lambda: PrinterSettings(ip="fake", serial="serial", access_code="code"))
    monkeypatch.setattr(server, "read_report", lambda *a, **kw: {"gcode_state": "RUNNING"})
    monkeypatch.setattr(server, "send_command", Mock(side_effect=RuntimeError("fake failure")))
    assert server.pause_print()["sent"] is False
    assert Journal(tmp_path / "supervisor").read_events() == []


@pytest.mark.parametrize("tool,args,state,command", [
    ("pause_print", (), "RUNNING", "pause"), ("resume_print", (), "PAUSE", "resume"),
    ("stop_print", (), "RUNNING", "stop"), ("skip_objects", ([1],), "RUNNING", "skip_objects"),
    ("set_print_speed", ("silent",), "RUNNING", "print_speed"),
    ("set_chamber_light", (True,), "IDLE", "chamber_light"),
    ("set_ai_detector", ("spaghetti_detector", True, "high"), "IDLE", "set_ai_detector"),
])
def test_mcp_command_marker(tmp_path, monkeypatch, tool, args, state, command):
    monkeypatch.setenv("BAMBU_ALLOW_COMMANDS", "1")
    monkeypatch.setattr(server, "resolve_printer_settings", lambda: PrinterSettings(ip="fake", serial="serial", access_code="code"))
    monkeypatch.setattr(server, "read_report", lambda *a, **kw: {"gcode_state": state})
    monkeypatch.setattr(server, "send_command", lambda *a, **kw: {})
    assert getattr(server, tool)(*args)["sent"] is True
    event = Journal(tmp_path / "supervisor").read_events()[-1]
    assert event["kind"] == "own_command"
    assert event["data"]["command"] == command
    assert event["data"]["source"] == "mcp"
