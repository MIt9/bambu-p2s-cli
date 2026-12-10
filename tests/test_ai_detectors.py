"""Tests for Bambu printer AI detectors (xcam / cfg decode, set_ai_detector tool, and payload building)."""

import json
from unittest.mock import MagicMock
import pytest

from bambu_mcp import server
from bambu_mcp.printer import (
    ERROR_CODE_MEANINGS,
    PrinterSettings,
    build_xcam_control_set,
    decode_xcam_cfg,
    parse_ai_detectors,
)
from tests.test_commands import FakeMQTTClient


@pytest.fixture
def fake_settings() -> PrinterSettings:
    return PrinterSettings(ip="192.168.1.100", serial="01P00A123456789", access_code="12345678")


# ---------------------------------------------------------------------------
# 1. Bitfield cfg decoding
# ---------------------------------------------------------------------------


def test_decode_xcam_cfg_8089015():
    """8089015 decodes to all enabled, all medium sensitivity."""
    decoded = decode_xcam_cfg(8089015)
    assert decoded["spaghetti_detector"] == {"enabled": True, "sensitivity": "medium"}
    assert decoded["pileup_detector"] == {"enabled": True, "sensitivity": "medium"}
    assert decoded["clump_detector"] == {"enabled": True, "sensitivity": "medium"}
    assert decoded["airprint_detector"] == {"enabled": True, "sensitivity": "medium"}
    assert decoded["fod"] == {"enabled": True}
    assert decoded["displacement"] == {"enabled": True}


def test_decode_xcam_cfg_synthetic_bits_and_levels():
    """Verify each bit and sensitivity level independently."""
    # Test spaghetti_detector (bit 7, sensitivity bits 8-9: 0=low, 1=medium, 2=high)
    assert decode_xcam_cfg(0)["spaghetti_detector"] == {"enabled": False, "sensitivity": "low"}
    assert decode_xcam_cfg(1 << 7)["spaghetti_detector"] == {"enabled": True, "sensitivity": "low"}
    assert decode_xcam_cfg((1 << 7) | (1 << 8))["spaghetti_detector"] == {"enabled": True, "sensitivity": "medium"}
    assert decode_xcam_cfg((1 << 7) | (2 << 8))["spaghetti_detector"] == {"enabled": True, "sensitivity": "high"}

    # Test pileup_detector (bit 10, sensitivity bits 11-12)
    assert decode_xcam_cfg(0)["pileup_detector"] == {"enabled": False, "sensitivity": "low"}
    assert decode_xcam_cfg(1 << 10)["pileup_detector"] == {"enabled": True, "sensitivity": "low"}
    assert decode_xcam_cfg((1 << 10) | (1 << 11))["pileup_detector"] == {"enabled": True, "sensitivity": "medium"}
    assert decode_xcam_cfg((1 << 10) | (2 << 11))["pileup_detector"] == {"enabled": True, "sensitivity": "high"}

    # Test clump_detector (bit 13, sensitivity bits 14-15)
    assert decode_xcam_cfg(0)["clump_detector"] == {"enabled": False, "sensitivity": "low"}
    assert decode_xcam_cfg(1 << 13)["clump_detector"] == {"enabled": True, "sensitivity": "low"}
    assert decode_xcam_cfg((1 << 13) | (1 << 14))["clump_detector"] == {"enabled": True, "sensitivity": "medium"}
    assert decode_xcam_cfg((1 << 13) | (2 << 14))["clump_detector"] == {"enabled": True, "sensitivity": "high"}

    # Test airprint_detector (bit 16, sensitivity bits 17-18)
    assert decode_xcam_cfg(0)["airprint_detector"] == {"enabled": False, "sensitivity": "low"}
    assert decode_xcam_cfg(1 << 16)["airprint_detector"] == {"enabled": True, "sensitivity": "low"}
    assert decode_xcam_cfg((1 << 16) | (1 << 17))["airprint_detector"] == {"enabled": True, "sensitivity": "medium"}
    assert decode_xcam_cfg((1 << 16) | (2 << 17))["airprint_detector"] == {"enabled": True, "sensitivity": "high"}

    # Test FOD (bit 21) and displacement (bit 22)
    assert decode_xcam_cfg(0)["fod"] == {"enabled": False}
    assert decode_xcam_cfg(1 << 21)["fod"] == {"enabled": True}
    assert decode_xcam_cfg(0)["displacement"] == {"enabled": False}
    assert decode_xcam_cfg(1 << 22)["displacement"] == {"enabled": True}


def test_parse_ai_detectors_live_sample():
    """Decode real Bambu xcam dictionary with cfg and direct boolean flags."""
    raw_sample = {
        "allow_skip_parts": False,
        "buildplate_marker_detector": True,
        "cfg": 8089015,
        "first_layer_inspector": True,
        "halt_print_sensitivity": "medium",
        "print_halt": True,
        "printing_monitor": True,
        "spaghetti_detector": True,
    }
    result = parse_ai_detectors(raw_sample)

    assert set(result.keys()) == {"detectors", "raw"}
    assert "xcam" not in result
    assert "spaghetti_detector" not in result
    assert result["raw"] == raw_sample
    detectors = result["detectors"]
    assert detectors["spaghetti_detector"] == {"enabled": True, "sensitivity": "medium"}
    assert detectors["pileup_detector"] == {"enabled": True, "sensitivity": "medium"}
    assert detectors["clump_detector"] == {"enabled": True, "sensitivity": "medium"}
    assert detectors["airprint_detector"] == {"enabled": True, "sensitivity": "medium"}
    assert detectors["printing_monitor"] == {"enabled": True}
    assert detectors["first_layer_inspector"] == {"enabled": True}
    assert detectors["buildplate_marker_detector"] == {"enabled": True}
    assert detectors["plate_offset_switch"] == {"enabled": None}
    assert detectors["fod"] == {"enabled": True}
    assert detectors["displacement"] == {"enabled": True}


def test_parse_ai_detectors_missing_and_none():
    """Missing modules from both raw xcam and cfg yield enabled: None (unknown)."""
    empty_result = parse_ai_detectors({})
    assert set(empty_result.keys()) == {"detectors", "raw"}
    assert empty_result["raw"] == {}
    for mod in (
        "spaghetti_detector",
        "pileup_detector",
        "clump_detector",
        "airprint_detector",
        "printing_monitor",
        "first_layer_inspector",
        "buildplate_marker_detector",
        "plate_offset_switch",
        "fod",
        "displacement",
    ):
        assert empty_result["detectors"][mod] == {"enabled": None}

    # Explicit False is preserved and not None
    false_result = parse_ai_detectors({"plate_offset_switch": False})
    assert false_result["detectors"]["plate_offset_switch"] == {"enabled": False}


# ---------------------------------------------------------------------------
# 2. Payload builder exact dicts
# ---------------------------------------------------------------------------


def test_build_xcam_control_set_exact_dicts():
    """Verify exact payload dicts for modules with and without sensitivity levels."""
    # Module with levels: halt_print_sensitivity included
    p1 = build_xcam_control_set("spaghetti_detector", True, "medium", sequence_id=101)
    assert p1 == {
        "xcam": {
            "command": "xcam_control_set",
            "sequence_id": "101",
            "module_name": "spaghetti_detector",
            "control": True,
            "enable": True,
            "print_halt": True,
            "halt_print_sensitivity": "medium",
        }
    }

    # Module with levels: disabled state with low sensitivity
    p2 = build_xcam_control_set("pileup_detector", False, "low", sequence_id=102)
    assert p2 == {
        "xcam": {
            "command": "xcam_control_set",
            "sequence_id": "102",
            "module_name": "pileup_detector",
            "control": False,
            "enable": False,
            "print_halt": True,
            "halt_print_sensitivity": "low",
        }
    }

    # Module with levels: sensitivity is required (no default)
    with pytest.raises(ValueError, match="requires sensitivity"):
        build_xcam_control_set("clump_detector", True, None, sequence_id=103)

    # Module without levels: halt_print_sensitivity must be omitted
    p4 = build_xcam_control_set("first_layer_inspector", True, sequence_id=104)
    assert p4 == {
        "xcam": {
            "command": "xcam_control_set",
            "sequence_id": "104",
            "module_name": "first_layer_inspector",
            "control": True,
            "enable": True,
            "print_halt": True,
        }
    }
    assert "halt_print_sensitivity" not in p4["xcam"]

    # Other modules without levels
    p5 = build_xcam_control_set("printing_monitor", False, sequence_id=105)
    assert "halt_print_sensitivity" not in p5["xcam"]
    assert p5["xcam"]["control"] is False
    assert p5["xcam"]["enable"] is False


# ---------------------------------------------------------------------------
# 3. Payload builder and tool validation errors
# ---------------------------------------------------------------------------


def test_build_xcam_control_set_validation_errors():
    """Verify validation errors on invalid module name, invalid sensitivity, or level on level-less module."""
    with pytest.raises(ValueError, match="Invalid module_name"):
        build_xcam_control_set("unknown_detector", True)

    with pytest.raises(ValueError, match="Invalid sensitivity"):
        build_xcam_control_set("spaghetti_detector", True, sensitivity="ultra_high")

    with pytest.raises(ValueError, match="does not have sensitivity levels"):
        build_xcam_control_set("first_layer_inspector", True, sensitivity="medium")

    with pytest.raises(ValueError, match="does not have sensitivity levels"):
        build_xcam_control_set("buildplate_marker_detector", True, sensitivity="high")


# ---------------------------------------------------------------------------
# 4. MCP Tools: get_ai_detectors & set_ai_detector
# ---------------------------------------------------------------------------


def test_server_get_ai_detectors_read_only(monkeypatch: pytest.MonkeyPatch, fake_settings: PrinterSettings):
    """get_ai_detectors operates without command switch and returns decoded detectors + raw xcam."""
    monkeypatch.delenv("BAMBU_ALLOW_COMMANDS", raising=False)
    monkeypatch.setattr(server, "_require_printer_settings", lambda: fake_settings)

    mock_report = {
        "xcam": {
            "cfg": 8089015,
            "first_layer_inspector": True,
            "printing_monitor": True,
            "buildplate_marker_detector": True,
            "spaghetti_detector": True,
        }
    }
    monkeypatch.setattr(server, "read_report", lambda s, timeout=20.0: mock_report)

    res = server.get_ai_detectors()
    assert "detectors" in res
    assert "raw" in res
    assert res["raw"] == mock_report["xcam"]
    assert res["detectors"]["spaghetti_detector"]["enabled"] is True
    assert res["detectors"]["spaghetti_detector"]["sensitivity"] == "medium"
    assert res["detectors"]["first_layer_inspector"]["enabled"] is True


def test_server_set_ai_detector_switch_off(monkeypatch: pytest.MonkeyPatch):
    """set_ai_detector returns standard disabled response when BAMBU_ALLOW_COMMANDS != 1."""
    for val in (None, "", "0", "false"):
        if val is None:
            monkeypatch.delenv("BAMBU_ALLOW_COMMANDS", raising=False)
        else:
            monkeypatch.setenv("BAMBU_ALLOW_COMMANDS", val)

        res = server.set_ai_detector("spaghetti_detector", True, "medium")
        assert res == {
            "sent": False,
            "error": "commands disabled: set BAMBU_ALLOW_COMMANDS=1 in the environment",
        }


def test_server_set_ai_detector_switch_on(monkeypatch: pytest.MonkeyPatch, fake_settings: PrinterSettings):
    """set_ai_detector sends command, watches post-publish push_status, and confirms via cfg."""
    monkeypatch.setenv("BAMBU_ALLOW_COMMANDS", "1")
    monkeypatch.setattr(server, "resolve_printer_settings", lambda: fake_settings)
    monkeypatch.setattr(server, "_require_printer_settings", lambda: fake_settings)

    fake_client = FakeMQTTClient(
        auto_ack=False,
        auto_push={
            "print": {
                "command": "push_status",
                "gcode_state": "RUNNING",
                "xcam": {
                    "cfg": 8089015,
                    "spaghetti_detector": True,
                    "first_layer_inspector": True,
                },
            }
        },
    )

    import bambu_mcp.printer.commands as cmd_mod

    monkeypatch.setattr(cmd_mod, "create_mqtt_client", lambda s: fake_client)
    monkeypatch.setattr(
        server,
        "read_report",
        lambda s, timeout=20.0: {
            "xcam": {
                "cfg": 8089015,
                "spaghetti_detector": True,
                "first_layer_inspector": True,
            }
        },
    )

    res = server.set_ai_detector("spaghetti_detector", True, "medium")
    assert res["sent"] is True
    assert res["command"] == "set_ai_detector"
    assert res["confirmed"] is True
    assert "note" not in res
    assert "ack" not in res
    assert "detector_state" not in res
    assert "raw" not in res
    assert set(res.keys()) == {"sent", "command", "confirmed", "detectors"}
    assert res["detectors"]["spaghetti_detector"] == {"enabled": True, "sensitivity": "medium"}

    # Check published message payload
    assert len(fake_client.published_messages) == 1
    topic, raw_payload, qos = fake_client.published_messages[0]
    assert topic == f"device/{fake_settings.serial}/request"
    assert qos == 1
    parsed = json.loads(raw_payload)
    assert parsed["xcam"]["command"] == "xcam_control_set"
    assert parsed["xcam"]["module_name"] == "spaghetti_detector"
    assert parsed["xcam"]["control"] is True
    assert parsed["xcam"]["enable"] is True
    assert parsed["xcam"]["print_halt"] is True
    assert parsed["xcam"]["halt_print_sensitivity"] == "medium"


def test_server_set_ai_detector_confirmed_when_push_carries_new_cfg(
    monkeypatch: pytest.MonkeyPatch, fake_settings: PrinterSettings
):
    """Confirmation succeeds when a post-publish push_status carries the new cfg bitfield."""
    monkeypatch.setenv("BAMBU_ALLOW_COMMANDS", "1")
    monkeypatch.setattr(server, "resolve_printer_settings", lambda: fake_settings)
    monkeypatch.setattr(server, "_require_printer_settings", lambda: fake_settings)

    # Printer starts at medium (8089015) and transitions to high (8089303) on publish
    # cfg delta +288: bit 5 (+32) toggles with bit 8 (+256), halt_print_sensitivity is stale
    fake_client = FakeMQTTClient(
        auto_ack=False,
        auto_push={
            "print": {
                "command": "push_status",
                "gcode_state": "RUNNING",
                "xcam": {
                    "cfg": 8089303,
                    "halt_print_sensitivity": "medium",  # Stale field from printer; cfg is source of truth
                    "spaghetti_detector": True,
                },
            }
        },
    )

    import bambu_mcp.printer.commands as cmd_mod

    monkeypatch.setattr(cmd_mod, "create_mqtt_client", lambda s: fake_client)
    monkeypatch.setattr(
        server,
        "read_report",
        lambda s, timeout=20.0: {
            "xcam": {
                "cfg": 8089015,
                "spaghetti_detector": True,
            }
        },
    )

    res = server.set_ai_detector("spaghetti_detector", True, "high")
    assert res["sent"] is True
    assert res["command"] == "set_ai_detector"
    assert res["confirmed"] is True
    assert "note" not in res
    assert set(res.keys()) == {"sent", "command", "confirmed", "detectors"}
    assert res["detectors"]["spaghetti_detector"] == {"enabled": True, "sensitivity": "high"}


def test_server_set_ai_detector_not_confirmed_on_timeout(
    monkeypatch: pytest.MonkeyPatch, fake_settings: PrinterSettings
):
    """When the printer does not report the requested cfg within collect_timeout, confirmed is False with a note."""
    monkeypatch.setenv("BAMBU_ALLOW_COMMANDS", "1")
    monkeypatch.setattr(server, "resolve_printer_settings", lambda: fake_settings)
    monkeypatch.setattr(server, "_require_printer_settings", lambda: fake_settings)

    # Printer keeps old cfg 8089015 (medium), never transitions to high
    fake_client = FakeMQTTClient(
        auto_ack=False,
        auto_push={
            "print": {
                "command": "push_status",
                "gcode_state": "RUNNING",
                "xcam": {
                    "cfg": 8089015,
                    "spaghetti_detector": True,
                },
            }
        },
    )

    import bambu_mcp.printer.commands as cmd_mod

    monkeypatch.setattr(cmd_mod, "create_mqtt_client", lambda s: fake_client)
    monkeypatch.setattr(
        server,
        "read_report",
        lambda s, timeout=20.0: {
            "xcam": {
                "cfg": 8089015,
                "spaghetti_detector": True,
            }
        },
    )

    res = server.set_ai_detector("spaghetti_detector", True, "high", collect_timeout=0.05)
    assert res["sent"] is True
    assert res["command"] == "set_ai_detector"
    assert res["confirmed"] is False
    assert "note" in res
    assert "printer did not report the requested state within" in res["note"]
    assert set(res.keys()) == {"sent", "command", "confirmed", "note", "detectors"}
    assert res["detectors"]["spaghetti_detector"]["sensitivity"] == "medium"


def test_server_set_ai_detector_pushes_before_publish_ignored(
    monkeypatch: pytest.MonkeyPatch, fake_settings: PrinterSettings
):
    """Pushes arriving before publish are ignored for confirmation."""
    monkeypatch.setenv("BAMBU_ALLOW_COMMANDS", "1")
    monkeypatch.setattr(server, "resolve_printer_settings", lambda: fake_settings)
    monkeypatch.setattr(server, "_require_printer_settings", lambda: fake_settings)

    class PrePublishPushClient(FakeMQTTClient):
        def subscribe(self, topic: str, qos: int = 0) -> tuple[int, int]:
            res = super().subscribe(topic, qos)
            # Push arrives before publish with the target cfg 8089303 (high)
            if self.on_message:
                pre_push = {
                    "print": {
                        "command": "push_status",
                        "gcode_state": "RUNNING",
                        "xcam": {
                            "cfg": 8089303,
                            "spaghetti_detector": True,
                        },
                    }
                }
                self.on_message(self, None, MagicMock(payload=json.dumps(pre_push).encode()))
            return res

        def publish(self, topic: str, payload: str, qos: int = 0):
            self.published_messages.append((topic, payload, qos))
            # After publish, printer sends old cfg 8089015 (medium)
            if self.on_message:
                post_push = {
                    "print": {
                        "command": "push_status",
                        "gcode_state": "RUNNING",
                        "xcam": {
                            "cfg": 8089015,
                            "spaghetti_detector": True,
                        },
                    }
                }
                self.on_message(self, None, MagicMock(payload=json.dumps(post_push).encode()))
            return cmd_mod.FakeMessageInfo() if hasattr(cmd_mod, "FakeMessageInfo") else FakeMQTTClient.publish(self, topic, payload, qos)

    fake_client = PrePublishPushClient(auto_ack=False)

    import bambu_mcp.printer.commands as cmd_mod

    monkeypatch.setattr(cmd_mod, "create_mqtt_client", lambda s: fake_client)
    monkeypatch.setattr(
        server,
        "read_report",
        lambda s, timeout=20.0: {
            "xcam": {
                "cfg": 8089015,
                "spaghetti_detector": True,
            }
        },
    )

    res = server.set_ai_detector("spaghetti_detector", True, "high", collect_timeout=0.05)
    assert res["sent"] is True
    assert res["confirmed"] is False
    assert "printer did not report the requested state within" in res["note"]
    assert res["detectors"]["spaghetti_detector"]["sensitivity"] == "medium"


def test_server_set_ai_detector_module_not_in_cfg_or_raw(
    monkeypatch: pytest.MonkeyPatch, fake_settings: PrinterSettings
):
    """Modules not present in cfg or raw (enabled: None) yield confirmed: None with a note."""
    monkeypatch.setenv("BAMBU_ALLOW_COMMANDS", "1")
    monkeypatch.setattr(server, "resolve_printer_settings", lambda: fake_settings)
    monkeypatch.setattr(server, "_require_printer_settings", lambda: fake_settings)

    fake_client = FakeMQTTClient(
        auto_ack=False,
        auto_push={
            "print": {
                "command": "push_status",
                "gcode_state": "RUNNING",
                "xcam": {
                    "cfg": 8089015,
                    "spaghetti_detector": True,
                    # plate_offset_switch is absent from cfg and raw
                },
            }
        },
    )

    import bambu_mcp.printer.commands as cmd_mod

    monkeypatch.setattr(cmd_mod, "create_mqtt_client", lambda s: fake_client)

    res = server.set_ai_detector("plate_offset_switch", True, collect_timeout=0.05)
    assert res["sent"] is True
    assert res["command"] == "set_ai_detector"
    assert res["confirmed"] is None
    assert "note" in res
    assert "confirmation impossible" in res["note"].lower()
    assert set(res.keys()) == {"sent", "command", "confirmed", "note", "detectors"}
    assert res["detectors"]["plate_offset_switch"] == {"enabled": None}


def test_command_ack_collector_xcam_plain_dicts():
    """Verify CommandAckCollector directly with plain dicts for xcam confirmation."""
    import bambu_mcp.printer.commands as cmd_mod

    target_mod = "spaghetti_detector"
    target_enabled = True
    target_sens = "high"

    def confirm_fn(push_data):
        if "xcam" not in push_data:
            return False
        parsed = cmd_mod.parse_ai_detectors(push_data.get("xcam")).get("detectors", {})
        mod = parsed.get(target_mod)
        return (
            isinstance(mod, dict)
            and mod.get("enabled") == target_enabled
            and mod.get("sensitivity") == target_sens
        )

    collector = cmd_mod.CommandAckCollector(
        "01P00A123456789",
        {"12345"},
        expect_ack=False,
        confirm_fn=confirm_fn,
    )

    # 1. Pre-publish push with matching cfg 8089303 must NOT confirm
    pre_push = {
        "print": {
            "command": "push_status",
            "xcam": {"cfg": 8089303},
        }
    }
    collector.feed(pre_push)
    assert collector.confirmed is False
    assert collector.done.is_set() is False
    assert collector.has_post_ack_push is False

    # 2. Mark published
    collector.mark_published()

    # 3. Post-publish push with old cfg 8089015 must NOT confirm
    post_push_old = {
        "print": {
            "command": "push_status",
            "xcam": {"cfg": 8089015},
        }
    }
    collector.feed(post_push_old)
    assert collector.confirmed is False
    assert collector.done.is_set() is False
    assert collector.has_post_ack_push is True

    # 4. Post-publish push with matching cfg 8089303 MUST confirm immediately
    post_push_new = {
        "print": {
            "command": "push_status",
            "xcam": {"cfg": 8089303},
        }
    }
    collector.feed(post_push_new)
    assert collector.confirmed is True
    assert collector.done.is_set() is True


def test_server_set_ai_detector_validation_errors(monkeypatch: pytest.MonkeyPatch, fake_settings: PrinterSettings):
    """Validation errors on set_ai_detector reject before network activity with {"sent": False, "error": ...}."""
    monkeypatch.setenv("BAMBU_ALLOW_COMMANDS", "1")
    monkeypatch.setattr(server, "resolve_printer_settings", lambda: fake_settings)

    r1 = server.set_ai_detector("bogus_module", True)
    assert r1["sent"] is False
    assert "Invalid module_name" in r1["error"]

    r2 = server.set_ai_detector("spaghetti_detector", True, "ludicrous")
    assert r2["sent"] is False
    assert "Invalid sensitivity" in r2["error"]

    r3 = server.set_ai_detector("printing_monitor", True, "low")
    assert r3["sent"] is False
    assert "does not have sensitivity levels" in r3["error"]


def test_server_set_ai_detector_preserves_current_sensitivity(
    monkeypatch: pytest.MonkeyPatch, fake_settings: PrinterSettings
):
    """When sensitivity is None for module with levels, set_ai_detector preserves current sensitivity."""
    monkeypatch.setenv("BAMBU_ALLOW_COMMANDS", "1")
    monkeypatch.setattr(server, "resolve_printer_settings", lambda: fake_settings)
    monkeypatch.setattr(server, "_require_printer_settings", lambda: fake_settings)

    fake_client = FakeMQTTClient(
        auto_ack=True,
        auto_push={
            "print": {
                "command": "push_status",
                "gcode_state": "RUNNING",
                "xcam": {
                    "cfg": 8089015,
                    "spaghetti_detector": True,
                },
            }
        },
    )

    import bambu_mcp.printer.commands as cmd_mod

    monkeypatch.setattr(cmd_mod, "create_mqtt_client", lambda s: fake_client)
    monkeypatch.setattr(
        server,
        "read_report",
        lambda s, timeout=20.0: {
            "xcam": {
                "cfg": 8089015,
                "spaghetti_detector": True,
            }
        },
    )

    res = server.set_ai_detector("spaghetti_detector", True, None)
    assert res["sent"] is True
    assert len(fake_client.published_messages) == 1
    _, raw_payload, _ = fake_client.published_messages[0]
    parsed = json.loads(raw_payload)
    assert parsed["xcam"]["halt_print_sensitivity"] == "medium"


def test_server_set_ai_detector_unknown_sensitivity(
    monkeypatch: pytest.MonkeyPatch, fake_settings: PrinterSettings
):
    """When sensitivity is None and current sensitivity is unknown, set_ai_detector returns sent=False with error."""
    monkeypatch.setenv("BAMBU_ALLOW_COMMANDS", "1")
    monkeypatch.setattr(server, "resolve_printer_settings", lambda: fake_settings)
    monkeypatch.setattr(server, "_require_printer_settings", lambda: fake_settings)

    monkeypatch.setattr(server, "read_report", lambda s, timeout=20.0: {"xcam": {}})

    res = server.set_ai_detector("spaghetti_detector", True, None)
    assert res["sent"] is False
    assert "Current sensitivity for 'spaghetti_detector' is unknown" in res["error"]


def test_error_code_meanings_table():
    """Verify known error meanings table."""
    assert ERROR_CODE_MEANINGS.get("0300400C") == "Друк скасовано."
