"""Unit tests for Bambu Lab printer commands and safety switch."""

from __future__ import annotations

import io
import json
import os
import shutil
import zipfile
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest

from bambu_mcp import server
from bambu_mcp.printer import (
    ImplicitFTP_TLS,
    PrinterAuthError,
    PrinterConnectionError,
    PrinterSettings,
    CommandAckCollector,
    build_chamber_light,
    build_pause,
    build_print_speed,
    build_project_file,
    build_resume,
    build_skip_objects,
    build_stop,
    check_light_preconditions,
    check_pause_preconditions,
    check_resume_preconditions,
    check_skip_objects_preconditions,
    check_speed_preconditions,
    check_start_print_preconditions,
    check_stop_preconditions,
    commands_enabled,
    send_command,
    upload_file,
    validate_remote_name,
)


@pytest.fixture
def fake_settings() -> PrinterSettings:
    return PrinterSettings(
        ip="192.168.1.50",
        serial="01P00A123456789",
        access_code="SuperSecret123",
    )


# ---------------------------------------------------------------------------
# 1. Payload Builders (exact dicts minus sequence_id)
# ---------------------------------------------------------------------------


def test_build_pause():
    payload = build_pause()
    seq = payload["print"].pop("sequence_id")
    assert seq.isdigit()
    assert payload == {"print": {"command": "pause", "param": ""}}

    # Explicit sequence ID
    payload2 = build_pause(sequence_id=42)
    assert payload2["print"]["sequence_id"] == "42"


def test_build_resume():
    payload = build_resume()
    seq = payload["print"].pop("sequence_id")
    assert seq.isdigit()
    assert payload == {"print": {"command": "resume", "param": ""}}

    payload2 = build_resume(sequence_id="99")
    assert payload2["print"]["sequence_id"] == "99"


def test_build_stop():
    payload = build_stop()
    seq = payload["print"].pop("sequence_id")
    assert seq.isdigit()
    assert payload == {"print": {"command": "stop", "param": ""}}


def test_build_skip_objects():
    payload = build_skip_objects([1, 2, 42])
    seq = payload["print"].pop("sequence_id")
    assert seq.isdigit()
    assert payload == {"print": {"command": "skip_objects", "obj_list": [1, 2, 42]}}


def test_build_chamber_light():
    # String "on"
    p_on = build_chamber_light("on")
    seq_on = p_on["system"].pop("sequence_id")
    assert seq_on.isdigit()
    assert p_on == {
        "system": {
            "command": "ledctrl",
            "led_node": "chamber_light",
            "led_mode": "on",
            "led_on_time": 500,
            "led_off_time": 500,
            "loop_times": 0,
            "interval_time": 0,
        }
    }

    # Boolean True -> "on"
    p_bool_on = build_chamber_light(True)
    assert p_bool_on["system"]["led_mode"] == "on"

    # String "off"
    p_off = build_chamber_light("off")
    seq_off = p_off["system"].pop("sequence_id")
    assert seq_off.isdigit()
    assert p_off == {
        "system": {
            "command": "ledctrl",
            "led_node": "chamber_light",
            "led_mode": "off",
            "led_on_time": 500,
            "led_off_time": 500,
            "loop_times": 0,
            "interval_time": 0,
        }
    }

    # Boolean False -> "off"
    p_bool_off = build_chamber_light(False)
    assert p_bool_off["system"]["led_mode"] == "off"


def test_build_print_speed():
    p_silent = build_print_speed("silent")
    seq_s = p_silent["print"].pop("sequence_id")
    assert seq_s.isdigit()
    assert p_silent == {"print": {"command": "print_speed", "param": "1"}}

    p_std = build_print_speed("standard")
    seq_std = p_std["print"].pop("sequence_id")
    assert seq_std.isdigit()
    assert p_std == {"print": {"command": "print_speed", "param": "2"}}

    p_sport = build_print_speed("sport")
    seq_sp = p_sport["print"].pop("sequence_id")
    assert seq_sp.isdigit()
    assert p_sport == {"print": {"command": "print_speed", "param": "3"}}

    # Integer inputs
    assert build_print_speed(1)["print"]["param"] == "1"
    assert build_print_speed(2)["print"]["param"] == "2"
    assert build_print_speed(3)["print"]["param"] == "3"


def test_build_project_file():
    # Exact dict matching emmc spec
    payload_emmc = build_project_file(
        "cube.gcode.3mf",
        plate=1,
        ams_mapping=[3],
        use_ams=True,
        bed_leveling=True,
        storage="emmc",
        bed_type="textured_plate",
        sequence_id="20001",
    )
    assert payload_emmc == {
        "print": {
            "sequence_id": "20001",
            "command": "project_file",
            "param": "Metadata/plate_1.gcode",
            "project_id": "0",
            "profile_id": "0",
            "task_id": "0",
            "subtask_id": "0",
            "subtask_name": "cube",
            "file": "cube.gcode.3mf",
            "url": "brtc://emmc/cube.gcode.3mf",
            "md5": "from_sd_card",
            "bed_type": "textured_plate",
            "bed_leveling": True,
            "flow_cali": False,
            "vibration_cali": False,
            "layer_inspect": True,
            "timelapse": False,
            "use_ams": True,
            "ams_mapping": [3],
            "ams_mapping2": [{"ams_id": 0, "slot_id": 3}],
            "auto_bed_leveling": 1,
            "cfg": "0",
            "extrude_cali_flag": 0,
            "nozzle_offset_cali": 0,
        }
    }

    # FTPS mode for printers with SD card: url is bare ftp://<name>
    payload_ftp = build_project_file(
        "my_print.gcode.3mf",
        plate=2,
        ams_mapping=None,
        use_ams=False,
        bed_leveling=False,
        storage="sdcard",
        bed_type="Cool Plate",
        sequence_id="20002",
    )
    assert payload_ftp == {
        "print": {
            "sequence_id": "20002",
            "command": "project_file",
            "param": "Metadata/plate_2.gcode",
            "project_id": "0",
            "profile_id": "0",
            "task_id": "0",
            "subtask_id": "0",
            "subtask_name": "my_print",
            "file": "my_print.gcode.3mf",
            "url": "ftp://my_print.gcode.3mf",
            "md5": "from_sd_card",
            "bed_type": "cool_plate",
            "bed_leveling": False,
            "flow_cali": False,
            "vibration_cali": False,
            "layer_inspect": True,
            "timelapse": False,
            "use_ams": False,
            "ams_mapping": [],
            "ams_mapping2": [],
            "auto_bed_leveling": 1,
            "cfg": "0",
            "extrude_cali_flag": 0,
            "nozzle_offset_cali": 0,
        }
    }

    # External spool / no-mapping (ams_id: 255, slot_id: 255)
    p_ext = build_project_file(
        "test.gcode.3mf",
        ams_mapping=[255],
        use_ams=True,
        sequence_id=20003,
    )
    assert p_ext["print"]["ams_mapping2"] == [{"ams_id": 255, "slot_id": 255}]

    # Auto sequence ID is seeded in 20000..29999
    p_auto = build_project_file("test.gcode.3mf")
    seq_str = p_auto["print"]["sequence_id"]
    assert seq_str.isdigit()
    assert int(seq_str) >= 20000

    # Invalid storage raises ValueError
    with pytest.raises(ValueError, match="Invalid storage"):
        build_project_file("test.3mf", storage="cloud")

    # Removed kwargs bed_levelling and url_scheme must raise TypeError
    with pytest.raises(TypeError):
        build_project_file("test.3mf", bed_levelling=True)  # type: ignore
    with pytest.raises(TypeError):
        build_project_file("test.3mf", url_scheme="ftp")  # type: ignore



# ---------------------------------------------------------------------------
# 2. Validation Errors
# ---------------------------------------------------------------------------


def test_validation_skip_objects():
    with pytest.raises(ValueError, match="non-empty list"):
        build_skip_objects([])

    with pytest.raises(ValueError, match="non-empty list"):
        build_skip_objects(None)  # type: ignore

    with pytest.raises(ValueError, match="maximum allowed is 64"):
        build_skip_objects(list(range(65)))

    with pytest.raises(ValueError, match="non-negative integers"):
        build_skip_objects([-1])

    with pytest.raises(ValueError, match="non-negative integers"):
        build_skip_objects([1, -5, 3])

    with pytest.raises(ValueError, match="non-negative integers"):
        build_skip_objects([True])  # booleans are not valid ints here

    with pytest.raises(ValueError, match="non-negative integers"):
        build_skip_objects(["1"])  # type: ignore


def test_validation_print_speed():
    # Ludicrous is strictly disallowed
    with pytest.raises(ValueError, match="ludicrous"):
        build_print_speed("ludicrous")

    with pytest.raises(ValueError, match="ludicrous"):
        build_print_speed("Ludicrous")

    with pytest.raises(ValueError, match="ludicrous"):
        build_print_speed(4)

    with pytest.raises(ValueError, match="ludicrous"):
        build_print_speed("4")

    # Invalid names / numbers
    with pytest.raises(ValueError, match="Invalid speed level"):
        build_print_speed("turbo")

    with pytest.raises(ValueError, match="Invalid speed level"):
        build_print_speed(0)

    with pytest.raises(ValueError, match="Invalid speed level"):
        build_print_speed(5)


def test_validation_chamber_light():
    with pytest.raises(ValueError, match="Invalid light mode"):
        build_chamber_light("blinking")

    with pytest.raises(ValueError, match="Invalid light mode"):
        build_chamber_light("auto")

    with pytest.raises(ValueError, match="Invalid light mode"):
        build_chamber_light(123)  # type: ignore


def test_validation_sequence_id():
    with pytest.raises(ValueError, match="string integer"):
        build_pause(sequence_id="not_an_int")


# ---------------------------------------------------------------------------
# 3. Switch off -> no connection attempted
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "env_val",
    [None, "", "0", "false", "true", "yes", "2"],
)
def test_commands_enabled_only_for_1(monkeypatch: pytest.MonkeyPatch, env_val: str | None):
    if env_val is None:
        monkeypatch.delenv("BAMBU_ALLOW_COMMANDS", raising=False)
    else:
        monkeypatch.setenv("BAMBU_ALLOW_COMMANDS", env_val)

    assert commands_enabled() is False


def test_commands_enabled_when_1(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("BAMBU_ALLOW_COMMANDS", "1")
    assert commands_enabled() is True


def test_switch_off_no_connection_attempted(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.delenv("BAMBU_ALLOW_COMMANDS", raising=False)

    def forbidden_connect(*args, **kwargs):
        raise AssertionError("Connection was attempted while switch is off!")

    monkeypatch.setattr(server, "read_report", forbidden_connect)
    monkeypatch.setattr(server, "send_command", forbidden_connect)
    monkeypatch.setattr(server, "resolve_printer_settings", forbidden_connect)

    expected_disabled = {
        "sent": False,
        "error": "commands disabled: set BAMBU_ALLOW_COMMANDS=1 in the environment",
    }

    assert server.pause_print() == expected_disabled
    assert server.resume_print() == expected_disabled
    assert server.stop_print() == expected_disabled
    assert server.skip_objects([1, 2]) == expected_disabled
    assert server.set_chamber_light(True) == expected_disabled
    assert server.set_print_speed("standard") == expected_disabled


# ---------------------------------------------------------------------------
# 4. Preconditions with fake reports (monkeypatch read_report)
# ---------------------------------------------------------------------------


def test_check_pause_preconditions():
    # Requires RUNNING
    check_pause_preconditions({"gcode_state": "RUNNING"})
    with pytest.raises(ValueError, match="RUNNING"):
        check_pause_preconditions({"gcode_state": "PAUSE"})
    with pytest.raises(ValueError, match="RUNNING"):
        check_pause_preconditions({"gcode_state": "IDLE"})


def test_check_resume_preconditions():
    # Requires PAUSE
    check_resume_preconditions({"gcode_state": "PAUSE"})
    with pytest.raises(ValueError, match="PAUSE"):
        check_resume_preconditions({"gcode_state": "RUNNING"})
    with pytest.raises(ValueError, match="PAUSE"):
        check_resume_preconditions({"gcode_state": "IDLE"})


def test_check_stop_preconditions():
    # Requires RUNNING or PAUSE
    check_stop_preconditions({"gcode_state": "RUNNING"})
    check_stop_preconditions({"gcode_state": "PAUSE"})
    with pytest.raises(ValueError, match="RUNNING or PAUSE"):
        check_stop_preconditions({"gcode_state": "IDLE"})
    with pytest.raises(ValueError, match="RUNNING or PAUSE"):
        check_stop_preconditions({"gcode_state": "FINISH"})


def test_check_speed_preconditions():
    # Requires RUNNING or PAUSE
    check_speed_preconditions({"gcode_state": "RUNNING"})
    check_speed_preconditions({"gcode_state": "PAUSE"})
    with pytest.raises(ValueError, match="RUNNING or PAUSE"):
        check_speed_preconditions({"gcode_state": "IDLE"})


def test_check_light_preconditions():
    # Allowed in any state
    check_light_preconditions({"gcode_state": "IDLE"})
    check_light_preconditions({"gcode_state": "RUNNING"})
    check_light_preconditions({"gcode_state": "PAUSE"})
    check_light_preconditions({"gcode_state": "FINISH"})


def test_check_start_print_preconditions():
    # Allowed: IDLE, FINISH, FAILED
    assert check_start_print_preconditions({"gcode_state": "IDLE"})["gcode_state"] == "IDLE"
    assert check_start_print_preconditions({"gcode_state": "FINISH"})["gcode_state"] == "FINISH"
    assert check_start_print_preconditions({"gcode_state": "FAILED"})["gcode_state"] == "FAILED"

    # Rejected: RUNNING, PAUSE, PREPARE, or missing
    with pytest.raises(ValueError, match="start_print requires gcode_state in IDLE, FINISH, or FAILED"):
        check_start_print_preconditions({"gcode_state": "RUNNING"})
    with pytest.raises(ValueError, match="start_print requires gcode_state in IDLE, FINISH, or FAILED"):
        check_start_print_preconditions({"gcode_state": "PAUSE"})
    with pytest.raises(ValueError, match="start_print requires gcode_state in IDLE, FINISH, or FAILED"):
        check_start_print_preconditions({"gcode_state": "PREPARE"})
    with pytest.raises(ValueError, match="start_print requires gcode_state in IDLE, FINISH, or FAILED"):
        check_start_print_preconditions({})



def test_check_skip_objects_preconditions():
    # State check
    with pytest.raises(ValueError, match="RUNNING or PAUSE"):
        check_skip_objects_preconditions({"gcode_state": "IDLE"}, [1, 2])

    # Filters out already skipped ids in s_obj
    report = {"gcode_state": "RUNNING", "s_obj": [1, 2]}
    _, to_skip, already = check_skip_objects_preconditions(report, [2, 3, 4])
    assert to_skip == [3, 4]
    assert already == [2]

    # All already skipped
    _, to_skip_all, already_all = check_skip_objects_preconditions(report, [1, 2])
    assert to_skip_all == []
    assert already_all == [1, 2]


def test_server_command_precondition_rejection(monkeypatch: pytest.MonkeyPatch, fake_settings: PrinterSettings):
    monkeypatch.setenv("BAMBU_ALLOW_COMMANDS", "1")
    monkeypatch.setattr(server, "resolve_printer_settings", lambda: fake_settings)

    # Printer is IDLE
    monkeypatch.setattr(server, "read_report", lambda settings, timeout=20.0: {"gcode_state": "IDLE"})

    sent_called = False

    def mock_send(settings, payload, timeout=10.0):
        nonlocal sent_called
        sent_called = True

    monkeypatch.setattr(server, "send_command", mock_send)

    res = server.pause_print()
    assert res["sent"] is False
    assert res["command"] == "pause"
    assert res["state_before"] == "IDLE"
    assert "RUNNING" in res["note"]
    assert not sent_called


def test_server_skip_objects_all_already_skipped(monkeypatch: pytest.MonkeyPatch, fake_settings: PrinterSettings):
    monkeypatch.setenv("BAMBU_ALLOW_COMMANDS", "1")
    monkeypatch.setattr(server, "resolve_printer_settings", lambda: fake_settings)
    monkeypatch.setattr(
        server,
        "read_report",
        lambda settings, timeout=20.0: {"gcode_state": "RUNNING", "s_obj": [5, 6]},
    )

    sent_called = False

    def mock_send(settings, payload, timeout=10.0):
        nonlocal sent_called
        sent_called = True

    monkeypatch.setattr(server, "send_command", mock_send)

    res = server.skip_objects([5, 6])
    assert res["sent"] is False
    assert res["command"] == "skip_objects"
    assert res["state_before"] == "RUNNING"
    assert "already in s_obj" in res["note"]
    assert not sent_called


# ---------------------------------------------------------------------------
# 5. Publish path with a fake MQTT client asserting topic, qos 1, payload
# ---------------------------------------------------------------------------


class FakeMessageInfo:
    def __init__(self):
        self._published = True

    def wait_for_publish(self, timeout: float | None = None) -> None:
        pass

    def is_published(self) -> bool:
        return self._published


class FakeMQTTClient:
    def __init__(self, auto_ack: bool = False, auto_push: dict[str, Any] | None = None):
        self.published_messages: list[tuple[str, str, int]] = []
        self.subscribed_topics: list[str] = []
        self.username: str | None = None
        self.password: str | None = None
        self.tls_context = None
        self.connected_host: str | None = None
        self.connected_port: int | None = None
        self.loop_started = False
        self.loop_stopped = False
        self.disconnected = False
        self.on_connect = None
        self.on_message = None
        self.on_subscribe = None
        self.auto_ack = auto_ack
        self.auto_push = auto_push

    def username_pw_set(self, username: str, password: str | None = None) -> None:
        self.username = username
        self.password = password

    def tls_set_context(self, context: Any) -> None:
        self.tls_context = context

    def connect_async(self, host: str, port: int = 1883, keepalive: int = 60) -> None:
        self.connected_host = host
        self.connected_port = port

    def subscribe(self, topic: str, qos: int = 0) -> tuple[int, int]:
        self.subscribed_topics.append(topic)
        if self.on_subscribe:
            self.on_subscribe(self, None, 1, [0], None)
        return (0, 1)

    def loop_start(self) -> None:
        self.loop_started = True
        if self.on_connect:
            self.on_connect(self, None, None, MagicMock(is_failure=False), None)

    def loop_stop(self) -> None:
        self.loop_stopped = True

    def disconnect(self) -> None:
        self.disconnected = True

    def publish(self, topic: str, payload: str, qos: int = 0) -> FakeMessageInfo:
        self.published_messages.append((topic, payload, qos))
        if self.on_message:
            if self.auto_ack:
                try:
                    data = json.loads(payload)
                    for top_k, sec in data.items():
                        if isinstance(sec, dict) and "sequence_id" in sec:
                            ack_payload = {
                                top_k: {
                                    "command": sec.get("command", ""),
                                    "result": "SUCCESS",
                                    "reason": "SUCCESS",
                                    "sequence_id": str(sec["sequence_id"]),
                                    "err_code": 0,
                                }
                            }
                            self.on_message(self, None, MagicMock(payload=json.dumps(ack_payload).encode()))
                except Exception:
                    pass
            if self.auto_push:
                try:
                    self.on_message(self, None, MagicMock(payload=json.dumps(self.auto_push).encode()))
                except Exception:
                    pass
        return FakeMessageInfo()


def test_send_command_publish_path(monkeypatch: pytest.MonkeyPatch, fake_settings: PrinterSettings):
    fake_client = FakeMQTTClient()

    import bambu_mcp.printer.commands as cmd_mod

    monkeypatch.setattr(cmd_mod, "create_mqtt_client", lambda settings: fake_client)

    payload = build_pause(sequence_id=123)
    send_command(fake_settings, payload, timeout=5.0)

    # Verify connection lifecycle
    assert fake_client.connected_host == fake_settings.ip
    assert fake_client.connected_port == 8883
    assert fake_client.loop_started is True
    assert fake_client.loop_stopped is True
    assert fake_client.disconnected is True
    assert fake_client.subscribed_topics == [f"device/{fake_settings.serial}/report"]

    # Verify published message: topic, qos 1, JSON payload
    assert len(fake_client.published_messages) == 1
    topic, raw_payload, qos = fake_client.published_messages[0]
    assert topic == f"device/{fake_settings.serial}/request"
    assert qos == 1

    parsed = json.loads(raw_payload)
    assert parsed == {"print": {"command": "pause", "param": "", "sequence_id": "123"}}


def test_server_command_execution_end_to_end(monkeypatch: pytest.MonkeyPatch, fake_settings: PrinterSettings):
    monkeypatch.setenv("BAMBU_ALLOW_COMMANDS", "1")
    monkeypatch.setattr(server, "resolve_printer_settings", lambda: fake_settings)
    monkeypatch.setattr(server, "time", MagicMock(sleep=MagicMock()))

    report_calls = 0

    def mock_read_report(settings, timeout=20.0):
        nonlocal report_calls
        report_calls += 1
        if report_calls == 1:
            return {"gcode_state": "RUNNING", "s_obj": [1]}
        return {"gcode_state": "PAUSE", "s_obj": [1]}

    monkeypatch.setattr(server, "read_report", mock_read_report)

    sent_commands: list[dict[str, Any]] = []

    def mock_send(settings, payload, timeout=10.0):
        sent_commands.append(payload)

    monkeypatch.setattr(server, "send_command", mock_send)

    res = server.pause_print()
    assert res["sent"] is True
    assert res["command"] == "pause"
    assert res["state_before"] == "RUNNING"
    assert res["state_after"] == "PAUSE"
    assert len(sent_commands) == 1
    assert sent_commands[0]["print"]["command"] == "pause"


def test_server_skip_objects_partial(monkeypatch: pytest.MonkeyPatch, fake_settings: PrinterSettings):
    monkeypatch.setenv("BAMBU_ALLOW_COMMANDS", "1")
    monkeypatch.setattr(server, "resolve_printer_settings", lambda: fake_settings)
    monkeypatch.setattr(server, "time", MagicMock(sleep=MagicMock()))

    monkeypatch.setattr(
        server,
        "read_report",
        lambda settings, timeout=20.0: {"gcode_state": "RUNNING", "s_obj": [1]},
    )

    sent_commands: list[dict[str, Any]] = []
    monkeypatch.setattr(server, "send_command", lambda s, p, timeout=10.0: sent_commands.append(p))

    res = server.skip_objects([1, 2])
    assert res["sent"] is True
    assert res["command"] == "skip_objects"
    assert res["state_before"] == "RUNNING"
    assert "Skipping objects [2]" in res["note"]
    assert "already skipped" in res["note"].lower()
    assert len(sent_commands) == 1
    assert sent_commands[0]["print"]["obj_list"] == [2]


def test_command_ack_collector_plain_dicts():
    collector = CommandAckCollector("01P00A123456789", {"1001", "1002"})

    # Feed an unrelated push status
    collector.feed({"print": {"command": "push_status", "spd_lvl": 2, "gcode_state": "RUNNING"}})
    assert collector.ack is None
    assert collector.merged_push["spd_lvl"] == 2
    assert collector.done.is_set() is False

    # Feed ack under 'print'
    ack_msg = {
        "print": {
            "command": "print_speed",
            "result": "SUCCESS",
            "reason": "SUCCESS",
            "sequence_id": "1001",
            "err_code": 0,
        }
    }
    collector.feed(ack_msg)
    assert collector.ack == {"result": "SUCCESS", "err_code": 0}
    # Pre-ack push does not satisfy the post-ack push requirement; done remains unset
    assert collector.done.is_set() is False

    # Feeding post-ack push sets done and records in post_ack_push
    post_push = {"print": {"command": "push_status", "spd_lvl": 1, "gcode_state": "RUNNING"}}
    collector.feed(post_push)
    assert collector.done.is_set() is True
    assert collector.post_ack_push["spd_lvl"] == 1


def test_command_ack_collector_system_ack_and_incremental_push():
    collector = CommandAckCollector("01P00A123456789", {"2001"})

    # Feed ack under 'system'
    system_ack = {
        "system": {
            "command": "ledctrl",
            "result": "SUCCESS",
            "sequence_id": "2001",
            "err_code": 0,
        }
    }
    collector.feed(system_ack)
    assert collector.ack == {"result": "SUCCESS", "err_code": 0}

    # Feed subsequent push_status with lights_report
    push_msg = {
        "print": {
            "command": "push_status",
            "lights_report": [{"node": "chamber_light", "mode": "on"}],
        }
    }
    collector.feed(push_msg)
    assert collector.merged_push["lights_report"] == [{"node": "chamber_light", "mode": "on"}]
    assert collector.done.is_set() is True


def test_server_set_print_speed_with_ack_and_push(monkeypatch: pytest.MonkeyPatch, fake_settings: PrinterSettings):
    monkeypatch.setenv("BAMBU_ALLOW_COMMANDS", "1")
    monkeypatch.setattr(server, "resolve_printer_settings", lambda: fake_settings)
    monkeypatch.setattr(
        server,
        "read_report",
        lambda settings, timeout=20.0: {"gcode_state": "RUNNING", "spd_lvl": 2},
    )

    fake_client = FakeMQTTClient(
        auto_ack=True,
        auto_push={"print": {"command": "push_status", "spd_lvl": 1, "spd_mag": 50, "gcode_state": "RUNNING"}},
    )
    import bambu_mcp.printer.commands as cmd_mod

    monkeypatch.setattr(cmd_mod, "create_mqtt_client", lambda s: fake_client)

    res = server.set_print_speed("silent")
    assert res["sent"] is True
    assert res["command"] == "print_speed"
    assert res["state_before"] == "RUNNING"
    assert res["state_after"] == "RUNNING"
    assert res["ack"] == {"result": "SUCCESS", "err_code": 0}
    assert res["spd_lvl"] == 1
    assert res["spd_mag"] == 50


def test_server_set_chamber_light_with_ack_and_push(monkeypatch: pytest.MonkeyPatch, fake_settings: PrinterSettings):
    monkeypatch.setenv("BAMBU_ALLOW_COMMANDS", "1")
    monkeypatch.setattr(server, "resolve_printer_settings", lambda: fake_settings)
    monkeypatch.setattr(server, "read_report", lambda s, timeout=20.0: {"gcode_state": "RUNNING"})

    fake_client = FakeMQTTClient(
        auto_ack=True,
        auto_push={
            "print": {
                "command": "push_status",
                "lights_report": [{"node": "chamber_light", "mode": "on"}],
                "gcode_state": "RUNNING",
            }
        },
    )
    import bambu_mcp.printer.commands as cmd_mod

    monkeypatch.setattr(cmd_mod, "create_mqtt_client", lambda s: fake_client)

    res = server.set_chamber_light(True)
    assert res["sent"] is True
    assert res["command"] == "chamber_light"
    assert res["ack"] == {"result": "SUCCESS", "err_code": 0}
    assert res["chamber_light"] == "on"
    assert res["lights_report"] == "on"


def test_server_skip_objects_with_ack_and_push(monkeypatch: pytest.MonkeyPatch, fake_settings: PrinterSettings):
    monkeypatch.setenv("BAMBU_ALLOW_COMMANDS", "1")
    monkeypatch.setattr(server, "resolve_printer_settings", lambda: fake_settings)
    monkeypatch.setattr(server, "read_report", lambda s, timeout=20.0: {"gcode_state": "RUNNING", "s_obj": [1]})

    fake_client = FakeMQTTClient(
        auto_ack=True,
        auto_push={
            "print": {
                "command": "push_status",
                "s_obj": [1, 2],
                "gcode_state": "RUNNING",
            }
        },
    )
    import bambu_mcp.printer.commands as cmd_mod

    monkeypatch.setattr(cmd_mod, "create_mqtt_client", lambda s: fake_client)

    res = server.skip_objects([2])
    assert res["sent"] is True
    assert res["command"] == "skip_objects"
    assert res["ack"] == {"result": "SUCCESS", "err_code": 0}
    assert res["s_obj"] == [1, 2]


def test_server_command_no_ack_received(monkeypatch: pytest.MonkeyPatch, fake_settings: PrinterSettings):
    monkeypatch.setenv("BAMBU_ALLOW_COMMANDS", "1")
    monkeypatch.setattr(server, "resolve_printer_settings", lambda: fake_settings)
    monkeypatch.setattr(server, "read_report", lambda s, timeout=20.0: {"gcode_state": "RUNNING"})

    fake_client = FakeMQTTClient(auto_ack=False)
    import bambu_mcp.printer.commands as cmd_mod

    orig_send = cmd_mod.send_command
    monkeypatch.setattr(
        cmd_mod,
        "send_command",
        lambda *args, **kwargs: orig_send(*args, **{**kwargs, "collect_timeout": 0.01}),
    )
    monkeypatch.setattr(cmd_mod, "create_mqtt_client", lambda s: fake_client)

    res = server.pause_print()
    assert res["sent"] is True
    assert res["command"] == "pause"
    assert res["ack"] is None
    assert "no ack received" in res["note"].lower()


def test_server_stop_print_note_contains_expected_result(monkeypatch: pytest.MonkeyPatch, fake_settings: PrinterSettings):
    monkeypatch.setenv("BAMBU_ALLOW_COMMANDS", "1")
    monkeypatch.setattr(server, "resolve_printer_settings", lambda: fake_settings)
    monkeypatch.setattr(server, "read_report", lambda s, timeout=20.0: {"gcode_state": "RUNNING"})

    fake_client = FakeMQTTClient(
        auto_ack=True,
        auto_push={
            "print": {
                "command": "push_status",
                "gcode_state": "FAILED",
                "print_error": 50348044,
            }
        },
    )
    import bambu_mcp.printer.commands as cmd_mod

    monkeypatch.setattr(cmd_mod, "create_mqtt_client", lambda s: fake_client)

    res = server.stop_print()
    assert res["sent"] is True
    assert res["command"] == "stop"
    assert res["state_after"] == "FAILED"
    assert "FAILED with 0300400C is the expected result of a user/agent stop, not a fault" in res["note"]


def test_send_command_push_before_ack_ignored_and_post_ack_used(
    monkeypatch: pytest.MonkeyPatch, fake_settings: PrinterSettings
):
    """Push before ack is ignored for state_after and command fields; post-ack push is used."""
    class PushBeforeAndAfterClient(FakeMQTTClient):
        def subscribe(self, topic: str, qos: int = 0) -> tuple[int, int]:
            res = super().subscribe(topic, qos)
            # Push arrives before ack (e.g. from subscription)
            if self.on_message:
                pre_push = {
                    "print": {
                        "command": "push_status",
                        "gcode_state": "RUNNING",
                        "spd_lvl": 2,
                    }
                }
                self.on_message(self, None, MagicMock(payload=json.dumps(pre_push).encode()))
            return res

        def publish(self, topic: str, payload: str, qos: int = 0):
            self.published_messages.append((topic, payload, qos))
            # Send ack
            data = json.loads(payload)
            for top_k, sec in data.items():
                if isinstance(sec, dict) and "sequence_id" in sec:
                    ack = {
                        top_k: {
                            "command": sec.get("command", ""),
                            "result": "SUCCESS",
                            "sequence_id": str(sec["sequence_id"]),
                            "err_code": 0,
                        }
                    }
                    if self.on_message:
                        self.on_message(self, None, MagicMock(payload=json.dumps(ack).encode()))
            # Then send post-ack push with new state
            if self.on_message:
                post_push = {
                    "print": {
                        "command": "push_status",
                        "gcode_state": "PAUSE",
                        "spd_lvl": 1,
                    }
                }
                self.on_message(self, None, MagicMock(payload=json.dumps(post_push).encode()))
            return FakeMessageInfo()

    client = PushBeforeAndAfterClient()
    import bambu_mcp.printer.commands as cmd_mod

    monkeypatch.setattr(cmd_mod, "create_mqtt_client", lambda s: client)

    res = cmd_mod.send_command(fake_settings, build_pause(), timeout=1.0, collect_timeout=0.2)
    assert res["ack"] == {"result": "SUCCESS", "err_code": 0}
    # Pre-ack state RUNNING was ignored; post-ack state PAUSE was used
    assert res["state_after"] == "PAUSE"
    assert res["push_data"]["spd_lvl"] == 1
    assert "note" not in res


def test_send_command_no_post_ack_push_falls_back_with_stale_note(
    monkeypatch: pytest.MonkeyPatch, fake_settings: PrinterSettings
):
    """When no post-ack push arrives, falls back to merged pre-ack data with note 'state may be stale'."""
    class NoPostPushClient(FakeMQTTClient):
        def subscribe(self, topic: str, qos: int = 0) -> tuple[int, int]:
            res = super().subscribe(topic, qos)
            if self.on_message:
                pre_push = {
                    "print": {
                        "command": "push_status",
                        "gcode_state": "RUNNING",
                        "spd_lvl": 2,
                    }
                }
                self.on_message(self, None, MagicMock(payload=json.dumps(pre_push).encode()))
            return res

        def publish(self, topic: str, payload: str, qos: int = 0):
            self.published_messages.append((topic, payload, qos))
            # Ack only, NO post-ack push
            data = json.loads(payload)
            for top_k, sec in data.items():
                if isinstance(sec, dict) and "sequence_id" in sec:
                    ack = {
                        top_k: {
                            "command": sec.get("command", ""),
                            "result": "SUCCESS",
                            "sequence_id": str(sec["sequence_id"]),
                            "err_code": 0,
                        }
                    }
                    if self.on_message:
                        self.on_message(self, None, MagicMock(payload=json.dumps(ack).encode()))
            return FakeMessageInfo()

    client = NoPostPushClient()
    import bambu_mcp.printer.commands as cmd_mod

    monkeypatch.setattr(cmd_mod, "create_mqtt_client", lambda s: client)

    res = cmd_mod.send_command(fake_settings, build_pause(), timeout=1.0, collect_timeout=0.02)
    assert res["ack"] == {"result": "SUCCESS", "err_code": 0}
    # Fell back to pre-ack data with note
    assert res["state_after"] == "RUNNING"
    assert res["push_data"]["spd_lvl"] == 2
    assert res["note"] == "printer has not reported the new state yet"

    # Also test via server tool: note propagated to tool output
    monkeypatch.setenv("BAMBU_ALLOW_COMMANDS", "1")
    monkeypatch.setattr(server, "resolve_printer_settings", lambda: fake_settings)
    monkeypatch.setattr(server, "read_report", lambda s, timeout=20.0: {"gcode_state": "RUNNING"})

    orig_send = cmd_mod.send_command
    monkeypatch.setattr(
        cmd_mod,
        "send_command",
        lambda *args, **kwargs: orig_send(*args, **{**kwargs, "collect_timeout": 0.02}),
    )

    tool_res = server.set_print_speed("silent")
    assert tool_res["sent"] is True
    assert tool_res["ack"] == {"result": "SUCCESS", "err_code": 0}
    assert "state may be stale" in tool_res["note"]


@pytest.mark.parametrize("command,old,target", [
    ("pause", "RUNNING", "PAUSE"), ("resume", "PAUSE", "RUNNING"),
    ("stop", "RUNNING", "FAILED"), ("stop", "RUNNING", "FINISH"),
    ("stop", "RUNNING", "IDLE"),
])
def test_command_collector_waits_for_expected_state(command, old, target):
    from bambu_mcp.printer.commands import CommandAckCollector
    expected = {"pause": {"PAUSE"}, "resume": {"RUNNING"}, "stop": {"FAILED", "FINISH", "IDLE"}}
    collector = CommandAckCollector("fake", {"123"}, expected_states=expected[command])
    collector.feed({"print": {"gcode_state": target}})  # Pre-ack state cannot confirm.
    collector.feed({"print": {"sequence_id": "123", "result": "SUCCESS"}})
    assert not collector.done.is_set()
    collector.feed({"print": {"command": "push_status", "gcode_state": old}})
    assert not collector.done.is_set()
    collector.feed({"print": {"command": "push_status", "layer_num": 10}})
    assert not collector.done.is_set()
    collector.feed({"print": {"command": "push_status", "gcode_state": target}})
    assert collector.done.is_set()
    assert collector.post_ack_push["gcode_state"] == target


@pytest.mark.parametrize("command,old,target", [
    ("pause", "RUNNING", "PAUSE"), ("resume", "PAUSE", "RUNNING"),
    ("stop", "RUNNING", "FAILED"), ("stop", "RUNNING", "FINISH"), ("stop", "RUNNING", "IDLE"),
])
@pytest.mark.parametrize("reaches_target", [True, False])
def test_send_command_expected_state(monkeypatch, fake_settings, command, old, target, reaches_target):
    import bambu_mcp.printer.commands as mod

    class StateClient(FakeMQTTClient):
        def publish(self, topic, payload, qos=0):
            info = super().publish(topic, payload, qos)
            if reaches_target:
                self.on_message(self, None, MagicMock(payload=json.dumps({"print": {"gcode_state": target}}).encode()))
            return info

    client = StateClient(auto_ack=True, auto_push={"print": {"gcode_state": old}})
    monkeypatch.setattr(mod, "create_mqtt_client", lambda settings: client)
    result = mod.send_command(fake_settings, {"print": {"command": command}}, collect_timeout=0.01)
    assert result["state_after"] == (target if reaches_target else old)
    assert result.get("note") == (None if reaches_target else "printer has not reported the new state yet")


def test_send_command_waits_for_suback_before_publish(
    monkeypatch: pytest.MonkeyPatch, fake_settings: PrinterSettings
):
    """send_command only publishes after SUBACK; times out if SUBACK never arrives."""
    class NoSubackClient(FakeMQTTClient):
        def subscribe(self, topic: str, qos: int = 0) -> tuple[int, int]:
            self.subscribed_topics.append(topic)
            # Do NOT call on_subscribe
            return (0, 1)

    client = NoSubackClient()
    import bambu_mcp.printer.commands as cmd_mod

    monkeypatch.setattr(cmd_mod, "create_mqtt_client", lambda s: client)

    with pytest.raises(PrinterConnectionError, match="timed out waiting for subscription"):
        cmd_mod.send_command(fake_settings, build_pause(), timeout=0.05)

    # Publish was NEVER called
    assert len(client.published_messages) == 0


# ---------------------------------------------------------------------------
# 6. Access code never in raised error text
# ---------------------------------------------------------------------------


def test_access_code_never_in_raised_error_send_command(
    monkeypatch: pytest.MonkeyPatch,
    fake_settings: PrinterSettings,
):
    import bambu_mcp.printer.commands as cmd_mod

    class LeakingClient(FakeMQTTClient):
        def connect_async(self, host: str, port: int = 1883, keepalive: int = 60) -> None:
            raise RuntimeError(f"Connection failed with secret {fake_settings.access_code}")

    monkeypatch.setattr(cmd_mod, "create_mqtt_client", lambda settings: LeakingClient())

    with pytest.raises(PrinterConnectionError) as exc_info:
        send_command(fake_settings, build_pause(), timeout=1.0)

    err_text = str(exc_info.value)
    assert fake_settings.access_code not in err_text
    assert "***" in err_text


def test_access_code_never_in_server_tool_output(
    monkeypatch: pytest.MonkeyPatch,
    fake_settings: PrinterSettings,
):
    monkeypatch.setenv("BAMBU_ALLOW_COMMANDS", "1")
    monkeypatch.setattr(server, "resolve_printer_settings", lambda: fake_settings)

    def leaking_read_report(settings, timeout=20.0):
        raise PrinterConnectionError(f"Leaked {settings.access_code} while reading report")

    monkeypatch.setattr(server, "read_report", leaking_read_report)

    res = server.pause_print()
    assert res["sent"] is False
    assert fake_settings.access_code not in json.dumps(res)
    assert "***" in res["note"]


# ---------------------------------------------------------------------------
# 7. list_print_objects
# ---------------------------------------------------------------------------


def _create_synthetic_3mf(job_dir: Path, filename: str = "model.3mf") -> Path:
    job_dir.mkdir(parents=True, exist_ok=True)
    mf_path = job_dir / filename

    slice_info_xml = """<?xml version="1.0" encoding="UTF-8"?>
<config>
  <header>
    <header_item key="X-BBL-Client-Type" value="slicer"/>
  </header>
  <plate>
    <metadata key="index" value="1"/>
    <object identify_id="10" name="cube_left.stl" skipped="false"/>
    <object identify_id="11" name="cube_right.stl" skipped="false"/>
  </plate>
  <plate>
    <metadata key="index" value="2"/>
    <object identify_id="25" name="stand.stl" skipped="true"/>
  </plate>
</config>
"""
    with zipfile.ZipFile(mf_path, "w") as zf:
        zf.writestr("Metadata/slice_info.config", slice_info_xml)

    job_info = {"three_mf_name": filename}
    (job_dir / "job_info.json").write_text(json.dumps(job_info))
    return mf_path


def test_list_print_objects_synthetic(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    workdir = tmp_path / "workdir"
    jobs_dir = workdir / "jobs"
    job_dir = jobs_dir / "20261024-120000-11223344"
    monkeypatch.setenv("BAMBU_MCP_WORKDIR", str(workdir))

    _create_synthetic_3mf(job_dir)

    objects = server.list_print_objects(str(job_dir))["objects"]

    # Assert matches schema [{"id": int, "name": str, "plate": int}]
    expected = [
        {"id": 10, "name": "cube_left.stl", "plate": 1},
        {"id": 11, "name": "cube_right.stl", "plate": 1},
        {"id": 25, "name": "stand.stl", "plate": 2},
    ]

    assert objects == expected
    # Supports indexing
    assert objects[0] == {"id": 10, "name": "cube_left.stl", "plate": 1}
    assert objects[1] == {"id": 11, "name": "cube_right.stl", "plate": 1}
    assert objects[2] == {"id": 25, "name": "stand.stl", "plate": 2}


def test_list_print_objects_real_output_if_available(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    real_job = Path("~/BambuAI/jobs/20261023-225554-2fcb4532").expanduser()
    if not real_job.is_dir():
        pytest.skip(f"Real sliced job not found at {real_job}")

    workdir = tmp_path / "workdir"
    jobs_dir = workdir / "jobs"
    test_job = jobs_dir / real_job.name
    shutil.copytree(real_job, test_job)
    monkeypatch.setenv("BAMBU_MCP_WORKDIR", str(workdir))

    objects = server.list_print_objects(str(test_job))["objects"]
    assert len(objects) >= 1
    assert objects[0]["id"] == 15
    assert objects[0]["name"] == "20mmbox-LF.stl"
    assert objects[0]["plate"] == 1


def test_list_print_objects_validations(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    workdir = tmp_path / "workdir"
    jobs_dir = workdir / "jobs"
    jobs_dir.mkdir(parents=True)
    monkeypatch.setenv("BAMBU_MCP_WORKDIR", str(workdir))

    # 1. Path not under jobs_dir
    outside = tmp_path / "outside_job"
    outside.mkdir()
    with pytest.raises(ValueError, match="not under"):
        server.list_print_objects(str(outside))

    # 2. Directory does not exist
    missing_dir = jobs_dir / "20261024-999999-00000000"
    with pytest.raises(FileNotFoundError, match="not found"):
        server.list_print_objects(str(missing_dir))

    # 3. Directory exists but no .3mf file
    empty_job = jobs_dir / "20261024-111111-22222222"
    empty_job.mkdir()
    with pytest.raises(FileNotFoundError, match="No .3mf file found"):
        server.list_print_objects(str(empty_job))

    # 4. Multiple .3mf files without matching job_info.json
    (empty_job / "a.3mf").touch()
    (empty_job / "b.3mf").touch()
    with pytest.raises(ValueError, match="Multiple .3mf files found"):
        server.list_print_objects(str(empty_job))

    # 5. .3mf without slice_info.config
    no_info_job = jobs_dir / "20261024-333333-44444444"
    no_info_job.mkdir()
    with zipfile.ZipFile(no_info_job / "job.3mf", "w") as zf:
        zf.writestr("3D/3dmodel.model", "<model/>")
    with pytest.raises(FileNotFoundError, match="slice_info.config not found"):
        server.list_print_objects(str(no_info_job))


# ---------------------------------------------------------------------------
# 8. FTPS and Remote Name Validation
# ---------------------------------------------------------------------------


def test_validate_remote_name():
    validate_remote_name("model.3mf")
    validate_remote_name("plate_1.3mf")
    validate_remote_name("Cube-20mm_v1.0.3mf")
    validate_remote_name("a" * 60 + ".3mf")

    # Too long (> 64)
    with pytest.raises(ValueError, match="at most 64"):
        validate_remote_name("a" * 61 + ".3mf")

    # Not ending with .3mf
    with pytest.raises(ValueError, match=r"must end with '\.3mf'"):
        validate_remote_name("model.gcode")

    # Directory traversal / not basename
    with pytest.raises(ValueError, match="basename without directories"):
        validate_remote_name("sub/model.3mf")
    with pytest.raises(ValueError, match="basename without directories"):
        validate_remote_name("/model.3mf")
    with pytest.raises(ValueError, match="basename without directories"):
        validate_remote_name(r"..\model.3mf")

    # Invalid characters
    with pytest.raises(ValueError, match="invalid characters"):
        validate_remote_name("model space.3mf")
    with pytest.raises(ValueError, match="invalid characters"):
        validate_remote_name("model!@#.3mf")

    # Empty
    with pytest.raises(ValueError, match="cannot be empty"):
        validate_remote_name("")


def test_implicit_ftps_classes_and_session_reuse():
    import ftplib
    import socket
    import ssl

    # Test connect() wrapping socket right after create_connection
    sock_raw = MagicMock(spec=socket.socket)
    sock_wrapped = MagicMock(spec=ssl.SSLSocket)
    fake_session = MagicMock(spec=ssl.SSLSession)
    sock_wrapped.session = fake_session
    mock_file = io.StringIO("220 Welcome\r\n")
    sock_wrapped.makefile.return_value = mock_file

    mock_context = MagicMock(spec=ssl.SSLContext)
    mock_context.wrap_socket.return_value = sock_wrapped

    ftps = ImplicitFTP_TLS(context=mock_context)
    ftps.host = "192.168.1.50"
    ftps.port = 990

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(socket, "create_connection", lambda addr, timeout=None, source_address=None: sock_raw)
        welcome = ftps.connect("192.168.1.50", 990)
        assert welcome.startswith("220")

    # Assert context.wrap_socket was called immediately with the raw socket
    mock_context.wrap_socket.assert_called_with(sock_raw, server_hostname="192.168.1.50")
    assert ftps.sock is sock_wrapped

    # Test ntransfercmd() wraps data socket and passes session=self.sock.session
    mock_context.wrap_socket.reset_mock()
    ftps._prot_p = True
    data_conn_raw = MagicMock(spec=socket.socket)
    data_conn_wrapped = MagicMock(spec=ssl.SSLSocket)
    mock_context.wrap_socket.return_value = data_conn_wrapped

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(ftplib.FTP, "ntransfercmd", lambda self, cmd, rest=None: (data_conn_raw, 1024))
        conn, size = ftps.ntransfercmd("STOR test.3mf")
        assert conn is data_conn_wrapped
        assert size == 1024

    mock_context.wrap_socket.assert_called_with(
        data_conn_raw, server_hostname="192.168.1.50", session=fake_session
    )


def test_upload_file_success(tmp_path: Path, fake_settings: PrinterSettings, monkeypatch: pytest.MonkeyPatch):
    import ssl

    local_file = tmp_path / "test.3mf"
    local_file.write_bytes(b"PK\x03\x04 fake 3mf content")

    calls: list[tuple[Any, ...]] = []

    class MockImplicitFTPS:
        def __init__(self, context=None, timeout=60):
            calls.append(("init", context, timeout))
            assert context.verify_mode == ssl.CERT_NONE
            assert not context.check_hostname

        def connect(self, host, port, timeout):
            calls.append(("connect", host, port, timeout))

        def login(self, user, passwd):
            calls.append(("login", user, passwd))

        def prot_p(self):
            calls.append(("prot_p",))

        def storbinary(self, cmd, f):
            calls.append(("storbinary", cmd, f.read()))

        def quit(self):
            calls.append(("quit",))

        def close(self):
            calls.append(("close",))

    monkeypatch.setattr("bambu_mcp.printer.ftps.ImplicitFTP_TLS", MockImplicitFTPS)

    upload_file(fake_settings, local_file, "remote_model.3mf", timeout=45)

    assert ("connect", "192.168.1.50", 990, 45) in calls
    assert ("login", "bblp", "SuperSecret123") in calls
    assert ("prot_p",) in calls
    assert any(c[0] == "storbinary" and c[1] == "STOR remote_model.3mf" and b"fake 3mf" in c[2] for c in calls)
    assert ("close",) in calls


def test_upload_file_access_code_sanitized_on_error(
    tmp_path: Path, fake_settings: PrinterSettings, monkeypatch: pytest.MonkeyPatch
):
    local_file = tmp_path / "test.3mf"
    local_file.write_bytes(b"dummy")

    class FailingFTPS:
        def __init__(self, context=None, timeout=60):
            pass

        def connect(self, host, port, timeout):
            raise ConnectionRefusedError(f"Rejected password {fake_settings.access_code} for IP {host}")

        def close(self):
            pass

    monkeypatch.setattr("bambu_mcp.printer.ftps.ImplicitFTP_TLS", FailingFTPS)

    with pytest.raises(PrinterConnectionError) as exc_info:
        upload_file(fake_settings, local_file, "model.3mf")

    err_text = str(exc_info.value)
    assert fake_settings.access_code not in err_text
    assert "***" in err_text


# ---------------------------------------------------------------------------
# 9. start_print server tool & confirmation flow
# ---------------------------------------------------------------------------


def _create_mock_job(
    workdir: Path,
    job_id: str = "20261024-123456-abcdef12",
    three_mf_name: str = "cube.3mf",
    slot_mapping: list[dict[str, Any]] | None = None,
    predicted_seconds: int = 1200,
    filament_grams: float = 25.5,
) -> Path:
    jobs_dir = workdir / "jobs"
    job_dir = jobs_dir / job_id
    job_dir.mkdir(parents=True, exist_ok=True)

    result_json = {
        "sliced_plates": [
            {
                "plate_id": 1,
                "total_predication": predicted_seconds,
                "filaments": [{"total_used_g": filament_grams}],
            }
        ]
    }
    (job_dir / "result.json").write_text(json.dumps(result_json))

    job_info = {
        "three_mf_name": three_mf_name,
        "slot_mapping": slot_mapping if slot_mapping is not None else [],
    }
    (job_dir / "job_info.json").write_text(json.dumps(job_info))

    three_mf_path = job_dir / three_mf_name
    with zipfile.ZipFile(three_mf_path, "w") as zf:
        zf.writestr("Metadata/plate_1.gcode", "; dummy gcode")

    return job_dir


def test_slot_to_tray_mapping_helpers():
    from bambu_mcp.server import _parse_slot_to_tray_index, _sanitize_job_name

    assert _parse_slot_to_tray_index("A1") == 0
    assert _parse_slot_to_tray_index("A2") == 1
    assert _parse_slot_to_tray_index("A4") == 3
    assert _parse_slot_to_tray_index("B1") == 4
    assert _parse_slot_to_tray_index("B4") == 7
    assert _parse_slot_to_tray_index("C1") == 8
    assert _parse_slot_to_tray_index("D4") == 15
    assert _parse_slot_to_tray_index(3) == 3
    assert _parse_slot_to_tray_index("3") == 3

    assert _sanitize_job_name("cube.3mf") == "cube.gcode.3mf"
    assert _sanitize_job_name("my part (1).3mf") == "my_part__1_.gcode.3mf"
    assert _sanitize_job_name("a" * 100 + ".3mf") == ("a" * 50) + ".gcode.3mf"
    assert _sanitize_job_name("///") == "job.gcode.3mf"


def test_server_start_print_switch_off(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.delenv("BAMBU_ALLOW_COMMANDS", raising=False)
    workdir = tmp_path / "workdir"
    monkeypatch.setenv("BAMBU_MCP_WORKDIR", str(workdir))
    job_dir = _create_mock_job(workdir)

    res = server.start_print(str(job_dir))
    assert res == {
        "sent": False,
        "error": "commands disabled: set BAMBU_ALLOW_COMMANDS=1 in the environment",
    }


def test_server_start_print_storage_validation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fake_settings: PrinterSettings
):
    monkeypatch.setenv("BAMBU_ALLOW_COMMANDS", "1")
    monkeypatch.setattr(server, "resolve_printer_settings", lambda: fake_settings)
    workdir = tmp_path / "workdir"
    monkeypatch.setenv("BAMBU_MCP_WORKDIR", str(workdir))
    job_dir = _create_mock_job(workdir)

    with pytest.raises(ValueError, match="Invalid storage"):
        server.start_print(str(job_dir), storage="invalid_storage")


def test_server_start_print_confirmation_gate_false(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fake_settings: PrinterSettings
):
    monkeypatch.setenv("BAMBU_ALLOW_COMMANDS", "1")
    monkeypatch.setattr(server, "resolve_printer_settings", lambda: fake_settings)
    monkeypatch.setattr(
        server,
        "read_report",
        lambda s, timeout=20.0: {"gcode_state": "IDLE", "sdcard": True},
    )

    workdir = tmp_path / "workdir"
    monkeypatch.setenv("BAMBU_MCP_WORKDIR", str(workdir))
    slots = [{"slot": "A1"}, {"slot": "A4"}]
    job_dir = _create_mock_job(
        workdir,
        three_mf_name="my_box.3mf",
        slot_mapping=slots,
        predicted_seconds=1800,
        filament_grams=35.0,
    )

    def fail_upload(*args, **kwargs):
        raise AssertionError("upload_file must NOT be called when confirmed_by_user=False")

    def fail_send(*args, **kwargs):
        raise AssertionError("send_command must NOT be called when confirmed_by_user=False")

    monkeypatch.setattr(server, "upload_file", fail_upload)
    monkeypatch.setattr(server, "upload_file_tunnel6000", fail_upload)
    monkeypatch.setattr(server, "send_command", fail_send)

    res = server.start_print(str(job_dir), confirmed_by_user=False)
    assert res["sent"] is False
    assert res["needs_confirmation"] is True
    summary = res["summary"]
    assert summary["job_3mf_name"] == "my_box.3mf"
    assert summary["plate"] == 1
    assert summary["slot_mapping"] == slots
    assert summary["ams_mapping"] == [0, 3]
    assert summary["use_ams"] is True
    assert summary["estimated_time_seconds"] == 1800
    assert summary["filament_grams"] == 35.0
    assert summary["current_printer_state"] == "IDLE"
    assert summary["transport"] == "sdcard"
    assert summary["bed_type"] == "auto"
    assert "Ask the user: is the bed empty and clean? Show this summary and a camera frame; call again with confirmed_by_user=true only after an explicit yes in this conversation." in summary["instruction"]


def test_server_start_print_precondition_rejects_running(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fake_settings: PrinterSettings
):
    monkeypatch.setenv("BAMBU_ALLOW_COMMANDS", "1")
    monkeypatch.setattr(server, "resolve_printer_settings", lambda: fake_settings)
    monkeypatch.setattr(
        server,
        "read_report",
        lambda s, timeout=20.0: {"gcode_state": "RUNNING", "sdcard": True},
    )

    workdir = tmp_path / "workdir"
    monkeypatch.setenv("BAMBU_MCP_WORKDIR", str(workdir))
    job_dir = _create_mock_job(workdir)

    def fail_upload(*args, **kwargs):
        raise AssertionError("upload_file must NOT be called when precondition fails")

    def fail_send(*args, **kwargs):
        raise AssertionError("send_command must NOT be called when precondition fails")

    monkeypatch.setattr(server, "upload_file", fail_upload)
    monkeypatch.setattr(server, "upload_file_tunnel6000", fail_upload)
    monkeypatch.setattr(server, "send_command", fail_send)

    res = server.start_print(str(job_dir), confirmed_by_user=True)
    assert res["sent"] is False
    assert res["state_before"] == "RUNNING"
    assert "RUNNING" in res["error"]


def test_server_start_print_success_with_ams_sdcard_ftps(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fake_settings: PrinterSettings
):
    monkeypatch.setenv("BAMBU_ALLOW_COMMANDS", "1")
    monkeypatch.setattr(server, "resolve_printer_settings", lambda: fake_settings)

    call_count = 0

    def mock_read_report(s, timeout=20.0):
        nonlocal call_count
        call_count += 1
        if call_count <= 2:
            return {"gcode_state": "IDLE", "sdcard": True}
        return {"gcode_state": "PREPARE", "sdcard": True}

    monkeypatch.setattr(server, "read_report", mock_read_report)
    monkeypatch.setattr("time.sleep", lambda s: None)

    uploaded: list[tuple[Any, ...]] = []
    sent: list[dict[str, Any]] = []

    monkeypatch.setattr(server, "upload_file", lambda s, path, rname, timeout=60: uploaded.append((path, rname)))
    monkeypatch.setattr(server, "send_command", lambda s, payload, timeout=10: sent.append(payload))

    workdir = tmp_path / "workdir"
    monkeypatch.setenv("BAMBU_MCP_WORKDIR", str(workdir))
    slots = [{"slot": "A1"}, {"slot": "A4"}, {"slot": "B1"}]
    job_dir = _create_mock_job(workdir, three_mf_name="Complex Part (1).3mf", slot_mapping=slots)
    result_path = job_dir / "result.json"
    metadata = {"presets_used": {"process": "fine"}, "process_overrides": {"layer_height": 0.12},
                "filament_info": [{"material": "PLA"}]}
    result_path.write_text(json.dumps({**json.loads(result_path.read_text()), **metadata}))

    res = server.start_print(str(job_dir), confirmed_by_user=True, plate=1)

    assert res["sent"] is True
    assert res["command"] == "project_file"
    assert res["file"] == "Complex_Part__1_.gcode.3mf"
    from bambu_mcp.supervisor.journal import Journal
    marker = Journal(workdir / "supervisor").read_events()[-1]
    assert marker["kind"] == "own_command"
    assert marker["data"]["command"] == "start_print"
    assert marker["data"]["source"] == "mcp"
    assert marker["data"]["job_dir"] == str(job_dir)
    assert marker["data"]["file"] == res["file"]
    for key, value in metadata.items():
        assert marker["data"][key] == value
    assert res["plate"] == 1
    assert res["state_before"] == "IDLE"
    assert res["state_after"] == "PREPARE"
    assert res["use_ams"] is True
    assert res["ams_mapping"] == [0, 3, 4]
    assert res["transport"] == "sdcard"
    assert len(uploaded) == 1
    assert uploaded[0][1] == "Complex_Part__1_.gcode.3mf"
    assert len(sent) == 1
    assert sent[0]["print"]["command"] == "project_file"
    assert sent[0]["print"]["ams_mapping"] == [0, 3, 4]
    assert sent[0]["print"]["ams_mapping2"] == [
        {"ams_id": 0, "slot_id": 0},
        {"ams_id": 0, "slot_id": 3},
        {"ams_id": 1, "slot_id": 0},
    ]
    assert sent[0]["print"]["use_ams"] is True
    assert sent[0]["print"]["url"] == "ftp://Complex_Part__1_.gcode.3mf"
    assert sent[0]["print"]["bed_leveling"] is True
    assert sent[0]["print"]["md5"] == "from_sd_card"


def test_server_start_print_p2s_emmc_tunnel6000(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fake_settings: PrinterSettings
):
    """P2S printer: sdcard=False, fun2='00000001' (bit 0 set).

    Must upload via port 6000 tunnel and start print with brtc://emmc/<name>.
    """
    monkeypatch.setenv("BAMBU_ALLOW_COMMANDS", "1")
    monkeypatch.setattr(server, "resolve_printer_settings", lambda: fake_settings)

    call_count = 0

    def mock_read_report(s, timeout=20.0):
        nonlocal call_count
        call_count += 1
        if call_count <= 2:
            return {"gcode_state": "IDLE", "sdcard": False, "fun2": "1"}
        return {"gcode_state": "RUNNING", "sdcard": False, "fun2": "1"}

    monkeypatch.setattr(server, "read_report", mock_read_report)
    monkeypatch.setattr("time.sleep", lambda s: None)

    ftps_uploads: list[Any] = []
    emmc_uploads: list[tuple[Any, ...]] = []
    sent_commands: list[dict[str, Any]] = []

    monkeypatch.setattr(server, "upload_file", lambda s, p, r, timeout=60: ftps_uploads.append((p, r)))
    monkeypatch.setattr(
        server,
        "upload_file_tunnel6000",
        lambda s, p, r, storage="emmc", timeout=60: emmc_uploads.append((p, r, storage)),
    )
    monkeypatch.setattr(server, "send_command", lambda s, payload, timeout=10: sent_commands.append(payload))

    workdir = tmp_path / "workdir"
    monkeypatch.setenv("BAMBU_MCP_WORKDIR", str(workdir))
    job_dir = _create_mock_job(workdir, three_mf_name="p2s_model.3mf", slot_mapping=[{"slot": "A1"}])

    res = server.start_print(str(job_dir), confirmed_by_user=True)

    assert res["sent"] is True
    assert res["transport"] == "emmc"
    assert res["file"] == "p2s_model.gcode.3mf"
    assert len(ftps_uploads) == 0, "FTPS upload must NOT be called for eMMC target"
    assert len(emmc_uploads) == 1
    assert emmc_uploads[0][1] == "p2s_model.gcode.3mf"
    assert emmc_uploads[0][2] == "emmc"

    assert len(sent_commands) == 1
    p_cmd = sent_commands[0]["print"]
    assert p_cmd["url"] == "brtc://emmc/p2s_model.gcode.3mf"
    assert p_cmd["file"] == "p2s_model.gcode.3mf"
    assert p_cmd["subtask_name"] == "p2s_model"
    assert p_cmd["md5"] == "from_sd_card"


def test_server_start_print_no_sdcard_no_fun2_clears_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fake_settings: PrinterSettings
):
    """When printer has no SD card and fun2 bit 0 is not set, return clear error."""
    monkeypatch.setenv("BAMBU_ALLOW_COMMANDS", "1")
    monkeypatch.setattr(server, "resolve_printer_settings", lambda: fake_settings)
    monkeypatch.setattr(
        server,
        "read_report",
        lambda s, timeout=20.0: {"gcode_state": "IDLE", "sdcard": False, "fun2": "0"},
    )

    workdir = tmp_path / "workdir"
    monkeypatch.setenv("BAMBU_MCP_WORKDIR", str(workdir))
    job_dir = _create_mock_job(workdir)

    res = server.start_print(str(job_dir), confirmed_by_user=True)
    assert res["sent"] is False
    assert "no sd card" in res["error"].lower()
    assert "emmc" in res["error"].lower()


def test_fun2_parsing_and_determine_transport():
    assert server.parse_fun2(None) == 0
    assert server.parse_fun2(0) == 0
    assert server.parse_fun2(1) == 1
    assert server.parse_fun2("1") == 1
    assert server.parse_fun2("0x1") == 1
    assert server.parse_fun2("00000001") == 1
    assert server.parse_fun2("00000002") == 2
    assert server.parse_fun2("invalid") == 0

    # sdcard = True -> sdcard
    t, err = server.determine_transport({"sdcard": True, "fun2": "0"})
    assert t == "sdcard"
    assert err is None

    # sdcard = False, fun2 bit 0 set -> emmc
    t, err = server.determine_transport({"sdcard": False, "fun2": "1"})
    assert t == "emmc"
    assert err is None

    # sdcard = False, fun2 bit 0 NOT set -> None, error
    t, err = server.determine_transport({"sdcard": False, "fun2": "2"})
    assert t is None
    assert "no sd card" in err.lower()

    # User override
    t, err = server.determine_transport({"sdcard": True}, storage_override="emmc")
    assert t == "emmc"
    assert err is None

    t, err = server.determine_transport({"sdcard": False}, storage_override="sdcard")
    assert t == "sdcard"
    assert err is None


def test_bed_type_resolution_from_3mf_and_slice_result(tmp_path: Path):
    workdir = tmp_path / "workdir"
    workdir.mkdir()
    three_mf = workdir / "test.3mf"

    # Create 3MF containing Metadata/project_settings.config with curr_bed_type
    with zipfile.ZipFile(three_mf, "w") as z:
        cfg = {"curr_bed_type": "Textured PEI Plate"}
        z.writestr("Metadata/project_settings.config", json.dumps(cfg))

    resolved = server._resolve_job_bed_type(three_mf, {})
    assert resolved == "textured_plate"

    # Fallback to slice_data["bed_type"]
    empty_3mf = workdir / "empty.3mf"
    with zipfile.ZipFile(empty_3mf, "w") as z:
        z.writestr("dummy.txt", "dummy")

    resolved_slice = server._resolve_job_bed_type(empty_3mf, {"bed_type": "High Temp Plate"})
    assert resolved_slice == "hot_plate"

    # Fallback to auto
    assert server._resolve_job_bed_type(empty_3mf, {}) == "auto"


def test_server_start_print_success_without_ams(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fake_settings: PrinterSettings
):
    monkeypatch.setenv("BAMBU_ALLOW_COMMANDS", "1")
    monkeypatch.setattr(server, "resolve_printer_settings", lambda: fake_settings)

    call_count = 0

    def mock_read_report(s, timeout=20.0):
        nonlocal call_count
        call_count += 1
        if call_count <= 2:
            return {"gcode_state": "FINISH", "sdcard": True}
        return {"gcode_state": "RUNNING", "sdcard": True}

    monkeypatch.setattr(server, "read_report", mock_read_report)
    monkeypatch.setattr("time.sleep", lambda s: None)

    sent: list[dict[str, Any]] = []
    monkeypatch.setattr(server, "upload_file", lambda s, path, rname, timeout=60: None)
    monkeypatch.setattr(server, "send_command", lambda s, payload, timeout=10: sent.append(payload))

    workdir = tmp_path / "workdir"
    monkeypatch.setenv("BAMBU_MCP_WORKDIR", str(workdir))
    job_dir = _create_mock_job(workdir, three_mf_name="simple.3mf", slot_mapping=[])

    res = server.start_print(str(job_dir), confirmed_by_user=True)

    assert res["sent"] is True
    assert res["use_ams"] is False
    assert res["ams_mapping"] == []
    assert "no slot mapping" in res["note"].lower()
    assert sent[0]["print"]["use_ams"] is False
    assert sent[0]["print"]["ams_mapping"] == []
    assert sent[0]["print"]["ams_mapping2"] == []




def test_build_project_file_exact_payload_emmc_and_ftp():
    from bambu_mcp.printer.commands import build_project_file

    p = build_project_file("a.gcode.3mf", plate=1, ams_mapping=[3], use_ams=True,
                           storage="emmc", bed_type="Textured PEI Plate", sequence_id=20001)
    assert p == {"print": {
        "sequence_id": "20001", "command": "project_file", "param": "Metadata/plate_1.gcode",
        "project_id": "0", "profile_id": "0", "task_id": "0", "subtask_id": "0",
        "subtask_name": "a", "file": "a.gcode.3mf", "url": "brtc://emmc/a.gcode.3mf",
        "md5": "from_sd_card", "bed_type": "textured_plate", "bed_leveling": True,
        "flow_cali": False, "vibration_cali": False, "layer_inspect": True, "timelapse": False,
        "use_ams": True, "ams_mapping": [3], "ams_mapping2": [{"ams_id": 0, "slot_id": 3}],
        "auto_bed_leveling": 1, "cfg": "0", "extrude_cali_flag": 0, "nozzle_offset_cali": 0}}
    q = build_project_file("a.gcode.3mf", storage="sdcard", sequence_id=1)["print"]
    assert q["url"] == "ftp://a.gcode.3mf" and q["bed_type"] == "auto"
    assert q["ams_mapping"] == [] and q["ams_mapping2"] == []


@pytest.mark.parametrize("after_upload", ["RUNNING", "PREPARE", "PAUSE", "UNKNOWN", None, "unreachable"])
def test_start_print_rechecks_state_after_upload_before_sending(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fake_settings: PrinterSettings, after_upload
):
    monkeypatch.setenv("BAMBU_ALLOW_COMMANDS", "1")
    monkeypatch.setattr(server, "resolve_printer_settings", lambda: fake_settings)
    workdir = tmp_path / "workdir"
    monkeypatch.setenv("BAMBU_MCP_WORKDIR", str(workdir))
    job_dir = _create_mock_job(workdir)
    events = []

    def report(*args, **kwargs):
        events.append("read")
        if events == ["read"]:
            return {"gcode_state": "IDLE", "sdcard": True}
        if after_upload == "unreachable":
            raise RuntimeError("connection lost")
        return {"gcode_state": after_upload, "sdcard": True}

    monkeypatch.setattr(server, "read_report", report)
    monkeypatch.setattr(server, "upload_file", lambda *args, **kwargs: events.append("upload"))
    monkeypatch.setattr(server, "send_command", lambda *args, **kwargs: events.append("send"))
    monkeypatch.setattr(server.time, "sleep", lambda *args: None)

    result = server.start_print(str(job_dir), confirmed_by_user=True)
    assert result["sent"] is False
    assert "after upload" in result["error"]
    assert events == ["read", "upload", "read"]


@pytest.mark.parametrize("change", ["color", "filament_id", "empty", "missing", "matching"])
def test_start_print_rechecks_ams_identity_after_upload(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fake_settings: PrinterSettings, change
):
    monkeypatch.setenv("BAMBU_ALLOW_COMMANDS", "1")
    monkeypatch.setattr(server, "resolve_printer_settings", lambda: fake_settings)
    workdir = tmp_path / "workdir"
    monkeypatch.setenv("BAMBU_MCP_WORKDIR", str(workdir))
    job_dir = _create_mock_job(workdir, slot_mapping=[{"slot": "A1", "filament_id": "GFG99", "color": "#161616"}])
    tray = {"id": "0", "tray_type": "PETG", "tray_info_idx": "GFG99", "tray_color": "161616FF"}
    if change == "color":
        tray["tray_color"] = "FFFFFFFF"
    elif change == "filament_id":
        tray["tray_info_idx"] = "GFA00"
    elif change == "empty":
        tray["tray_type"] = ""
    report = {"gcode_state": "IDLE", "sdcard": True, "ams": {"ams": [{"id": "0", "tray": [] if change == "missing" else [tray]}]}}
    events = []
    monkeypatch.setattr(server, "read_report", lambda *args, **kwargs: events.append("read") or report)
    monkeypatch.setattr(server, "upload_file", lambda *args, **kwargs: events.append("upload"))
    monkeypatch.setattr(server, "send_command", lambda *args, **kwargs: events.append("send") or {"state_after": "PREPARE"})
    monkeypatch.setattr(server.time, "sleep", lambda *args: None)

    result = server.start_print(str(job_dir), confirmed_by_user=True)
    assert result["sent"] is (change == "matching")
    assert events == ["read", "upload", "read"] + (["send"] if change == "matching" else [])
    if change != "matching":
        assert "after upload" in result["error"]


def test_start_print_disabled_during_upload_never_sends(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fake_settings: PrinterSettings
):
    monkeypatch.setenv("BAMBU_ALLOW_COMMANDS", "1")
    monkeypatch.setattr(server, "resolve_printer_settings", lambda: fake_settings)
    workdir = tmp_path / "workdir"
    monkeypatch.setenv("BAMBU_MCP_WORKDIR", str(workdir))
    job_dir = _create_mock_job(workdir)
    events = []
    monkeypatch.setattr(server, "read_report", lambda *args, **kwargs: {"gcode_state": "IDLE", "sdcard": True})

    def upload(*args, **kwargs):
        events.append("upload")
        monkeypatch.setenv("BAMBU_ALLOW_COMMANDS", "0")

    monkeypatch.setattr(server, "upload_file", upload)
    monkeypatch.setattr(server, "send_command", lambda *args, **kwargs: events.append("send"))
    result = server.start_print(str(job_dir), confirmed_by_user=True)
    assert result["sent"] is False
    assert "commands disabled during upload" in result["error"]
    assert events == ["upload"]
