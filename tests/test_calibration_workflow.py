"""Tests for Telegram Closed-Loop Photo Calibration workflow and parameter overrides."""

import json
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from bambu_mcp import analysis, server
from bambu_mcp.analysis import load_triangles
from bambu_mcp.supervisor.calibration_workflow import (
    CALIBRATION_MENU_KEYBOARD,
    CalibrationSession,
    CalibrationWorkflow,
    get_test_model_bytes,
)
from bambu_mcp.supervisor.journal import Journal
from bambu_mcp.supervisor.telegram import TelegramBot


@pytest.fixture
def bot_and_workflow(tmp_path, monkeypatch):
    monkeypatch.setenv("BAMBU_MCP_WORKDIR", str(tmp_path / "workdir"))
    journal = Journal(tmp_path / "supervisor")
    journal.bind_first_owner(12345)
    bot = TelegramBot("123456:FAKE_TOKEN_FOR_CALIB", journal)
    messages = []
    callback_answers = []

    def fake_send_message(chat_id, text, reply_markup=None):
        msg = {"chat_id": chat_id, "text": text, "reply_markup": reply_markup}
        messages.append(msg)
        return {"ok": True, "result": {"message_id": len(messages)}}

    def fake_answer_callback(query_id, text=""):
        callback_answers.append((query_id, text))
        return {"ok": True}

    bot.send_message = fake_send_message
    bot.answer_callback_query = fake_answer_callback
    bot.download_document = MagicMock(return_value=b"\xff\xd8\xff\xe0" + b"\x00" * 100)

    # Mock print_workflow
    mock_pw = MagicMock()
    mock_pw._drafts = {}
    mock_pw.backend.ams.return_value = [{"label": "A1", "material": "PETG", "color": "#FF0000"}]
    bot.print_workflow = mock_pw

    return bot, bot.calibration_workflow, mock_pw, messages, callback_answers, tmp_path / "workdir"


def test_test_model_stl_generation():
    """Verify built-in test models produce valid, parseable STL bytes."""
    for test_type in ("cube", "first_layer", "retraction"):
        stl_bytes, fname = get_test_model_bytes(test_type)
        assert len(stl_bytes) > 84
        assert fname.endswith(".stl")

        # Parse with analysis load_triangles
        import tempfile
        with tempfile.NamedTemporaryFile(suffix=".stl") as tmp:
            tmp.write(stl_bytes)
            tmp.flush()
            tris = load_triangles(tmp.name)
            assert len(tris) > 0


def test_retraction_model_has_two_crossbars_and_open_gaps(tmp_path):
    stl_bytes, _ = get_test_model_bytes("retraction")
    path = tmp_path / "retraction.stl"
    path.write_bytes(stl_bytes)
    triangles = load_triangles(path)
    bridge_vertices = [vertex for triangle in triangles
                       if max(point[0] for point in triangle) - min(point[0] for point in triangle) > 20
                       and min(point[2] for point in triangle) > 1
                       for vertex in triangle]
    heights = {round(vertex[2], 1) for vertex in bridge_vertices}
    assert heights == {8.0, 8.8, 17.0, 17.8}


def test_calibrate_command_menu(bot_and_workflow):
    """Test /calibrate command displays menu with test options and cancel."""
    bot, calib_wf, mock_pw, messages, callback_answers, _ = bot_and_workflow
    bot.process_update({"message": {"chat": {"id": 12345, "type": "private"}, "text": "/calibrate"}})

    assert len(messages) == 1
    last_msg = messages[-1]
    assert "Калібрування 3D-друку" in last_msg["text"]
    assert "Калібрувальний кубик" in last_msg["text"]
    keyboard = last_msg["reply_markup"]["inline_keyboard"]
    callbacks = [btn["callback_data"] for row in keyboard for btn in row]
    assert "calib:test:cube" in callbacks
    assert "calib:test:first_layer" in callbacks
    assert "calib:test:retraction" in callbacks
    assert "calib:close" in callbacks


def test_calibrate_close_callback(bot_and_workflow):
    """Test calib:close callback cancels calibration menu."""
    bot, calib_wf, mock_pw, messages, callback_answers, _ = bot_and_workflow
    bot.process_update({
        "callback_query": {
            "id": "q1",
            "from": {"id": 12345},
            "message": {"message_id": 1, "chat": {"id": 12345, "type": "private"}},
            "data": "calib:close",
        }
    })
    assert any(a[0] == "q1" and "скасовано" in a[1].lower() for a in callback_answers)
    assert not calib_wf.has_active_calibration(12345)


def test_start_cube_test_dispatches_to_print_workflow(bot_and_workflow):
    """Test selecting cube test loads virtual document into print_workflow and sets active session."""
    bot, calib_wf, mock_pw, messages, callback_answers, _ = bot_and_workflow

    bot.process_update({
        "callback_query": {
            "id": "q2",
            "from": {"id": 12345},
            "message": {"message_id": 1, "chat": {"id": 12345, "type": "private"}},
            "data": "calib:test:cube",
        }
    })

    # Assert active calibration session
    assert calib_wf.has_active_calibration(12345)
    session = calib_wf._sessions[12345]
    assert session.test_type == "cube"
    assert session.material == "PETG"

    # Assert print_workflow.receive_document was called
    mock_pw.receive_document.assert_called_once()
    call_args = mock_pw.receive_document.call_args
    assert call_args[0][0] == 12345
    doc_meta = call_args[0][1]
    assert doc_meta["file_name"] == "calib_cube_20mm.stl"
    assert doc_meta["calibration_type"] == "cube"
    assert doc_meta["file_id"].startswith("virtual:calib_")
    assert doc_meta["file_id"] in bot._virtual_files
    assert call_args[1]["private"] is True


def test_start_first_layer_and_retraction_tests(bot_and_workflow):
    """Test first_layer and retraction test triggers."""
    bot, calib_wf, mock_pw, messages, callback_answers, _ = bot_and_workflow

    bot.process_update({
        "callback_query": {
            "id": "q3",
            "from": {"id": 12345},
            "message": {"message_id": 1, "chat": {"id": 12345, "type": "private"}},
            "data": "calib:test:first_layer",
        }
    })
    assert calib_wf._sessions[12345].test_type == "first_layer"
    assert mock_pw.receive_document.call_args[0][1]["file_name"] == "calib_first_layer.stl"

    bot.process_update({
        "callback_query": {
            "id": "q4",
            "from": {"id": 12345},
            "message": {"message_id": 1, "chat": {"id": 12345, "type": "private"}},
            "data": "calib:test:retraction",
        }
    })
    assert calib_wf._sessions[12345].test_type == "retraction"
    assert mock_pw.receive_document.call_args[0][1]["file_name"] == "calib_retraction.stl"


@patch("bambu_mcp.supervisor.vision.evaluate_calibration")
def test_photo_calibration_analysis_and_apply(mock_eval, bot_and_workflow):
    """Test full cycle: test launch -> photo submission -> vision evaluation -> apply overrides."""
    bot, calib_wf, mock_pw, messages, callback_answers, workdir = bot_and_workflow

    # 1. Start cube test
    bot.process_update({
        "callback_query": {
            "id": "q_start",
            "from": {"id": 12345},
            "message": {"message_id": 1, "chat": {"id": 12345, "type": "private"}},
            "data": "calib:test:cube",
        }
    })
    assert calib_wf.has_active_calibration(12345)

    # 2. Mock AI vision output with realistic deltas
    mock_eval.return_value = {
        "verdict": "needs_adjustment",
        "reason": "Виявлено надлишок матеріалу на верхніх шарах кубика та легке розширення кутів.",
        "flow_ratio_delta": -0.04,
        "k_factor": 0.032,
        "bed_temperature_delta": 5.0,
        "nozzle_temperature_delta": -5.0,
        "overhang_fan_speed_delta": 10.0,
        "bridge_speed_delta": -25.0,
        "confidence": 0.95,
    }

    # 3. User sends photo
    photo_update = {
        "message": {
            "chat": {"id": 12345, "type": "private"},
            "from": {"id": 12345},
            "photo": [{"file_id": "photo_123", "file_size": 1024}],
            "caption": "фото готового кубика",
        }
    }
    bot.process_update(photo_update)

    # Check status message with inline analyze button
    status_msg = next((m for m in messages if "📸 Отримано фото (1/3)" in m["text"]), None)
    assert status_msg is not None
    analyze_btn = status_msg["reply_markup"]["inline_keyboard"][0][0]
    assert analyze_btn["text"] == "🔍 Проаналізувати (1 фото)"
    assert analyze_btn["callback_data"] == "calib:analyze"

    # User clicks analyze button
    bot.process_update({
        "callback_query": {
            "id": "q_analyze",
            "from": {"id": 12345},
            "message": {"message_id": 2, "chat": {"id": 12345, "type": "private"}},
            "data": analyze_btn["callback_data"],
        }
    })

    # Wait for background evaluation
    calib_wf._executor.shutdown(wait=True)

    # Check analysis result message
    analysis_msg = next((m for m in messages if "Результати аналізу калібрування" in m["text"]), None)
    assert analysis_msg is not None
    assert "Flow Ratio (потік): `0.98` -0.04" in analysis_msg["text"]
    assert "K-Factor (Pressure Advance): *`0.0320`*" in analysis_msg["text"]
    assert "Температура столу: `+5°C`" in analysis_msg["text"]
    assert "Температура сопла: `255°C` -5 → нова: *`250°C`*" in analysis_msg["text"]
    assert "Обдув нависань/мостів: `90%` +10 → новий: *`100%`*" in analysis_msg["text"]
    assert "Швидкість мостів: `50 мм/с` -25 → нова: *`25 мм/с`*" in analysis_msg["text"]
    assert "PETG" in analysis_msg["text"]

    # Verify buttons
    buttons = analysis_msg["reply_markup"]["inline_keyboard"]
    apply_btn = next((b for row in buttons for b in row if "calib:apply:" in b["callback_data"]), None)
    reject_btn = next((b for row in buttons for b in row if "calib:reject:" in b["callback_data"]), None)
    assert apply_btn is not None
    assert reject_btn is not None
    assert "PETG" in apply_btn["text"]

    # 4. Click Apply
    bot.process_update({
        "callback_query": {
            "id": "q_apply",
            "from": {"id": 12345},
            "message": {"message_id": 2, "chat": {"id": 12345, "type": "private"}},
            "data": apply_btn["callback_data"],
        }
    })

    # Verify parameters were persisted to calibration_overrides.json
    overrides_file = workdir / "calibration_overrides.json"
    assert overrides_file.is_file()
    saved = json.loads(overrides_file.read_text(encoding="utf-8"))
    assert "PETG" in saved
    petg_calib = saved["PETG"]
    assert petg_calib["filament_flow_ratio"] == 0.94  # 0.98 - 0.04
    assert petg_calib["k_value"] == 0.032
    assert petg_calib["hot_plate_temp"] == 75
    assert petg_calib["nozzle_temperature"] == 250
    assert petg_calib["overhang_fan_speed"] == 100
    assert petg_calib["filament_bridge_speed"] == 25

    # Check confirmation message sent to user
    confirm_msg = messages[-1]
    assert "✅ Параметри успішно збережено для *PETG*" in confirm_msg["text"]
    assert "Наступні друки цим пластиком використовуватимуть оновлені налаштування" in confirm_msg["text"]


@patch("bambu_mcp.supervisor.vision.evaluate_calibration")
def test_photo_calibration_reject(mock_eval, bot_and_workflow):
    """Test rejecting calibration proposal leaves calibration_overrides unchanged."""
    bot, calib_wf, mock_pw, messages, callback_answers, workdir = bot_and_workflow

    from bambu_mcp.supervisor.calibration_workflow import CalibrationSession
    calib_wf._sessions[12345] = CalibrationSession(chat_id=12345, test_type="cube", material="PETG")
    mock_eval.return_value = {
        "verdict": "needs_adjustment",
        "reason": "Роздуті кути.",
        "flow_ratio_delta": 0.0,
        "k_factor": 0.045,
        "bed_temperature_delta": 0.0,
        "overhang_fan_speed_delta": 0.0,
        "bridge_speed_delta": 0.0,
        "confidence": 0.9,
    }

    bot.process_update({
        "message": {
            "chat": {"id": 12345, "type": "private"},
            "from": {"id": 12345},
            "photo": [{"file_id": "photo_456", "file_size": 2048}],
        }
    })
    status_msg = next((m for m in messages if "📸 Отримано фото (1/3)" in m["text"]), None)
    assert status_msg is not None
    analyze_btn = status_msg["reply_markup"]["inline_keyboard"][0][0]
    bot.process_update({
        "callback_query": {
            "id": "q_analyze2",
            "from": {"id": 12345},
            "message": {"message_id": 2, "chat": {"id": 12345, "type": "private"}},
            "data": analyze_btn["callback_data"],
        }
    })
    calib_wf._executor.shutdown(wait=True)

    analysis_msg = next((m for m in messages if "Результати аналізу калібрування" in m["text"]), None)
    reject_btn = next((b for row in analysis_msg["reply_markup"]["inline_keyboard"] for b in row if "calib:reject:" in b["callback_data"]))

    bot.process_update({
        "callback_query": {
            "id": "q_rej",
            "from": {"id": 12345},
            "message": {"message_id": 2, "chat": {"id": 12345, "type": "private"}},
            "data": reject_btn["callback_data"],
        }
    })

    assert any("відхилено" in m["text"].lower() for m in messages)
    assert not (workdir / "calibration_overrides.json").exists()


def test_calibration_overrides_matching_and_persistence(tmp_path, monkeypatch):
    """Test save_calibration_overrides, load_calibration_overrides, and find_calibration_for_preset."""
    workdir = tmp_path / "workdir"
    monkeypatch.setenv("BAMBU_MCP_WORKDIR", str(workdir))

    # Save overrides for "Generic PETG 333"
    server.save_calibration_overrides(
        "Generic PETG 333",
        {"filament_flow_ratio": 0.98, "k_value": 0.032},
        workdir=workdir,
    )

    loaded = server.load_calibration_overrides(workdir=workdir)
    assert "Generic PETG 333" in loaded
    assert loaded["Generic PETG 333"]["filament_flow_ratio"] == 0.98
    assert loaded["Generic PETG 333"]["k_value"] == 0.032

    # Match exact
    calib = server.find_calibration_for_preset("Generic PETG 333", loaded)
    assert calib is not None
    assert calib["filament_flow_ratio"] == 0.98

    # Match preset with @BBL nozzle suffix
    calib_nozzle = server.find_calibration_for_preset("Generic PETG 333 @BBL P2S", loaded)
    assert calib_nozzle is not None
    assert calib_nozzle["k_value"] == 0.032

    # Match material fallback
    calib_mat = server.find_calibration_for_preset("Generic PETG @BBL P2S", loaded)
    assert calib_mat is not None


def test_analysis_recommend_picks_up_calibration_overrides(tmp_path, monkeypatch):
    """Test analysis.recommend incorporates saved calibration overrides for the filament type."""
    workdir = tmp_path / "workdir"
    monkeypatch.setenv("BAMBU_MCP_WORKDIR", str(workdir))

    server.save_calibration_overrides(
        "PETG",
        {"filament_flow_ratio": 0.95, "k_value": 0.034, "hot_plate_temp": 75,
         "overhang_fan_speed": 100, "filament_bridge_speed": 25},
        workdir=workdir,
    )

    analysis_data = {
        "overhang_area_mm2": 0.0,
        "overhang_ratio": 0.0,
        "contact_ratio": 1.0,
        "bed_contact_area_mm2": 400.0,
        "aspect_ratio": 1.0,
        "fits_bed": True,
        "bottom_gap_area_mm2": 0.0,
        "bottom_gap_range": None,
    }

    rec = analysis.recommend(analysis_data, filament_type="Generic PETG @BBL P2S")
    assert "calibration_overrides" in rec
    assert rec["calibration_overrides"]["filament_flow_ratio"] == 0.95
    assert rec["calibration_overrides"]["k_value"] == 0.034
    assert any("Обдув нависань: 100%" in exp and "Мости: 25 мм/с" in exp for exp in rec["explanations"])
    assert any("Застосовано збережені калібрувальні оверрайди для Generic PETG @BBL P2S" in exp for exp in rec["explanations"])


def test_slice_model_applies_calibration_overrides_to_filament_profile(monkeypatch, tmp_path):
    """Test server.slice_model automatically picks up and writes calibration overrides into job filament profile."""
    import subprocess
    fake_profiles = tmp_path / "profiles"
    fake_profiles.mkdir()
    (fake_profiles / "machine").mkdir()
    (fake_profiles / "machine" / "1.json").write_text("{}")
    (fake_profiles / "process").mkdir()
    (fake_profiles / "process" / "1.json").write_text("{}")
    (fake_profiles / "filament").mkdir()
    (fake_profiles / "filament" / "1.json").write_text(json.dumps({"filament_flow_ratio": ["0.95"]}))

    fake_manifest = [
        {"type": "machine", "name": "Bambu Lab P2S 0.4 nozzle", "file": "machine/1.json"},
        {"type": "process", "name": "0.20mm Standard @BBL P2S", "file": "process/1.json"},
        {"type": "filament", "name": "Generic PETG 333", "file": "filament/1.json"},
    ]

    monkeypatch.setattr(server, "_get_presets", lambda refresh=False: (fake_profiles, fake_manifest))
    workdir = tmp_path / "workdir"
    monkeypatch.setenv("BAMBU_MCP_WORKDIR", str(workdir))

    # Save overrides for "Generic PETG 333" as specified in task:
    server.save_calibration_overrides(
        "Generic PETG 333",
        {"filament_flow_ratio": 0.98, "k_value": 0.032,
         "filament_bridge_speed": 25, "overhang_fan_speed": 100},
        workdir=workdir,
    )

    model = tmp_path / "cube.stl"
    model.write_text("solid")

    def mock_subprocess_run(argv, stdout=None, stderr=None, timeout=None, check=False):
        out_idx = argv.index("--outputdir")
        job_dir = Path(argv[out_idx + 1])
        (job_dir / "result.json").write_text(json.dumps({"return_code": 0, "sliced_plates": []}))
        (job_dir / "cube.3mf").write_text("dummy 3mf")
        return subprocess.CompletedProcess(argv, returncode=0, stdout=b"", stderr=b"")

    monkeypatch.setattr(subprocess, "run", mock_subprocess_run)

    res = server.slice_model(
        model_paths=[str(model)],
        machine="Bambu Lab P2S 0.4 nozzle",
        process="0.20mm Standard @BBL P2S",
        filaments=["Generic PETG 333"],
        name="cube",
    )

    assert "calibration_overrides" in res
    assert res["calibration_overrides"]["Generic PETG 333"]["filament_flow_ratio"] == 0.98
    assert res["calibration_overrides"]["Generic PETG 333"]["k_value"] == 0.032

    # Check that job_dir has the modified filament JSON with flow ratio 0.98 and pressure advance 0.032
    job_dir = Path(res["job_dir"])
    fil_files = list(job_dir.glob("filament_*.json"))
    assert len(fil_files) == 1
    fil_data = json.loads(fil_files[0].read_text())
    assert fil_data["filament_flow_ratio"] == ["0.98"]
    assert fil_data["pressure_advance"] == ["0.032"]
    assert fil_data["filament_bridge_speed"] == ["25"]
    assert fil_data["override_process_overhang_speed"] == ["1"]
    assert fil_data["overhang_fan_speed"] == ["100"]
    assert fil_data["enable_overhang_bridge_fan"] == ["1"]


@pytest.mark.parametrize(
    "base_fan,base_bridge,fan_delta,bridge_delta,expected_fan,expected_bridge",
    [(90, 50, 100, -100, 100, 25), (40, 70, -100, 100, 30, 80),
     (90, 20, -10, -25, 80, 10), (90, 50, 0, 0, None, None)],
)
def test_bridge_calibration_bounds(
    bot_and_workflow, monkeypatch, base_fan, base_bridge, fan_delta, bridge_delta,
    expected_fan, expected_bridge,
):
    _, workflow, _, messages, _, workdir = bot_and_workflow
    server.save_calibration_overrides(
        "PETG", {"overhang_fan_speed": base_fan, "filament_bridge_speed": base_bridge},
        workdir=workdir,
    )
    monkeypatch.setattr("bambu_mcp.supervisor.vision.evaluate_calibration", lambda *a, **kw: {
        "flow_ratio_delta": 0.0, "k_factor": 0.0, "bed_temperature_delta": 0.0,
        "nozzle_temperature_delta": 0.0, "overhang_fan_speed_delta": fan_delta,
        "bridge_speed_delta": bridge_delta,
    })
    frame = workdir / "bridge.jpg"
    frame.write_bytes(b"photo")
    workflow._sessions[12345] = CalibrationSession(chat_id=12345, test_type="cube", photos=[frame])
    workflow._trigger_analysis(12345)
    workflow._executor.shutdown(wait=True)
    proposal = next(iter(workflow._proposals.values()))["overrides"]
    assert proposal.get("overhang_fan_speed") == expected_fan
    assert proposal.get("filament_bridge_speed") == expected_bridge
    if fan_delta == bridge_delta == 0:
        assert not any("Обдув нависань/мостів:" in m["text"] or "Швидкість мостів:" in m["text"] for m in messages)


@patch("bambu_mcp.supervisor.vision.evaluate_calibration")
def test_multi_photo_album_auto_trigger_at_3(mock_eval, bot_and_workflow):
    """Test accumulating 3 photos (media group / album) auto-triggers batch analysis."""
    bot, calib_wf, mock_pw, messages, callback_answers, workdir = bot_and_workflow

    from bambu_mcp.supervisor.calibration_workflow import CalibrationSession
    calib_wf._sessions[12345] = CalibrationSession(chat_id=12345, test_type="cube", material="PETG")

    mock_eval.return_value = {
        "verdict": "ok",
        "reason": "Всі 3 ракурси кубика (Top, 45°, Bottom) демонструють стабільну якість.",
        "flow_ratio_delta": 0.0,
        "k_factor": 0.025,
        "bed_temperature_delta": 0.0,
        "overhang_fan_speed_delta": 0.0,
        "bridge_speed_delta": 0.0,
        "confidence": 0.98,
    }

    # Photo 1 (Top)
    bot.process_update({
        "message": {
            "chat": {"id": 12345, "type": "private"},
            "from": {"id": 12345},
            "photo": [{"file_id": "photo_top", "file_size": 1024}],
            "caption": "Top-down view",
            "media_group_id": "album_999",
        }
    })
    msg1 = [m for m in messages if "📸 Отримано фото" in m["text"]][-1]
    assert "📸 Отримано фото (1/3)" in msg1["text"]
    assert msg1["reply_markup"]["inline_keyboard"][0][0]["text"] == "🔍 Проаналізувати (1 фото)"

    # Photo 2 (45° angle)
    bot.process_update({
        "message": {
            "chat": {"id": 12345, "type": "private"},
            "from": {"id": 12345},
            "photo": [{"file_id": "photo_corner", "file_size": 2048}],
            "media_group_id": "album_999",
        }
    })
    msg2 = [m for m in messages if "📸 Отримано фото" in m["text"]][-1]
    assert "📸 Отримано фото (2/3)" in msg2["text"]
    assert msg2["reply_markup"]["inline_keyboard"][0][0]["text"] == "🔍 Проаналізувати (2 фото)"

    # Photo 3 (Bottom) -> reaches 3, should auto-trigger!
    bot.process_update({
        "message": {
            "chat": {"id": 12345, "type": "private"},
            "from": {"id": 12345},
            "photo": [{"file_id": "photo_bottom", "file_size": 4096}],
            "media_group_id": "album_999",
        }
    })
    msg3 = [m for m in messages if "📸 Отримано фото" in m["text"]][-1]
    assert "📸 Отримано фото (3/3). Запускаю аналіз..." in msg3["text"]

    # Wait for executor
    calib_wf._executor.shutdown(wait=True)

    # Verify evaluate_calibration was called with 3 frames
    mock_eval.assert_called_once()
    called_frames = mock_eval.call_args[0][0]
    assert isinstance(called_frames, list)
    assert len(called_frames) == 3

    # Check analysis result message
    res_msg = next((m for m in messages if "Результати аналізу калібрування" in m["text"]), None)
    assert res_msg is not None
    assert "Всі 3 ракурси кубика" in res_msg["text"]


@patch("bambu_mcp.supervisor.vision.evaluate_calibration")
def test_multi_photo_button_trigger_at_2(mock_eval, bot_and_workflow):
    """Test user clicking analyze button when 2 photos are accumulated."""
    bot, calib_wf, mock_pw, messages, callback_answers, workdir = bot_and_workflow

    from bambu_mcp.supervisor.calibration_workflow import CalibrationSession
    calib_wf._sessions[12345] = CalibrationSession(chat_id=12345, test_type="cube", material="PETG")

    mock_eval.return_value = {
        "verdict": "needs_adjustment",
        "reason": "Аналіз 2 фото.",
        "flow_ratio_delta": -0.02,
        "k_factor": 0.030,
        "bed_temperature_delta": 0.0,
        "overhang_fan_speed_delta": 0.0,
        "bridge_speed_delta": 0.0,
        "confidence": 0.90,
    }

    # Send 2 consecutive photos
    for fid in ("photo_a", "photo_b"):
        bot.process_update({
            "message": {
                "chat": {"id": 12345, "type": "private"},
                "from": {"id": 12345},
                "photo": [{"file_id": fid, "file_size": 1024}],
            }
        })

    msg2 = [m for m in messages if "📸 Отримано фото" in m["text"]][-1]
    assert "📸 Отримано фото (2/3)" in msg2["text"]
    btn = msg2["reply_markup"]["inline_keyboard"][0][0]
    assert btn["text"] == "🔍 Проаналізувати (2 фото)"

    # Click button
    bot.process_update({
        "callback_query": {
            "id": "q_btn2",
            "from": {"id": 12345},
            "message": {"message_id": 99, "chat": {"id": 12345, "type": "private"}},
            "data": btn["callback_data"],
        }
    })
    calib_wf._executor.shutdown(wait=True)

    mock_eval.assert_called_once()
    called_frames = mock_eval.call_args[0][0]
    assert len(called_frames) == 2


@patch("bambu_mcp.supervisor.vision.evaluate_calibration")
def test_single_photo_auto_analyze_debounce_timeout(mock_eval, bot_and_workflow):
    """Test debounce timeout automatically triggering analysis if user doesn't send more photos."""
    import time
    bot, calib_wf, mock_pw, messages, callback_answers, workdir = bot_and_workflow

    # Set very short debounce delay for testing
    calib_wf.auto_analyze_delay = 0.05

    from bambu_mcp.supervisor.calibration_workflow import CalibrationSession
    calib_wf._sessions[12345] = CalibrationSession(chat_id=12345, test_type="cube", material="PETG")

    mock_eval.return_value = {
        "verdict": "ok",
        "reason": "Автоматичний аналіз одиночного фото після таймауту.",
        "flow_ratio_delta": 0.0,
        "k_factor": 0.020,
        "bed_temperature_delta": 0.0,
        "overhang_fan_speed_delta": 0.0,
        "bridge_speed_delta": 0.0,
        "confidence": 0.92,
    }

    bot.process_update({
        "message": {
            "chat": {"id": 12345, "type": "private"},
            "from": {"id": 12345},
            "photo": [{"file_id": "single_photo", "file_size": 1024}],
        }
    })

    # Wait for debounce timer to fire
    time.sleep(0.12)
    calib_wf._executor.shutdown(wait=True)

    mock_eval.assert_called_once()
    called_frames = mock_eval.call_args[0][0]
    assert len(called_frames) == 1
    res_msg = next((m for m in messages if "Результати аналізу калібрування" in m["text"]), None)
    assert res_msg is not None
    assert "Автоматичний аналіз одиночного фото" in res_msg["text"]

