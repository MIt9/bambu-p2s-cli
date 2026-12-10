"""Tests for supervisor milestone photo alerts (layer 1, 50% progress, and finish)."""

from __future__ import annotations

from unittest.mock import Mock
import pytest

from bambu_mcp.printer.client import PrinterSettings
from bambu_mcp.supervisor.checks import SupervisorChecks
from bambu_mcp.supervisor.daemon import (
    SupervisorDaemon,
    MILESTONE_LAYER_1,
    MILESTONE_PROGRESS_50,
    MILESTONE_FINISH,
    MILESTONE_CAPTIONS,
)
from bambu_mcp.supervisor.journal import Journal
from bambu_mcp.supervisor.telegram import TelegramBot


@pytest.fixture
def rig(tmp_path, monkeypatch):
    monkeypatch.delenv("BAMBU_ALLOW_COMMANDS", raising=False)
    journal = Journal(tmp_path / "supervisor")
    journal.bind_first_owner(100)
    settings = PrinterSettings(ip="fake", serial="fake-serial", access_code="fake-secret")
    checks = SupervisorChecks(clock=lambda: 1000.0)
    bot = TelegramBot(
        "fake-token",
        journal,
        settings,
        lambda: checks.last_status,
        grab_frame_fn=lambda: b"fake-frame-bytes",
        urlopen_fn=Mock(side_effect=AssertionError("HTTP forbidden")),
    )
    bot.api_call = Mock(return_value={"ok": True})
    daemon = SupervisorDaemon(settings, journal, bot, checks)
    return journal, checks, bot, daemon


def test_milestone_layer_1_transition_1_to_2(rig):
    """Verify photo sent on layer 1 completion (transition layer 1 -> 2)."""
    journal, checks, bot, daemon = rig

    # 1. Start on layer 1 -> no milestone yet
    daemon.feed_report({
        "gcode_state": "RUNNING",
        "gcode_file": "bracket.3mf",
        "layer_num": 1,
        "total_layer_num": 100,
        "mc_percent": 1,
    })
    photos = [c for c in bot.api_call.call_args_list if c.args[0] == "sendPhoto"]
    assert len(photos) == 0
    assert MILESTONE_LAYER_1 not in daemon._sent_milestones

    # 2. Advance to layer 2 -> layer 1 milestone must trigger
    daemon.feed_report({
        "gcode_state": "RUNNING",
        "gcode_file": "bracket.3mf",
        "layer_num": 2,
        "total_layer_num": 100,
        "mc_percent": 2,
    })
    photos = [c for c in bot.api_call.call_args_list if c.args[0] == "sendPhoto"]
    assert len(photos) == 1
    assert photos[0].kwargs["params"]["caption"] == MILESTONE_CAPTIONS[MILESTONE_LAYER_1]
    assert MILESTONE_LAYER_1 in daemon._sent_milestones


def test_milestone_50_percent_by_layer_and_by_percent(rig):
    """Verify 50% milestone triggers on layer >= total // 2 or mc_percent >= 50."""
    journal, checks, bot, daemon = rig

    # Case A: By layer count (layer 50 of 100, mc_percent 48)
    daemon.feed_report({
        "gcode_state": "RUNNING",
        "gcode_file": "bracket.3mf",
        "layer_num": 50,
        "total_layer_num": 100,
        "mc_percent": 48,
    })
    photos = [c for c in bot.api_call.call_args_list if c.args[0] == "sendPhoto"]
    # Both layer_1 (since layer 50 >= 2) and progress_50 trigger
    captions = [p.kwargs["params"]["caption"] for p in photos]
    assert MILESTONE_CAPTIONS[MILESTONE_PROGRESS_50] in captions
    assert MILESTONE_PROGRESS_50 in daemon._sent_milestones


def test_milestone_50_percent_by_mc_percent(rig):
    """Verify 50% milestone triggers when mc_percent reaches 50 without total_layer_num."""
    journal, checks, bot, daemon = rig

    daemon.feed_report({
        "gcode_state": "RUNNING",
        "gcode_file": "bracket.3mf",
        "layer_num": 1,
        "mc_percent": 50,
    })
    photos = [c for c in bot.api_call.call_args_list if c.args[0] == "sendPhoto"]
    assert len(photos) == 1
    assert photos[0].kwargs["params"]["caption"] == MILESTONE_CAPTIONS[MILESTONE_PROGRESS_50]
    assert MILESTONE_PROGRESS_50 in daemon._sent_milestones


def test_milestone_finish(rig):
    """Verify finish milestone sends final photo on transition to FINISH."""
    journal, checks, bot, daemon = rig

    daemon.feed_report({
        "gcode_state": "RUNNING",
        "gcode_file": "bracket.3mf",
        "layer_num": 100,
        "total_layer_num": 100,
        "mc_percent": 99,
    })
    bot.api_call.reset_mock()

    daemon.feed_report({
        "gcode_state": "FINISH",
        "gcode_file": "bracket.3mf",
    })
    photos = [c for c in bot.api_call.call_args_list if c.args[0] == "sendPhoto"]
    captions = [p.kwargs["params"]["caption"] for p in photos]
    assert MILESTONE_CAPTIONS[MILESTONE_FINISH] in captions
    assert MILESTONE_FINISH in daemon._sent_milestones


def test_milestones_sent_only_once_per_print(rig):
    """Verify each milestone photo is sent at most once during a print job."""
    journal, checks, bot, daemon = rig

    # Feed layer 2 multiple times
    for _ in range(5):
        daemon.feed_report({
            "gcode_state": "RUNNING",
            "gcode_file": "bracket.3mf",
            "layer_num": 2,
            "total_layer_num": 100,
            "mc_percent": 2,
        })
    photos = [c for c in bot.api_call.call_args_list if c.args[0] == "sendPhoto"]
    layer_1_photos = [p for p in photos if p.kwargs["params"]["caption"] == MILESTONE_CAPTIONS[MILESTONE_LAYER_1]]
    assert len(layer_1_photos) == 1

    # Feed 50% multiple times
    for _ in range(5):
        daemon.feed_report({
            "gcode_state": "RUNNING",
            "gcode_file": "bracket.3mf",
            "layer_num": 50,
            "total_layer_num": 100,
            "mc_percent": 50,
        })
    photos = [c for c in bot.api_call.call_args_list if c.args[0] == "sendPhoto"]
    p50_photos = [p for p in photos if p.kwargs["params"]["caption"] == MILESTONE_CAPTIONS[MILESTONE_PROGRESS_50]]
    assert len(p50_photos) == 1

    # Feed FINISH multiple times
    for _ in range(5):
        daemon.feed_report({
            "gcode_state": "FINISH",
            "gcode_file": "bracket.3mf",
        })
    photos = [c for c in bot.api_call.call_args_list if c.args[0] == "sendPhoto"]
    finish_photos = [p for p in photos if p.kwargs["params"]["caption"] == MILESTONE_CAPTIONS[MILESTONE_FINISH]]
    assert len(finish_photos) == 1


def test_milestones_reset_on_idle_and_new_job(rig):
    """Verify sent milestones reset when job transitions to IDLE or a new job starts."""
    journal, checks, bot, daemon = rig

    # Print job 1 to finish
    daemon.feed_report({"gcode_state": "RUNNING", "gcode_file": "job1.3mf", "layer_num": 2})
    assert MILESTONE_LAYER_1 in daemon._sent_milestones
    daemon.feed_report({"gcode_state": "FINISH", "gcode_file": "job1.3mf"})
    assert MILESTONE_FINISH in daemon._sent_milestones

    # Transition to IDLE -> state reset
    daemon.feed_report({"gcode_state": "IDLE"})
    assert len(daemon._sent_milestones) == 0

    # Job 2 starts -> can send layer_1 again
    bot.api_call.reset_mock()
    daemon.feed_report({"gcode_state": "PREPARE", "gcode_file": "job2.3mf"})
    daemon.feed_report({"gcode_state": "RUNNING", "layer_num": 1, "mc_percent": 0})
    daemon.feed_report({"layer_num": 2})
    photos = [c for c in bot.api_call.call_args_list if c.args[0] == "sendPhoto"]
    assert len(photos) == 1
    assert photos[0].kwargs["params"]["caption"] == MILESTONE_CAPTIONS[MILESTONE_LAYER_1]


def test_new_job_ignores_previous_job_progress_in_first_pushes(rig):
    """P2S keeps the old job's layer_num/mc_percent in the first pushes of a new job."""
    journal, checks, bot, daemon = rig
    daemon.feed_report({"gcode_state": "FINISH", "subtask_name": "drawer_case", "layer_num": 217,
                        "total_layer_num": 217, "mc_percent": 100})
    bot.api_call.reset_mock()
    daemon.feed_report({"gcode_state": "PREPARE", "subtask_name": "drawer", "layer_num": 217,
                        "total_layer_num": 217, "mc_percent": 100})
    daemon.feed_report({"gcode_state": "RUNNING", "layer_num": 217, "mc_percent": 100})
    assert not [c for c in bot.api_call.call_args_list if c.args[0] == "sendPhoto"]
    daemon.feed_report({"layer_num": 0, "total_layer_num": 204, "mc_percent": 0})
    daemon.feed_report({"layer_num": 2, "mc_percent": 1})
    captions = [c.kwargs["params"]["caption"] for c in bot.api_call.call_args_list if c.args[0] == "sendPhoto"]
    assert captions == [MILESTONE_CAPTIONS[MILESTONE_LAYER_1]]


def test_milestones_reset_when_job_file_changes(rig):
    """Verify changing print file without idle also clears milestone state."""
    journal, checks, bot, daemon = rig

    daemon.feed_report({"gcode_state": "RUNNING", "gcode_file": "job1.3mf", "layer_num": 2})
    assert MILESTONE_LAYER_1 in daemon._sent_milestones

    # Switch to job2
    bot.api_call.reset_mock()
    daemon.feed_report({"gcode_state": "RUNNING", "gcode_file": "job2.3mf", "layer_num": 2})
    photos = [c for c in bot.api_call.call_args_list if c.args[0] == "sendPhoto"]
    assert len(photos) == 1
    assert photos[0].kwargs["params"]["caption"] == MILESTONE_CAPTIONS[MILESTONE_LAYER_1]


def test_camera_failure_records_warning_without_blocking(rig):
    """Verify camera failure records warning in journal and does not raise exception."""
    journal, checks, bot, daemon = rig
    bot.grab_frame_fn = lambda: None  # Camera unresponsive / None frame

    # Should not raise exception
    daemon.feed_report({
        "gcode_state": "RUNNING",
        "gcode_file": "bracket.3mf",
        "layer_num": 2,
    })

    # No photo sent
    photos = [c for c in bot.api_call.call_args_list if c.args[0] == "sendPhoto"]
    assert len(photos) == 0

    # Warning event recorded in journal
    events = journal.read_events()
    warning_events = [e for e in events if e.get("kind") == "camera_warning"]
    assert len(warning_events) >= 1
    assert warning_events[0]["severity"] == "warn"


def test_multiple_allowed_chats_receive_milestones(rig):
    """Verify milestone photos are delivered to all authorized chats."""
    journal, checks, bot, daemon = rig
    journal.allow_chat(200)

    daemon.feed_report({
        "gcode_state": "RUNNING",
        "gcode_file": "bracket.3mf",
        "layer_num": 2,
    })

    photos = [c for c in bot.api_call.call_args_list if c.args[0] == "sendPhoto"]
    assert len(photos) == 2  # chat 100 and chat 200
    chat_ids = {p.kwargs["params"]["chat_id"] for p in photos}
    assert chat_ids == {100, 200}


def test_milestone_finish_not_sent_if_job_never_ran(rig):
    """Verify finish milestone is NOT sent if printer was never in RUNNING state."""
    journal, checks, bot, daemon = rig

    # Feed stale FINISH state right after startup
    daemon.feed_report({
        "gcode_state": "FINISH",
        "gcode_file": "old_print.3mf",
    })
    photos = [c for c in bot.api_call.call_args_list if c.args[0] == "sendPhoto"]
    assert len(photos) == 0
    assert MILESTONE_FINISH not in daemon._sent_milestones
    assert daemon._job_has_run is False


def test_milestone_finish_not_sent_on_new_job_start_during_stale_finish(rig):
    """Verify starting a new print when printer still reports FINISH does not send milestone."""
    journal, checks, bot, daemon = rig

    # 1. Stale FINISH
    daemon.feed_report({
        "gcode_state": "FINISH",
        "gcode_file": "old_print.3mf",
    })
    assert len([c for c in bot.api_call.call_args_list if c.args[0] == "sendPhoto"]) == 0

    # 2. User starts new print: file changes to new draft, but printer state still FINISH for several seconds
    daemon.feed_report({
        "gcode_state": "FINISH",
        "gcode_file": "telegram-1d5cd7b54960",
    })
    assert len([c for c in bot.api_call.call_args_list if c.args[0] == "sendPhoto"]) == 0
    assert MILESTONE_FINISH not in daemon._sent_milestones
    assert daemon._job_has_run is False

    # 3. Printer finally begins printing (RUNNING)
    daemon.feed_report({
        "gcode_state": "RUNNING",
        "gcode_file": "telegram-1d5cd7b54960",
        "layer_num": 1,
        "total_layer_num": 50,
    })
    assert daemon._job_has_run is True

    # 4. Printer finishes the print
    bot.api_call.reset_mock()
    daemon.feed_report({
        "gcode_state": "FINISH",
        "gcode_file": "telegram-1d5cd7b54960",
        "layer_num": 50,
        "total_layer_num": 50,
    })
    finish_photos = [
        c for c in bot.api_call.call_args_list
        if c.args[0] == "sendPhoto" and c.kwargs["params"].get("caption") == MILESTONE_CAPTIONS[MILESTONE_FINISH]
    ]
    assert len(finish_photos) == 1
    assert MILESTONE_FINISH in daemon._sent_milestones
    assert daemon._job_has_run is False

    # 5. Subsequent reports while still in FINISH state must not send additional finish milestone photos
    daemon.feed_report({
        "gcode_state": "FINISH",
        "gcode_file": "telegram-1d5cd7b54960",
    })
    finish_photos_after = [
        c for c in bot.api_call.call_args_list
        if c.args[0] == "sendPhoto" and c.kwargs["params"].get("caption") == MILESTONE_CAPTIONS[MILESTONE_FINISH]
    ]
    assert len(finish_photos_after) == 1


def test_milestone_finish_not_sent_if_job_failed(rig):
    """Verify failed print does not trigger finish milestone."""
    journal, checks, bot, daemon = rig

    daemon.feed_report({
        "gcode_state": "RUNNING",
        "gcode_file": "bracket.3mf",
        "layer_num": 10,
        "total_layer_num": 100,
    })
    assert daemon._job_has_run is True

    bot.api_call.reset_mock()
    daemon.feed_report({
        "gcode_state": "FAILED",
        "gcode_file": "bracket.3mf",
    })
    assert daemon._job_has_run is False
    finish_photos = [
        c for c in bot.api_call.call_args_list
        if c.args[0] == "sendPhoto" and c.kwargs["params"].get("caption") == MILESTONE_CAPTIONS[MILESTONE_FINISH]
    ]
    assert len(finish_photos) == 0


def test_daemon_restart_preserves_sent_milestones_from_journal(tmp_path, monkeypatch):
    """Verify restarting the daemon while a print is running recovers sent milestones from journal."""
    monkeypatch.delenv("BAMBU_ALLOW_COMMANDS", raising=False)
    journal = Journal(tmp_path / "supervisor")
    journal.bind_first_owner(100)
    settings = PrinterSettings(ip="fake", serial="fake-serial", access_code="fake-secret")

    # Record past milestone events in journal for current running job
    journal.record_event(
        kind="milestone_photo",
        severity="info",
        message=MILESTONE_CAPTIONS[MILESTONE_LAYER_1],
        data={"caption": MILESTONE_CAPTIONS[MILESTONE_LAYER_1]},
    )
    journal.record_event(
        kind="milestone_photo",
        severity="info",
        message=MILESTONE_CAPTIONS[MILESTONE_PROGRESS_50],
        data={"caption": MILESTONE_CAPTIONS[MILESTONE_PROGRESS_50]},
    )

    checks = SupervisorChecks(clock=lambda: 1000.0)
    bot = TelegramBot("fake-token", journal, settings)
    bot.api_call = Mock(return_value={"ok": True})

    new_daemon = SupervisorDaemon(settings, journal, bot, checks)
    assert MILESTONE_LAYER_1 in new_daemon._sent_milestones
    assert MILESTONE_PROGRESS_50 in new_daemon._sent_milestones
    assert MILESTONE_FINISH not in new_daemon._sent_milestones


