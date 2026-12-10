import json
import os
from datetime import datetime
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from bambu_mcp import server
from bambu_mcp.printer import (
    PrinterAuthError,
    PrinterConnectionError,
    PrinterSettings,
)


@pytest.fixture
def fixture_running_report():
    return {
        "print": {
            "command": "push_status",
            "msg": 0,
            "sequence_id": "2021",
            "gcode_state": "RUNNING",
            "mc_percent": 42,
            "mc_remaining_time": 71,
            "layer_num": 57,
            "total_layer_num": 136,
            "subtask_name": "cat_figurine",
            "gcode_file": "/data/Metadata/plate_1.gcode",
            "nozzle_temper": 219.8,
            "nozzle_target_temper": 220.0,
            "bed_temper": 59.9,
            "bed_target_temper": 60.0,
            "chamber_temper": 31.0,
            "spd_lvl": 2,
            "print_error": 0,
            "hms": [{"attr": 50331904, "code": 131079}],  # Formats to 0300_0100_0002_0007
            "lights_report": [{"node": "chamber_light", "mode": "on"}],
            "ams": {
                "tray_now": "1",
                "ams": [
                    {
                        "id": "0",
                        "tray": [
                            {
                                "id": "0",
                                "tray_type": "PLA",
                                "tray_sub_brands": "PLA Basic",
                                "tray_color": "FFFFFFFF",
                                "remain": 80,
                                "tray_info_idx": "GFA00",
                            },
                            {
                                "id": "1",
                                "tray_type": "PLA",
                                "tray_sub_brands": "PLA Basic",
                                "tray_color": "FF6A13FF",
                                "remain": 35,
                                "tray_info_idx": "GFA00",
                            },
                        ],
                    }
                ],
            },
            "vt_tray": {
                "id": "254",
                "tray_type": "TPU",
                "tray_sub_brands": "TPU 95A",
                "tray_color": "FF0000FF",
                "remain": -1,
            },
        }
    }


@pytest.fixture
def fixture_idle_report():
    return {
        "print": {
            "command": "push_status",
            "msg": 0,
            "sequence_id": "100",
            "gcode_state": "IDLE",
            "mc_percent": 0,
            "mc_remaining_time": 0,
            "layer_num": 0,
            "total_layer_num": 0,
            "subtask_name": "",
            "gcode_file": "",
            "nozzle_temper": 24.5,
            "nozzle_target_temper": 0.0,
            "bed_temper": 23.0,
            "bed_target_temper": 0.0,
            "chamber_temper": 22.0,
            "print_error": 0,
            "hms": [],
            "lights_report": [{"node": "chamber_light", "mode": "off"}],
            "ams": {
                "tray_now": "255",
                "ams": [
                    {
                        "id": "0",
                        "tray": [
                            {
                                "id": "0",
                                "tray_type": "PETG",
                                "tray_sub_brands": "PETG Basic",
                                "tray_color": "161616FF",
                                "remain": 90,
                                "tray_info_idx": "GFG99",
                            }
                        ],
                    }
                ],
            },
            "vt_tray": {"id": "254", "tray_type": "", "tray_color": "00000000"},
        }
    }


# ---------------------------------------------------------------------------
# 1. Realistic fixture tests
# ---------------------------------------------------------------------------


def test_get_printer_status_running(fixture_running_report, monkeypatch):
    monkeypatch.setenv("BAMBU_IP", "192.168.1.100")
    monkeypatch.setenv("BAMBU_SERIAL", "01P00A123456789")
    monkeypatch.setenv("BAMBU_ACCESS_CODE", "testaccess123")
    monkeypatch.setattr(
        server, "read_report", lambda s, timeout: fixture_running_report["print"]
    )

    result = server.get_printer_status()

    # Timestamp
    assert "observed_at" in result
    dt = datetime.fromisoformat(result["observed_at"])
    assert dt.tzinfo is not None

    # Status fields
    assert result["state"] == "RUNNING"
    assert result["progress_pct"] == 42
    assert result["layer"] == {"current": 57, "total": 136}
    assert result["remaining_minutes"] == 71
    assert result["job_name"] == "cat_figurine"
    assert result["temperatures"] == {
        "nozzle": 219.8,
        "nozzle_target": 220.0,
        "bed": 59.9,
        "bed_target": 60.0,
        "chamber": 31.0,
    }
    assert result["chamber_light"] == "on"
    assert result["errors"] == ["0300_0100_0002_0007"]

    # AMS trays
    trays = result["ams_trays"]
    assert len(trays) == 3
    assert trays[0] == {
        "label": "A1",
        "unit": 0,
        "slot": 0,
        "material": "PLA",
        "name": "PLA Basic",
        "color": "#FFFFFF",
        "remaining_pct": 80,
        "active": False,
        "filament_id": "GFA00",
        "k": None,
        "n": None,
        "cali_idx": None,
    }
    assert trays[1] == {
        "label": "A2",
        "unit": 0,
        "slot": 1,
        "material": "PLA",
        "name": "PLA Basic",
        "color": "#FF6A13",
        "remaining_pct": 35,
        "active": True,
        "filament_id": "GFA00",
        "k": None,
        "n": None,
        "cali_idx": None,
    }
    assert trays[2] == {
        "label": "Ext",
        "unit": None,
        "slot": 0,
        "material": "TPU",
        "name": "TPU 95A",
        "color": "#FF0000",
        "remaining_pct": None,
        "active": False,
        "filament_id": "",
        "k": None,
        "n": None,
        "cali_idx": None,
    }


def test_get_printer_status_idle(fixture_idle_report, monkeypatch):
    monkeypatch.setenv("BAMBU_IP", "192.168.1.100")
    monkeypatch.setenv("BAMBU_SERIAL", "01P00A123456789")
    monkeypatch.setenv("BAMBU_ACCESS_CODE", "testaccess123")
    monkeypatch.setattr(
        server, "read_report", lambda s, timeout: fixture_idle_report["print"]
    )

    result = server.get_printer_status()

    assert result["state"] == "IDLE"
    assert result["progress_pct"] == 0
    assert result["layer"] == {"current": 0, "total": 0}
    assert result["remaining_minutes"] == 0
    assert result["job_name"] is None  # empty subtask/gcode_file becomes None
    assert result["temperatures"] == {
        "nozzle": 24.5,
        "nozzle_target": 0.0,
        "bed": 23.0,
        "bed_target": 0.0,
        "chamber": 22.0,
    }
    assert result["chamber_light"] == "off"
    assert result["errors"] == []
    assert len(result["ams_trays"]) == 1
    assert result["ams_trays"][0]["label"] == "A1"


def test_get_printer_status_with_print_error(fixture_running_report, monkeypatch):
    monkeypatch.setenv("BAMBU_IP", "192.168.1.100")
    monkeypatch.setenv("BAMBU_SERIAL", "01P00A123456789")
    monkeypatch.setenv("BAMBU_ACCESS_CODE", "testaccess123")

    report_copy = dict(fixture_running_report["print"])
    report_copy["print_error"] = 50348044  # 0x0300400C

    monkeypatch.setattr(server, "read_report", lambda s, timeout: report_copy)

    result = server.get_printer_status()
    assert result["errors"] == ["0300400C (Друк скасовано.)", "0300_0100_0002_0007"]


# ---------------------------------------------------------------------------
# 2. Missing fields become null (None)
# ---------------------------------------------------------------------------


def test_get_printer_status_missing_fields_become_null(monkeypatch):
    monkeypatch.setenv("BAMBU_IP", "192.168.1.100")
    monkeypatch.setenv("BAMBU_SERIAL", "01P00A123456789")
    monkeypatch.setenv("BAMBU_ACCESS_CODE", "testaccess123")

    # Empty MQTT report
    monkeypatch.setattr(server, "read_report", lambda s, timeout: {})

    result = server.get_printer_status()

    assert result["state"] is None
    assert result["progress_pct"] is None
    assert result["layer"] == {"current": None, "total": None}
    assert result["remaining_minutes"] is None
    assert result["job_name"] is None
    assert result["temperatures"] == {
        "nozzle": None,
        "nozzle_target": None,
        "bed": None,
        "bed_target": None,
        "chamber": None,
    }
    assert result["chamber_light"] is None
    assert result["errors"] == []
    assert result["ams_trays"] == []


# ---------------------------------------------------------------------------
# 3. Error paths & configuration validation
# ---------------------------------------------------------------------------


def test_get_printer_status_not_configured(monkeypatch, tmp_path: Path):
    monkeypatch.delenv("BAMBU_IP", raising=False)
    monkeypatch.delenv("BAMBU_SERIAL", raising=False)
    monkeypatch.delenv("BAMBU_ACCESS_CODE", raising=False)
    monkeypatch.setenv("BAMBU_STUDIO_AI_HOME", str(tmp_path))

    with pytest.raises(ValueError) as excinfo:
        server.get_printer_status()

    msg = str(excinfo.value)
    assert "Printer not configured" in msg
    assert "printer_ip" in msg
    assert "serial" in msg
    assert "access_code" in msg


def test_get_printer_status_unreachable(monkeypatch):
    monkeypatch.setenv("BAMBU_IP", "192.168.1.100")
    monkeypatch.setenv("BAMBU_SERIAL", "01P00000999")
    monkeypatch.setenv("BAMBU_ACCESS_CODE", "secret_pass")

    def mock_reader(settings, timeout):
        raise PrinterConnectionError("no report from 192.168.1.100 within 20 s")

    monkeypatch.setattr(server, "read_report", mock_reader)

    with pytest.raises(RuntimeError) as excinfo:
        server.get_printer_status()

    msg = str(excinfo.value)
    assert "unreachable" in msg
    assert "192.168.1.100" in msg
    assert "01P0…999" in msg
    assert "01P00000999" not in msg
    assert "secret_pass" not in msg


def test_get_printer_status_auth_failure(monkeypatch):
    monkeypatch.setenv("BAMBU_IP", "192.168.1.100")
    monkeypatch.setenv("BAMBU_SERIAL", "01P00000999")
    monkeypatch.setenv("BAMBU_ACCESS_CODE", "wrong_code")

    def mock_reader(settings, timeout):
        raise PrinterAuthError("printer refused the connection: Not authorized")

    monkeypatch.setattr(server, "read_report", mock_reader)

    with pytest.raises(RuntimeError) as excinfo:
        server.get_printer_status()

    msg = str(excinfo.value)
    assert "authentication failed" in msg
    assert "01P0…999" in msg
    assert "wrong_code" not in msg


# ---------------------------------------------------------------------------
# 4. Security: Access code never in output or exceptions
# ---------------------------------------------------------------------------


def test_get_printer_status_secret_never_in_output_or_exceptions(
    fixture_running_report, monkeypatch
):
    SECRET_CODE = "SUPER_SECRET_LAN_CODE_98765"
    SERIAL = "01P01234999"
    monkeypatch.setenv("BAMBU_IP", "192.168.1.100")
    monkeypatch.setenv("BAMBU_SERIAL", SERIAL)
    monkeypatch.setenv("BAMBU_ACCESS_CODE", SECRET_CODE)

    # Success output
    monkeypatch.setattr(
        server, "read_report", lambda s, timeout: fixture_running_report["print"]
    )
    out = server.get_printer_status()
    out_str = json.dumps(out)
    assert SECRET_CODE not in out_str
    assert SERIAL not in out_str

    # Leaked code in connection exception is redacted
    def leak_reader(s, timeout):
        raise PrinterConnectionError(f"Leaked code {SECRET_CODE} and serial {SERIAL}")

    monkeypatch.setattr(server, "read_report", leak_reader)
    with pytest.raises(RuntimeError) as excinfo:
        server.get_printer_status()

    exc_msg = str(excinfo.value)
    assert SECRET_CODE not in exc_msg
    assert SERIAL not in exc_msg
    assert "***" in exc_msg
    assert "01P0…999" in exc_msg


# ---------------------------------------------------------------------------
# 5. Clamping timeout
# ---------------------------------------------------------------------------


def test_get_printer_status_clamping_timeout(fixture_running_report, monkeypatch):
    monkeypatch.setenv("BAMBU_IP", "192.168.1.100")
    monkeypatch.setenv("BAMBU_SERIAL", "01P00A123456789")
    monkeypatch.setenv("BAMBU_ACCESS_CODE", "access123")

    mock_reader = MagicMock(return_value=fixture_running_report["print"])
    monkeypatch.setattr(server, "read_report", mock_reader)

    # Test clamping < 1
    server.get_printer_status(timeout=-10)
    assert (
        mock_reader.call_args[1].get("timeout") == 1.0
        or mock_reader.call_args[0][1] == 1.0
    )

    # Test clamping > 60
    server.get_printer_status(timeout=999)
    assert (
        mock_reader.call_args[1].get("timeout") == 60.0
        or mock_reader.call_args[0][1] == 60.0
    )


def test_get_printer_status_with_calibration_fields(monkeypatch):
    monkeypatch.setenv("BAMBU_IP", "192.168.1.100")
    monkeypatch.setenv("BAMBU_SERIAL", "01P00A123456789")
    monkeypatch.setenv("BAMBU_ACCESS_CODE", "testaccess123")

    report = {
        "command": "push_status",
        "gcode_state": "IDLE",
        "ams": {
            "tray_now": "0",
            "ams": [
                {
                    "id": "0",
                    "tray": [
                        {
                            "id": "0",
                            "tray_type": "PLA",
                            "tray_color": "FFFFFF00",
                            "k": 0.021,
                            "n": 1.0,
                            "cali_idx": 4,
                        }
                    ],
                }
            ],
        },
    }
    monkeypatch.setattr(server, "read_report", lambda settings, timeout: report)
    res = server.get_printer_status()
    assert len(res["ams_trays"]) == 1
    assert res["ams_trays"][0]["k"] == 0.021
    assert res["ams_trays"][0]["n"] == 1.0
    assert res["ams_trays"][0]["cali_idx"] == 4


# ---------------------------------------------------------------------------
# 6. Live printer test (skipped unless BAMBU_LIVE=1)
# ---------------------------------------------------------------------------


@pytest.mark.skipif(
    os.environ.get("BAMBU_LIVE") != "1",
    reason="Live printer test skipped unless BAMBU_LIVE=1 is set",
)
def test_live_printer_status():
    result = server.get_printer_status()
    assert "observed_at" in result
    assert isinstance(result["state"], str) and len(result["state"]) > 0
    assert isinstance(result["temperatures"]["nozzle"], (int, float))
    assert isinstance(result["temperatures"]["bed"], (int, float))
    assert isinstance(result["ams_trays"], list)
    assert len(result["ams_trays"]) > 0
    for tray in result["ams_trays"]:
        assert "k" in tray
        assert "n" in tray
        assert "cali_idx" in tray
        assert tray["k"] is None or isinstance(tray["k"], float)
        assert tray["n"] is None or isinstance(tray["n"], float)
        assert tray["cali_idx"] is None or isinstance(tray["cali_idx"], int)
