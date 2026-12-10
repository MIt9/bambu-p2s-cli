"""AMS 2 Pro drying: report parsing, payload, Telegram card button and command."""

from bambu_mcp.printer.client import PrinterSettings
from bambu_mcp.printer.commands import build_ams_drying
from bambu_mcp.printer.report import parse_status
from bambu_mcp.supervisor import telegram as tg
from bambu_mcp.supervisor.journal import Journal


def _report(info: str = "10001003", dry_time: int = 0) -> dict:
    # Captured from a P2S with AMS 2 Pro (info low nibble 3 = N3F)
    return {
        "gcode_state": "IDLE",
        "ams": {"tray_now": "255", "ams": [{
            "id": "0", "info": info, "humidity_raw": "34", "temp": "30.1", "dry_time": dry_time,
            "dry_sf_reason": [],
            "tray": [{"id": "0", "tray_type": "PETG", "tray_sub_brands": "PETG Basic", "remain": 80},
                     {"id": "3", "tray_type": "PLA", "remain": 50}],
        }]},
    }


def test_drying_flow(tmp_path, monkeypatch):
    unit = parse_status(_report()).ams_units[0]
    assert (unit.type, unit.humidity_pct, unit.dry_status, unit.can_dry) == ("AMS 2 Pro", 34, "off", True)
    assert parse_status(_report(info="10001023", dry_time=125)).ams_units[0].dry_status == "drying"
    assert build_ams_drying(0)["print"]["mode"] == 0

    monkeypatch.setenv("BAMBU_ALLOW_COMMANDS", "1")
    journal = Journal(tmp_path / "sv")
    journal.bind_first_owner(111)
    bot = tg.TelegramBot("fake-bot-token", journal, printer_settings=PrinterSettings("1.2.3.4", "SER", "code"))
    state = {"report": _report()}
    bot.status_fn = lambda: parse_status(state["report"])
    sent: list[dict] = []
    monkeypatch.setattr(tg, "send_command", lambda s, p, timeout: (sent.append(p), {"ack": {"result": "success"}})[1])
    messages: list[str] = []
    bot.send_message = lambda chat, text, reply_markup=None: (messages.append(text), {"ok": True})[1]
    bot.edit_message_text = lambda *a, **k: {"ok": True}
    bot.answer_callback_query = lambda *a, **k: None

    text, markup = bot._build_ams_card()
    assert "AMS 2 Pro A · вологість 34% · 30°C" in text
    buttons = [b for row in markup["inline_keyboard"] for b in row]
    dry = [b for b in buttons if b["callback_data"].startswith("ams:dry:")]
    assert dry == [{"text": "💨 Сушити PLA 45°C · 12 год", "callback_data": "ams:dry:0:start:PLA"}]  # coolest wins

    bot._handle_ams_callback(111, 10, "q", "ams:dry:0:start:PLA")
    p = sent[-1]["print"]
    assert (p["command"], p["ams_id"], p["mode"], p["temp"], p["duration"], p["cooling_temp"]) == (
        "ams_filament_drying", 0, 1, 45, 12, 50)
    assert messages[-1].startswith("💨 Сушка PLA")

    state["report"] = _report(info="10001023", dry_time=125)
    text, markup = bot._build_ams_card()
    assert "💨 сушка, лишилось 2 год 5 хв" in text
    assert any(b["callback_data"] == "ams:dry:0:stop" for row in markup["inline_keyboard"] for b in row)

    # After drying the AMS reports trays without tray_type: offer a manual choice
    report = _report()
    report["ams"]["ams"][0]["tray"] = [{"id": "0", "state": 10}, {"id": "3", "state": 10}]
    state["report"] = report
    _, markup = bot._build_ams_card()
    assert [b["callback_data"] for row in markup["inline_keyboard"] for b in row if b["callback_data"].startswith("ams:dry:")] == [
        "ams:dry:0:start:PETG", "ams:dry:0:start:PLA"]
    bot._handle_ams_callback(111, 10, "q", "ams:dry:0:start:PETG")
    assert (sent[-1]["print"]["temp"], sent[-1]["print"]["cooling_temp"]) == (65, 60)

    state["report"] = {**_report(), "gcode_state": "RUNNING"}
    bot._handle_ams_callback(111, 10, "q", "ams:dry:0:start:PETG")
    assert messages[-1] == "Під час друку сушку не запускаю."
    assert len(sent) == 2
