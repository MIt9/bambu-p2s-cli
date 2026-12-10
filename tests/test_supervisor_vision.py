"""Vision integration tests: subprocess, camera, MQTT and Telegram are all fake."""

import json
import subprocess
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from bambu_mcp import server
from bambu_mcp.printer.client import PrinterSettings
from bambu_mcp.supervisor import daemon as mod
from bambu_mcp.supervisor import vision
from bambu_mcp.supervisor.checks import SupervisorChecks
from bambu_mcp.supervisor.journal import Journal
from bambu_mcp.supervisor.telegram import TelegramBot


@pytest.fixture
def rig(tmp_path, monkeypatch):
    monkeypatch.setenv("BAMBU_ALLOW_COMMANDS", "1")
    monkeypatch.delenv("BAMBU_VISION_INTERVAL_MIN", raising=False)
    monkeypatch.delenv("BAMBU_VISION_MIN_CONFIDENCE", raising=False)
    now = [1000.0]
    checks = SupervisorChecks(clock=lambda: now[0])
    checks.feed_report({"gcode_state": "RUNNING", "gcode_file": "part.3mf", "layer_num": 2,
                        "total_layer_num": 20, "mc_percent": 10})
    journal = Journal(tmp_path / "supervisor")
    journal.bind_first_owner(1)
    journal.record_event("own_command", data={"command": "start_print", "file": "part.3mf", "job_dir": "/fake/job"})
    settings = PrinterSettings(ip="fake", serial="fake-serial", access_code="fake-secret")
    bot = TelegramBot("fake-token", journal, settings, lambda: checks.last_status,
                      grab_frame_fn=lambda: b"jpg", urlopen_fn=Mock(side_effect=AssertionError("No network")))
    bot.api_call = Mock(return_value={"ok": True})
    daemon = mod.SupervisorDaemon(settings, journal, bot, checks)
    bot.approval_fn = daemon._approve_vision
    sender = Mock(return_value={})
    monkeypatch.setattr(mod, "send_command", sender)
    monkeypatch.setattr(mod, "create_mqtt_client", Mock(side_effect=AssertionError("No MQTT")))
    monkeypatch.setattr(server, "get_plate_preview", Mock(return_value=SimpleNamespace(data=b"png")))
    monkeypatch.setattr(server, "list_print_objects", Mock(return_value={"objects": [{"id": 7, "name": "cube"}]}))
    answers = {"haiku": {"verdict": "suspicious", "confidence": 0.8, "reason": "loose print"},
               "opus": {"action": "resume", "object_ids": [], "confidence": 0.9, "reason": "safe"}}
    def run(argv, **kwargs):
        model = argv[argv.index("--model") + 1]
        return SimpleNamespace(stdout=json.dumps({"is_error": False, "structured_output": answers[model]}))
    runner = Mock(side_effect=run)
    monkeypatch.setattr(vision.subprocess, "run", runner)
    return daemon, checks, journal, bot, now, sender, runner, answers


def check(rig):
    daemon = rig[0]
    assert daemon._vision_lock.acquire(False)
    daemon._vision_worker()


def approve(rig, choice="Так"):
    daemon, _, _, bot, *_ = rig
    key = next(iter(daemon._recommendations))
    bot.process_update({"callback_query": {"id": "callback", "from": {"id": 1},
        "message": {"chat": {"id": 1}, "message_id": 42}, "data": f"vision:{key}:{choice}"}})
    return key


@pytest.mark.parametrize("verdict", ["ok", "no_print"])
def test_ok_no_action(rig, verdict):
    rig[-1]["haiku"]["verdict"] = verdict
    check(rig)
    rig[5].assert_not_called()
    assert rig[6].call_count == 1
    assert rig[2].read_events()[-1]["severity"] == "info"


def test_pause_once_opus_limit_and_restart(rig):
    for _ in range(5):
        check(rig)
    assert rig[5].call_count == 1
    assert [c.args[0][c.args[0].index("--model") + 1] for c in rig[6].call_args_list].count("opus") == 3
    daemon, checks, journal, bot, *_ = rig
    restarted = mod.SupervisorDaemon(daemon.settings, journal, bot, checks)
    restarted._check_vision()
    assert rig[5].call_count == 1
    assert rig[6].call_count == 9  # five Haiku, three Opus, one Haiku after restart


def test_below_threshold(rig):
    rig[-1]["haiku"]["confidence"] = 0.59
    check(rig)
    rig[5].assert_not_called()
    assert rig[6].call_count == 1
    assert rig[2].read_events()[-1]["kind"] == "vision_check"


@pytest.mark.parametrize("failure", [subprocess.TimeoutExpired("fake", 90), ValueError("bad JSON"),
                                      SimpleNamespace(stdout="not json"),
                                      SimpleNamespace(stdout='{"is_error":true}'),
                                      SimpleNamespace(stdout='{"structured_output":{}}')])
def test_errors_journal_only(rig, failure):
    if isinstance(failure, Exception):
        rig[6].side_effect = failure
    else:
        rig[6].side_effect = None
        rig[6].return_value = failure
    check(rig)
    assert rig[2].read_events()[-1]["kind"] == "vision_error"
    assert rig[2].read_events()[-1]["severity"] == "warn"
    rig[5].assert_not_called()
    rig[3].api_call.assert_not_called()


def test_argv_context_and_timeouts(rig, monkeypatch):
    monkeypatch.setenv("BAMBU_CLAUDE_BIN", "/fake/claude")
    check(rig)
    server.get_plate_preview.assert_called_once_with("/fake/job", plate=1, view="plate")
    assert rig[6].call_count == 2
    for call, timeout in zip(rig[6].call_args_list, (90, 240)):
        argv = call.args[0]
        assert argv[0] == "/fake/claude"
        assert "--no-session-persistence" in argv
        assert argv[argv.index("--allowedTools") + 1] == "Read"
        assert json.loads(argv[argv.index("--json-schema") + 1])["type"] == "object"
        assert call.kwargs["shell"] is False
        assert call.kwargs["timeout"] == timeout
        assert "Read /" in argv[2] and "preview.png" in argv[2]
        assert "layer 2/20" in argv[2] and "10%" in argv[2]
        assert mod.RULES in argv[2]
    assert '"name": "cube"' in rig[6].call_args.args[0][2]
    assert "Recent events:" in rig[6].call_args.args[0][2]


@pytest.mark.parametrize("action", ["resume", "skip_objects", "stop", "wait_human"])
def test_approval_executes_real_builders(rig, action):
    rig[-1]["opus"].update(action=action, object_ids=[7] if action == "skip_objects" else [])
    check(rig)
    assert rig[5].call_count == 1  # pause only, before approval
    rig[1].feed_report({"gcode_state": "PAUSE"})
    key = approve(rig)
    assert rig[5].call_count == (1 if action == "wait_human" else 2)
    if action != "wait_human":
        payload = rig[5].call_args.args[1]["print"]
        assert payload["command"] == action
        if action == "skip_objects":
            assert payload["obj_list"] == [7]
        assert rig[2].read_events()[-2]["data"]["source"] == "telegram_approved"
    rig[0]._approve_vision(key, "Так")
    assert rig[5].call_count == (1 if action == "wait_human" else 2)


@pytest.mark.parametrize("guard", ["disabled", "running", "stale", "future", "new_job", "unauthorized"])
def test_approval_guards(rig, monkeypatch, guard):
    check(rig)
    if guard != "running":
        rig[1].feed_report({"gcode_state": "PAUSE"})
    if guard == "disabled":
        monkeypatch.delenv("BAMBU_ALLOW_COMMANDS")
    if guard == "stale":
        rig[4][0] += 1801
    if guard == "future":
        rig[4][0] -= 1
    if guard == "new_job":
        rig[2].record_event("own_command", data={"command": "start_print", "file": "part.3mf"})
    if guard == "unauthorized":
        rig[2].revoke_chat(1)
    approve(rig)
    assert rig[5].call_count == 1


@pytest.mark.parametrize("choice,extra", [("Ні", 0), ("Стоп", 1)])
def test_no_and_stop(rig, choice, extra):
    check(rig)
    rig[1].feed_report({"gcode_state": "PAUSE"})
    approve(rig, choice)
    assert rig[5].call_count == 1 + extra
    if extra:
        assert rig[5].call_args.args[1]["print"]["command"] == "stop"


def test_printer_pause_never_auto_resumes(rig):
    rig[1].feed_report({"gcode_state": "PAUSE"})
    check(rig)
    rig[5].assert_not_called()
    assert rig[6].call_count == 2


def test_interval_layer_and_single_flight(rig, monkeypatch):
    daemon, checks, _, _, now, _, runner, _ = rig
    daemon._vision_active = True
    threads = []
    monkeypatch.setattr(mod.threading, "Thread", lambda **kw: SimpleNamespace(start=lambda: threads.append(kw["target"])))
    checks.feed_report({"layer_num": 1})
    daemon._request_vision()
    assert not threads
    checks.feed_report({"layer_num": 2})
    daemon._request_vision()
    daemon._request_vision(immediate=True)
    assert len(threads) == 1
    threads.pop()()
    daemon._request_vision()
    assert not threads
    now[0] += 600
    daemon._request_vision()
    assert len(threads) == 1
    threads.pop()()
    daemon._request_vision(immediate=True)
    assert len(threads) == 1
    threads.pop()()
    checks.feed_report({"gcode_state": "PAUSE"})
    now[0] += 600
    daemon._request_vision()
    assert not threads
    assert runner.call_count == 6


def test_warn_triggers_immediately(rig, monkeypatch):
    request = Mock()
    monkeypatch.setattr(rig[0], "_request_vision", request)
    rig[0]._dispatch_events([{"severity": "warn", "kind": "test", "message": "warn", "data": {}}])
    request.assert_called_once_with(immediate=True)


def test_missing_preview_and_objects(rig, monkeypatch):
    monkeypatch.setattr(server, "get_plate_preview", Mock(side_effect=FileNotFoundError))
    monkeypatch.setattr(server, "list_print_objects", Mock(side_effect=FileNotFoundError))
    check(rig)
    assert "No preview available" in rig[6].call_args.args[0][2]
    assert rig[0]._recommendations


def test_invalid_skip_refused(rig):
    rig[-1]["opus"].update(action="skip_objects", object_ids=[999])
    check(rig)
    assert not rig[0]._recommendations
    assert rig[2].read_events()[-1]["kind"] == "vision_error"


def test_load_calibration_skill():
    skill = vision.load_calibration_skill()
    assert "bambu-photo-calibration" in skill
    assert "Diagnostic Decision Tree" in skill
    assert "Safety Boundaries" in skill


def test_evaluate_calibration_with_skill(tmp_path, monkeypatch):
    frame = tmp_path / "test.jpg"
    frame.write_bytes(b"fake-image")
    fake_res = {
        "verdict": "needs_adjustment",
        "confidence": 0.95,
        "reason": "Переекструзія на верхньому шарі",
        "flow_ratio_delta": -0.03,
        "k_factor": 0.025,
        "bed_temperature_delta": 5.0,
        "overhang_fan_speed_delta": 0.0,
        "bridge_speed_delta": 0.0,
        "nozzle_temperature_delta": 0.0,
    }
    captured_argv = []

    def mock_run(argv, **kwargs):
        captured_argv.extend(argv)
        return SimpleNamespace(stdout=json.dumps({"is_error": False, "structured_output": fake_res}))

    monkeypatch.setattr(vision.subprocess, "run", mock_run)
    res = vision.evaluate_calibration(frame, prompt_context="Filament: Bambu PETG")
    assert res == fake_res
    prompt_str = captured_argv[captured_argv.index("-p") + 1]
    assert "bambu-photo-calibration" in prompt_str
    assert "Bambu PETG" in prompt_str


def test_evaluate_calibration_multi_frame(tmp_path, monkeypatch):
    """Verify multi-photo prompt formatting and unique --add-dir directories."""
    dir1 = tmp_path / "angle_top"
    dir2 = tmp_path / "angle_45"
    dir3 = tmp_path / "angle_bottom"
    dir1.mkdir()
    dir2.mkdir()
    dir3.mkdir()

    frame1 = dir1 / "top.jpg"
    frame2 = dir2 / "corner.jpg"
    frame3 = dir3 / "bottom.jpg"
    frame4_same_dir = dir1 / "top2.jpg"

    for f in (frame1, frame2, frame3, frame4_same_dir):
        f.write_bytes(b"data")

    fake_res = {
        "verdict": "ok",
        "confidence": 0.98,
        "reason": "Ідеальна екструзія та кути.",
        "flow_ratio_delta": 0.0,
        "k_factor": 0.020,
        "bed_temperature_delta": 0.0,
        "overhang_fan_speed_delta": 0.0,
        "bridge_speed_delta": 0.0,
        "nozzle_temperature_delta": -5.0,
    }
    captured_argv = []

    def mock_run(argv, **kwargs):
        captured_argv.extend(argv)
        return SimpleNamespace(stdout=json.dumps({"is_error": False, "structured_output": fake_res}))

    monkeypatch.setattr(vision.subprocess, "run", mock_run)

    # 1. Test 3 frames across 3 different dirs + 1 frame in same dir (dir1)
    frames = [frame1, frame2, frame3, frame4_same_dir]
    res = vision.evaluate_calibration(frames, prompt_context="Multi-angle test")
    assert res == fake_res

    prompt_str = captured_argv[captured_argv.index("-p") + 1]
    assert f"Read {frame1.resolve()}, {frame2.resolve()}, {frame3.resolve()}, {frame4_same_dir.resolve()}." in prompt_str
    assert "Photo 1 corresponds to top-down view (Flow ratio)" in prompt_str
    assert "Photo 2 corresponds to 45° corner/edge (K-factor / Pressure Advance)" in prompt_str
    assert "Photo 3 corresponds to bottom / plate interface (adhesion / bed temp)" in prompt_str
    assert "Synthesize observations across all photos into single optimal tuning deltas." in prompt_str
    assert "Multi-angle test" in prompt_str

    # Verify unique --add-dir entries: dir1, dir2, dir3 (no duplicates)
    add_dir_indices = [i for i, val in enumerate(captured_argv) if val == "--add-dir"]
    added_dirs = [captured_argv[i + 1] for i in add_dir_indices]
    assert len(added_dirs) == 3
    assert set(added_dirs) == {str(dir1.resolve()), str(dir2.resolve()), str(dir3.resolve())}


def test_evaluate_calibration_empty_raises():
    with pytest.raises(ValueError, match="At least one frame must be provided"):
        vision.evaluate_calibration([])


@pytest.mark.parametrize("field", ["overhang_fan_speed_delta", "bridge_speed_delta"])
@pytest.mark.parametrize("value", [True, "10", None, float("nan"), float("inf"), -float("inf")])
def test_evaluate_calibration_rejects_invalid_bridge_deltas(tmp_path, monkeypatch, field, value):
    result = {
        "verdict": "ok", "confidence": 0.95, "reason": "Clean bridges",
        "flow_ratio_delta": 0.0, "k_factor": 0.0, "bed_temperature_delta": 0.0,
        "nozzle_temperature_delta": 0.0, "overhang_fan_speed_delta": 0.0,
        "bridge_speed_delta": 0.0,
    }
    result[field] = value
    monkeypatch.setattr(vision.subprocess, "run", lambda *a, **kw: SimpleNamespace(
        stdout=json.dumps({"structured_output": result})))
    with pytest.raises(ValueError, match="Invalid calibration vision answer"):
        vision.evaluate_calibration(tmp_path / "bridge.jpg")

