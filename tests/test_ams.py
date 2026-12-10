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
    Tray,
    parse_trays,
)


@pytest.fixture
def fixture_report():
    return {
        "print": {
            "command": "push_status",
            "msg": 0,
            "sequence_id": "1",
            "gcode_state": "RUNNING",
            "mc_percent": 50,
            "ams": {
                "tray_now": "0",  # unit 0 slot 0 active
                "ams": [
                    {
                        "id": "0",
                        "tray": [
                            {
                                "id": "0",
                                "tray_type": "PETG",
                                "tray_sub_brands": "PETG Basic",
                                "tray_color": "161616FF",
                                "remain": 95,
                                "tray_info_idx": "GFG99",
                            },
                            {"id": "1"},  # empty
                            {"id": "2", "tray_type": ""},  # empty
                            {
                                "id": "3",
                                "tray_type": "PETG",
                                "tray_sub_brands": "PETG HF",
                                "tray_color": "FFFFFFFF",
                                "remain": 40,
                                "tray_info_idx": "GFG99",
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


# ---------------------------------------------------------------------------
# 1. parse_trays and label mapping tests
# ---------------------------------------------------------------------------


def test_parse_trays_and_label_mapping(fixture_report):
    print_data = fixture_report["print"]
    trays = parse_trays(print_data)

    assert len(trays) == 3

    # Slot 0: unit 0, black PETG 161616FF -> A1
    t0 = trays[0]
    assert t0.unit == 0
    assert t0.slot == 0
    assert t0.material == "PETG"
    assert t0.name == "PETG Basic"
    assert t0.color == "#161616"
    assert t0.remaining_pct == 95
    assert t0.active is True
    assert t0.filament_id == "GFG99"
    assert t0.k is None
    assert t0.n is None
    assert t0.cali_idx is None
    assert server.tray_label(t0) == "A1"

    # Slot 3: unit 0, white PETG FFFFFFFF -> A4
    t1 = trays[1]
    assert t1.unit == 0
    assert t1.slot == 3
    assert t1.material == "PETG"
    assert t1.name == "PETG HF"
    assert t1.color == "#FFFFFF"
    assert t1.remaining_pct == 40
    assert t1.active is False
    assert t1.filament_id == "GFG99"
    assert t1.k is None
    assert t1.n is None
    assert t1.cali_idx is None
    assert server.tray_label(t1) == "A4"

    # External spool: unit None -> Ext
    t2 = trays[2]
    assert t2.unit is None
    assert t2.slot == 0
    assert t2.material == "TPU"
    assert t2.name == "TPU 95A"
    assert t2.color == "#FF0000"
    assert t2.remaining_pct is None  # -1 means unknown
    assert t2.active is False
    assert t2.filament_id == ""
    assert t2.k is None
    assert t2.n is None
    assert t2.cali_idx is None
    assert server.tray_label(t2) == "Ext"


def test_tray_labels_multiple_units():
    # Unit 1 (B), Unit 2 (C), Unit 3 (D), Unit >= 128 (HT)
    t_b = Tray(unit=1, slot=2, material="PLA", name="", color="#112233", remaining_pct=50, active=False)
    assert server.tray_label(t_b) == "B3"

    t_c = Tray(unit=2, slot=0, material="PLA", name="", color="#112233", remaining_pct=50, active=False)
    assert server.tray_label(t_c) == "C1"

    t_d = Tray(unit=3, slot=3, material="PLA", name="", color="#112233", remaining_pct=50, active=False)
    assert server.tray_label(t_d) == "D4"

    t_ht = Tray(unit=128, slot=0, material="PLA", name="", color="#112233", remaining_pct=50, active=False)
    assert server.tray_label(t_ht) == "HT1"


# ---------------------------------------------------------------------------
# 2. Settings resolution tests
# ---------------------------------------------------------------------------


def test_settings_resolution_env_over_files(tmp_path: Path, monkeypatch):
    # Create config files with different values
    config_file = tmp_path / "config.json"
    config_file.write_text(json.dumps({"printer_ip": "10.0.0.1", "serial": "CONFIGSERIAL1"}))
    secrets_file = tmp_path / ".secrets.json"
    secrets_file.write_text(json.dumps({"access_code": "CONFIGCODE1"}))

    monkeypatch.setenv("BAMBU_STUDIO_AI_HOME", str(tmp_path))
    monkeypatch.setenv("BAMBU_IP", "192.168.1.99")
    monkeypatch.setenv("BAMBU_SERIAL", "ENVSERIAL12345")
    monkeypatch.setenv("BAMBU_ACCESS_CODE", "ENVCODE999")

    settings = server.resolve_printer_settings()
    assert settings.ip == "192.168.1.99"
    assert settings.serial == "ENVSERIAL12345"
    assert settings.access_code == "ENVCODE999"
    assert settings.missing() == []


def test_settings_resolution_from_tmp_home_files(tmp_path: Path, monkeypatch):
    # Clear env vars
    monkeypatch.delenv("BAMBU_IP", raising=False)
    monkeypatch.delenv("BAMBU_SERIAL", raising=False)
    monkeypatch.delenv("BAMBU_ACCESS_CODE", raising=False)

    config_file = tmp_path / "config.json"
    config_file.write_text(json.dumps({"printer_ip": "192.168.1.55", "serial": "01P00A123456789"}))
    secrets_file = tmp_path / ".secrets.json"
    secrets_file.write_text(json.dumps({"access_code": "SECRET888"}))

    monkeypatch.setenv("BAMBU_STUDIO_AI_HOME", str(tmp_path))

    settings = server.resolve_printer_settings()
    assert settings.ip == "192.168.1.55"
    assert settings.serial == "01P00A123456789"
    assert settings.access_code == "SECRET888"
    assert settings.missing() == []


def test_settings_resolution_missing_fields(tmp_path: Path, monkeypatch):
    monkeypatch.delenv("BAMBU_IP", raising=False)
    monkeypatch.delenv("BAMBU_SERIAL", raising=False)
    monkeypatch.delenv("BAMBU_ACCESS_CODE", raising=False)
    monkeypatch.setenv("BAMBU_STUDIO_AI_HOME", str(tmp_path))

    settings = server.resolve_printer_settings()
    assert settings.missing() == ["printer_ip", "serial", "access_code"]

    with pytest.raises(ValueError) as excinfo:
        server.get_ams_state()

    msg = str(excinfo.value)
    assert "Printer not configured: missing" in msg
    assert "ip (set BAMBU_IP env var" in msg
    assert "serial (set BAMBU_SERIAL env var" in msg
    assert "access_code (set BAMBU_ACCESS_CODE env var" in msg
    assert "BAMBU_STUDIO_AI_HOME" in msg


def test_settings_resolution_partial_missing(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("BAMBU_IP", "192.168.1.10")
    monkeypatch.delenv("BAMBU_SERIAL", raising=False)
    monkeypatch.delenv("BAMBU_ACCESS_CODE", raising=False)
    monkeypatch.setenv("BAMBU_STUDIO_AI_HOME", str(tmp_path))

    with pytest.raises(ValueError) as excinfo:
        server.get_ams_state()

    msg = str(excinfo.value)
    assert "serial" in msg
    assert "access_code" in msg
    assert "ip (" not in msg  # IP was present


# ---------------------------------------------------------------------------
# 3. get_ams_state monkeypatched report reader (success, unreachable, auth)
# ---------------------------------------------------------------------------


def test_get_ams_state_success(fixture_report, monkeypatch):
    monkeypatch.setenv("BAMBU_IP", "192.168.1.100")
    monkeypatch.setenv("BAMBU_SERIAL", "01P00A123456789")
    monkeypatch.setenv("BAMBU_ACCESS_CODE", "access123")

    mock_reader = MagicMock(return_value=fixture_report["print"])
    monkeypatch.setattr(server, "read_report", mock_reader)

    result = server.get_ams_state(timeout=25)

    assert mock_reader.called
    called_settings = mock_reader.call_args[0][0]
    called_timeout = mock_reader.call_args[1].get(
        "timeout",
        mock_reader.call_args[0][1] if len(mock_reader.call_args[0]) > 1 else None,
    )
    assert called_settings.ip == "192.168.1.100"
    assert called_timeout == 25.0

    assert "observed_at" in result
    # Validate ISO timestamp parse
    dt = datetime.fromisoformat(result["observed_at"])
    assert dt is not None

    trays = result["trays"]
    assert len(trays) == 3
    assert trays[0] == {
        "label": "A1",
        "unit": 0,
        "slot": 0,
        "material": "PETG",
        "name": "PETG Basic",
        "color": "#161616",
        "remaining_pct": 95,
        "active": True,
        "filament_id": "GFG99",
        "k": None,
        "n": None,
        "cali_idx": None,
    }
    assert trays[1] == {
        "label": "A4",
        "unit": 0,
        "slot": 3,
        "material": "PETG",
        "name": "PETG HF",
        "color": "#FFFFFF",
        "remaining_pct": 40,
        "active": False,
        "filament_id": "GFG99",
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


def test_get_ams_state_unreachable(monkeypatch):
    monkeypatch.setenv("BAMBU_IP", "192.168.1.100")
    monkeypatch.setenv("BAMBU_SERIAL", "01P00000999")
    monkeypatch.setenv("BAMBU_ACCESS_CODE", "secret_pass")

    def mock_reader(settings, timeout):
        raise PrinterConnectionError("no report from 192.168.1.100 within 20 s")

    monkeypatch.setattr(server, "read_report", mock_reader)

    with pytest.raises(RuntimeError) as excinfo:
        server.get_ams_state()

    msg = str(excinfo.value)
    assert "unreachable" in msg
    assert "192.168.1.100" in msg
    assert "01P0…999" in msg
    assert "01P00000999" not in msg
    assert "secret_pass" not in msg


def test_get_ams_state_auth_failure(monkeypatch):
    monkeypatch.setenv("BAMBU_IP", "192.168.1.100")
    monkeypatch.setenv("BAMBU_SERIAL", "01P00000999")
    monkeypatch.setenv("BAMBU_ACCESS_CODE", "wrong_code")

    def mock_reader(settings, timeout):
        raise PrinterAuthError("printer refused the connection: Not authorized")

    monkeypatch.setattr(server, "read_report", mock_reader)

    with pytest.raises(RuntimeError) as excinfo:
        server.get_ams_state()

    msg = str(excinfo.value)
    assert "authentication failed" in msg
    assert "01P0…999" in msg
    assert "wrong_code" not in msg


# ---------------------------------------------------------------------------
# 4. Security: Access code never appears in output or error messages
# ---------------------------------------------------------------------------


def test_access_code_never_in_output_or_exceptions(fixture_report, monkeypatch):
    SECRET_CODE = "SUPER_SECRET_LAN_CODE_98765"
    SERIAL = "01P01234999"
    monkeypatch.setenv("BAMBU_IP", "192.168.1.100")
    monkeypatch.setenv("BAMBU_SERIAL", SERIAL)
    monkeypatch.setenv("BAMBU_ACCESS_CODE", SECRET_CODE)

    # 1. Success output check
    monkeypatch.setattr(server, "read_report", lambda s, timeout: fixture_report["print"])
    out = server.get_ams_state()
    out_str = json.dumps(out)
    assert SECRET_CODE not in out_str
    assert SERIAL not in out_str

    # 2. Exception with leaked code in exception message is redacted
    def leak_reader(s, timeout):
        raise PrinterConnectionError(f"Leaked code {SECRET_CODE} and serial {SERIAL}")

    monkeypatch.setattr(server, "read_report", leak_reader)
    with pytest.raises(RuntimeError) as excinfo:
        server.get_ams_state()

    exc_msg = str(excinfo.value)
    assert SECRET_CODE not in exc_msg
    assert SERIAL not in exc_msg
    assert "***" in exc_msg
    assert "01P0…999" in exc_msg

    # 3. Auth error with leaked code is also redacted
    def leak_auth_reader(s, timeout):
        raise PrinterAuthError(f"Failed with code {SECRET_CODE}")

    monkeypatch.setattr(server, "read_report", leak_auth_reader)
    with pytest.raises(RuntimeError) as excinfo2:
        server.get_ams_state()

    exc_msg2 = str(excinfo2.value)
    assert SECRET_CODE not in exc_msg2


# ---------------------------------------------------------------------------
# 5. Clamping timeout test
# ---------------------------------------------------------------------------


def test_get_ams_state_clamping_timeout(fixture_report, monkeypatch):
    monkeypatch.setenv("BAMBU_IP", "192.168.1.100")
    monkeypatch.setenv("BAMBU_SERIAL", "01P00A123456789")
    monkeypatch.setenv("BAMBU_ACCESS_CODE", "access123")

    mock_reader = MagicMock(return_value=fixture_report["print"])
    monkeypatch.setattr(server, "read_report", mock_reader)

    # Test clamping < 1
    server.get_ams_state(timeout=-10)
    assert mock_reader.call_args[1].get("timeout") == 1.0 or mock_reader.call_args[0][1] == 1.0

    # Test clamping > 60
    server.get_ams_state(timeout=999)
    assert mock_reader.call_args[1].get("timeout") == 60.0 or mock_reader.call_args[0][1] == 60.0


def test_parse_trays_with_calibration_fields():
    report = {
        "ams": {
            "tray_now": "0",
            "ams": [
                {
                    "id": "0",
                    "tray": [
                        {
                            "id": "0",
                            "tray_type": "PLA",
                            "tray_sub_brands": "PLA Basic",
                            "tray_color": "FFFFFF00",
                            "remain": 80,
                            "k": 0.024,
                            "n": 1.05,
                            "cali_idx": 3,
                        },
                        {
                            "id": "1",
                            "tray_type": "PETG",
                            "tray_color": "000000FF",
                            "k": "0.035",
                            "n": "1.0",
                            "cali_idx": -1,
                        },
                    ],
                }
            ],
        },
        "vt_tray": {
            "id": "254",
            "tray_type": "TPU",
            "tray_color": "FF0000FF",
            "k": 0.045,
            "cali_idx": 0,
        },
    }
    trays = parse_trays(report)
    assert len(trays) == 3
    assert trays[0].k == 0.024
    assert trays[0].n == 1.05
    assert trays[0].cali_idx == 3

    assert trays[1].k == 0.035
    assert trays[1].n == 1.0
    assert trays[1].cali_idx == -1

    assert trays[2].k == 0.045
    assert trays[2].n is None
    assert trays[2].cali_idx == 0


def test_get_ams_state_with_calibration_fields(monkeypatch):
    monkeypatch.setenv("BAMBU_IP", "192.168.1.100")
    monkeypatch.setenv("BAMBU_SERIAL", "01P00A123456789")
    monkeypatch.setenv("BAMBU_ACCESS_CODE", "access123")

    calib_report = {
        "command": "push_status",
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
                            "k": 0.022,
                            "n": 1.0,
                            "cali_idx": 1,
                        }
                    ],
                }
            ],
        },
        "vt_tray": {
            "id": "254",
            "tray_type": "TPU",
            "tray_color": "FF0000FF",
        },
    }
    monkeypatch.setattr(server, "read_report", lambda settings, timeout: calib_report)
    res = server.get_ams_state()
    assert len(res["trays"]) == 2
    assert res["trays"][0]["k"] == 0.022
    assert res["trays"][0]["n"] == 1.0
    assert res["trays"][0]["cali_idx"] == 1
    assert res["trays"][1]["k"] is None
    assert res["trays"][1]["n"] is None
    assert res["trays"][1]["cali_idx"] is None


# ---------------------------------------------------------------------------
# 6. Optional live test (skipped unless BAMBU_LIVE=1)
# ---------------------------------------------------------------------------


@pytest.mark.skipif(
    os.environ.get("BAMBU_LIVE") != "1",
    reason="Live printer test skipped unless BAMBU_LIVE=1 is set",
)
def test_live_printer_connection():
    result = server.get_ams_state()
    assert "observed_at" in result
    assert "trays" in result
    assert isinstance(result["trays"], list)
    assert len(result["trays"]) > 0
    for tray in result["trays"]:
        assert "k" in tray
        assert "n" in tray
        assert "cali_idx" in tray
        assert tray["k"] is None or isinstance(tray["k"], float)
        assert tray["n"] is None or isinstance(tray["n"], float)
        assert tray["cali_idx"] is None or isinstance(tray["cali_idx"], int)
