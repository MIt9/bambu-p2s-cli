"""Preparation and Telegram routing tests; all external operations are fake."""

from collections import deque
from copy import deepcopy
import io
import json
import os
from pathlib import Path
from types import SimpleNamespace
import time

import pytest

from bambu_mcp.printer.client import PrinterSettings
from bambu_mcp import config
from bambu_mcp.printer.report import Tray, parse_status
from bambu_mcp.supervisor.daemon import SupervisorDaemon
from bambu_mcp.supervisor.journal import Journal
from bambu_mcp.supervisor.print_workflow import (
    DRAFT_TTL, MAX_DOCUMENT_BYTES, MAX_UPLOAD_STORAGE, PrintBackend, PrintWorkflow, WorkflowError, artifact_digest,
)
from bambu_mcp.supervisor.telegram import TelegramBot


class ManualExecutor:
    """Queue tasks so assertions can inspect the polling thread between operations."""

    def __init__(self):
        self.tasks = deque()

    def submit(self, operation):
        self.tasks.append(operation)

    def drain(self):
        while self.tasks:
            self.tasks.popleft()()

    def shutdown(self, *, wait=False, cancel_futures=False):
        if cancel_futures:
            self.tasks.clear()


class FakeBackend:
    def __init__(self, root):
        self.root = root
        self.trays = [{"label": "A1", "material": "PETG", "color": "#161616", "filament_id": "GFG99"},
                      {"label": "A4", "material": "PLA", "color": "#FFFFFF", "filament_id": "GFA00"}]
        self.calls = []
        self.on_prepare = None
        self.on_slice = None
        self.start_result = {"sent": True, "ack": {"result": "success"}}

    def ams(self):
        return deepcopy(self.trays)

    def prepare(self, draft):
        self.calls.append(("prepare", draft.tray["label"], draft.copies, draft.quality, draft.orientation))
        if self.on_prepare:
            self.on_prepare()
        return b"before-image", {"enable_support": True}, "Підтримки рекомендовано"

    def slice(self, draft):
        self.calls.append(("slice", draft.id))
        job = self.root / draft.id
        job.mkdir(parents=True)
        for name, data in (("model.3mf", b"fake-3mf"), ("plate_1.gcode", b"G1 X1 Y1"),
                           ("job_info.json", b"{}"), ("result.json", b"{}")):
            (job / name).write_bytes(data)
        result = {"job_dir": str(job), "three_mf": str(job / "model.3mf"),
                  "gcode_files": [str(job / "plate_1.gcode")], "predicted_seconds": 600,
                  "filament_grams": 12.5, "warnings": ["Перевірте підтримки"],
                  "slot_mapping": [{"slot": draft.tray["label"], "color": draft.tray["color"],
                                    "filament_id": draft.tray["filament_id"]}]}
        if self.on_slice:
            self.on_slice()
        return result

    def previews(self, result):
        self.calls.append(("previews", result["job_dir"]))
        return b"after-image", b"toolpath-image", {
            "status": "WARN", "checks": [{"status": "WARN", "detail": "Багато підтримок"}],
            "manual_checklist": ["Очистіть стіл", "Перевірте пластик"],
        }

    def start(self, result):
        self.calls.append(("start", result["job_dir"]))
        return self.start_result


@pytest.fixture
def workflow(tmp_path, monkeypatch):
    monkeypatch.setenv("BAMBU_ALLOW_COMMANDS", "1")
    journal = Journal(tmp_path / "supervisor")
    journal.bind_first_owner(111)
    bot = TelegramBot("workflow-test-token", journal)
    messages, photos, answers, downloads = [], [], [], []
    responses = {"message": True, "photo": True}

    def message(chat, text, reply_markup=None):
        messages.append({"chat_id": chat, "text": text, "reply_markup": reply_markup})
        return {"ok": responses["message"]}

    def photo(chat, data, caption="", reply_markup=None):
        photos.append({"chat_id": chat, "data": data, "caption": caption})
        return {"ok": responses["photo"]}

    def download(file_id, limit):
        downloads.append((file_id, limit))
        return b"solid fake\nendsolid fake"

    bot.send_message = message
    bot.send_photo = photo
    bot.answer_callback_query = lambda query, text="": answers.append((query, text)) or {"ok": True}
    bot.download_document = download
    bot.get_status_fn = lambda: parse_status({"gcode_state": "RUNNING", "subtask_name": "already-printing",
                                            "mc_remaining_time": 15})
    bot.status_observed_at_fn = time.time
    backend, executor, clock = FakeBackend(tmp_path / "jobs"), ManualExecutor(), [1000.0]
    flow = PrintWorkflow(bot, backend, clock=lambda: clock[0], executor=executor)
    bot.print_workflow = flow
    return SimpleNamespace(bot=bot, flow=flow, backend=backend, executor=executor, clock=clock,
                           messages=messages, photos=photos, answers=answers, downloads=downloads,
                           responses=responses)


def upload(ctx, *, chat=111, sender=None, chat_type="private", name="model.stl", size=100):
    ctx.bot.process_update({"message": {"chat": {"id": chat, "type": chat_type},
                                        "from": {"id": chat if sender is None else sender},
                                        "document": {"file_id": "file-1", "file_name": name, "file_size": size}}})


def test_result_photo_is_analyzed_in_background(workflow, monkeypatch):
    ctx = workflow
    calls = []
    def evaluate(model, prompt, frame, preview):
        calls.append((model, prompt, frame.read_bytes(), preview))
        return {"verdict": "failure", "confidence": 0.9, "reason": "Деформовані крила; перевірте підтримки."}
    monkeypatch.setattr("bambu_mcp.supervisor.vision.evaluate", evaluate)
    ctx.bot.process_update({"message": {"chat": {"id": 111, "type": "private"}, "from": {"id": 111},
                                       "photo": [{"file_id": "small", "file_size": 20},
                                                 {"file_id": "large", "file_size": 100}],
                                       "caption": "Результат друку"}})
    assert not calls and not ctx.downloads
    ctx.executor.drain()
    assert ctx.downloads == [("large", MAX_DOCUMENT_BYTES)]
    assert "held in a hand" in calls[0][1]
    assert "Деформовані крила" in ctx.messages[-1]["text"]
    assert not ctx.backend.calls


def test_photo_from_unknown_chat_is_not_downloaded(workflow):
    workflow.bot.process_update({"message": {"chat": {"id": 222, "type": "private"},
                                             "photo": [{"file_id": "large", "file_size": 100}]}})
    workflow.executor.drain()
    assert not workflow.downloads


def test_backend_blocks_missing_requested_supports(monkeypatch):
    from bambu_mcp import server
    from bambu_mcp.supervisor.print_workflow import PrintBackend
    monkeypatch.setattr(server, "get_plate_preview", lambda _: SimpleNamespace(data=b"plate"))
    monkeypatch.setattr(server, "get_gcode_preview", lambda _: [SimpleNamespace(data=b"paths"), {"segments": {"support": 0}}])
    with pytest.raises(WorkflowError, match="слайсер їх не створив"):
        PrintBackend().previews({"job_dir": "unused", "process_overrides": {"enable_support": True}})


def test_result_image_document_uses_saved_context_after_restart(workflow, tmp_path, monkeypatch):
    ctx = workflow
    monkeypatch.setenv("BAMBU_MCP_WORKDIR", str(tmp_path))
    preview = tmp_path / "telegram" / "old-draft" / "expected.png"
    preview.parent.mkdir(parents=True)
    preview.write_bytes(b"preview")
    ctx.bot.journal.record_event("telegram_start_result", data={"chat_id": 111, "sent": True,
                                                               "title": "F-106A.stl", "preview": str(preview)})
    calls = []
    def evaluate(model, prompt, frame, expected):
        calls.append((prompt, expected))
        return {"verdict": "failure", "confidence": 0.9, "reason": "Пошкоджена деталь"}
    monkeypatch.setattr("bambu_mcp.supervisor.vision.evaluate", evaluate)
    ctx.bot.process_update({"message": {"chat": {"id": 111, "type": "private"}, "from": {"id": 111},
                                       "document": {"file_id": "image", "file_size": 100,
                                                    "mime_type": "image/png", "file_name": "result.png"}}})
    ctx.executor.drain()
    assert calls[0][1] == preview
    assert "F-106A.stl" in calls[0][0]


def test_photo_analysis_failure_releases_busy_flag(workflow, monkeypatch):
    def fail(*args):
        raise TimeoutError()
    monkeypatch.setattr("bambu_mcp.supervisor.vision.evaluate", fail)
    workflow.flow.receive_photo(111, {"file_id": "image", "file_size": 100})
    workflow.executor.drain()
    assert not workflow.flow._busy
    assert "аналіз недоступний" in workflow.messages[-1]["text"]


def button(ctx, action, value="", *, token=None, chat=111):
    draft = ctx.flow._drafts[chat]
    return f"prep:{token or draft.token}:{action}:{value}"


def click(ctx, data, *, chat=111, sender=None, chat_type="private"):
    ctx.bot.process_update({"callback_query": {"id": "callback-1", "from": {"id": chat if sender is None else sender},
                                              "message": {"chat": {"id": chat, "type": chat_type}}, "data": data}})


def receive(ctx):
    upload(ctx)
    assert not ctx.downloads  # File retrieval is background work.
    ctx.executor.drain()
    assert ctx.flow._drafts[111].state == "options"


def ready(ctx):
    receive(ctx)
    click(ctx, button(ctx, "preview"))
    ctx.executor.drain()
    assert ctx.flow._drafts[111].state == "preview"
    click(ctx, button(ctx, "slice"))
    ctx.executor.drain()
    assert ctx.flow._drafts[111].state == "ready"


def test_upload_options_previews_slice_and_explicit_start(workflow):
    ctx = workflow
    receive(ctx)
    for action, value in (("slot", "1"), ("copies", "2"), ("quality", "fine"), ("orientation", "original")):
        click(ctx, button(ctx, action, value))
        ctx.executor.drain()
    click(ctx, button(ctx, "preview"))
    assert not ctx.backend.calls
    # Polling remains responsive while the renderer/slicer task is queued.
    ctx.bot.process_update({"message": {"chat": {"id": 111, "type": "private"}, "text": "/status"}})
    assert "Залишилось" in ctx.messages[-1]["text"]
    ctx.executor.drain()
    assert ctx.backend.calls[0] == ("prepare", "A4", 2, "fine", "original")
    assert ctx.photos[0]["data"] == b"before-image"
    click(ctx, button(ctx, "slice"))
    ctx.executor.drain()
    assert [p["data"] for p in ctx.photos] == [b"before-image", b"after-image", b"toolpath-image"]
    texts = "\n".join(m["text"] for m in ctx.messages)
    assert "10 хв" in texts and "12.5 г" in texts
    assert "Багато підтримок" in texts and "Очистіть стіл" in texts
    assert not any(c[0] == "start" for c in ctx.backend.calls)
    data = button(ctx, "start")
    click(ctx, data)
    assert not any(c[0] == "start" for c in ctx.backend.calls)
    ctx.executor.drain()
    assert len([c for c in ctx.backend.calls if c[0] == "start"]) == 1
    click(ctx, data)
    ctx.executor.drain()
    assert len([c for c in ctx.backend.calls if c[0] == "start"]) == 1


def test_option_change_expires_old_buttons(workflow):
    ctx = workflow
    receive(ctx)
    old_preview = button(ctx, "preview")
    click(ctx, button(ctx, "copies", "2"))
    click(ctx, old_preview)
    assert "застаріла" in ctx.messages[-1]["text"]
    ctx.executor.drain()
    assert ctx.flow._drafts[111].state == "options"
    assert not ctx.backend.calls


def test_option_menu_delivery_is_background_work(workflow):
    ctx = workflow
    receive(ctx)
    count = len(ctx.messages)
    result = ctx.flow.handle_callback(111, button(ctx, "copies", "2"))
    assert result == "Параметри оновлено"
    assert len(ctx.messages) == count
    assert len(ctx.executor.tasks) == 1
    assert ctx.flow._busy
    ctx.executor.drain()
    assert len(ctx.messages) == count + 1
    assert ctx.messages[-1]["reply_markup"]


def test_plate_selection_uses_recent_supervisor_ams(monkeypatch):
    from bambu_mcp import server

    def unexpected_live_read(*args, **kwargs):
        raise AssertionError("plate selection should use the recent supervisor report")

    monkeypatch.setattr(server, "get_ams_state", unexpected_live_read)
    tray = Tray(unit=0, slot=0, material="PETG", name="", color="#161616",
                remaining_pct=None, active=False, filament_id="GFG99")
    bot = SimpleNamespace(_fresh_status=lambda: SimpleNamespace(trays=(tray,)))
    assert PrintBackend().ams_for_selection(bot)[0]["label"] == "A1"


def test_calibration_ams_failure_gives_retry_instruction(workflow):
    ctx = workflow

    def unavailable_ams():
        raise RuntimeError("printer connection unavailable")

    ctx.backend.ams = unavailable_ams
    upload(ctx, name="calib_retraction.stl")
    ctx.executor.drain()
    assert ctx.flow._drafts[111].state == "failed"
    assert "стан AMS" in ctx.messages[-1]["text"]
    assert "/calib" in ctx.messages[-1]["text"]
    assert not ctx.downloads


def test_calibration_model_keeps_original_orientation(workflow):
    ctx = workflow
    ctx.flow.receive_document(111, {"file_id": "virtual:calib_test", "file_name": "calib_retraction.stl",
                                    "file_size": 100, "calibration_type": "retraction"}, private=True)
    ctx.executor.drain()
    draft = ctx.flow._drafts[111]
    assert draft.state == "options"
    assert draft.orientation == "original"
    assert draft.models[0].orientation == "original"
    assert draft.calibration_type == "retraction"
    menu = ctx.messages[-1]
    labels = [item["text"] for row in menu["reply_markup"]["inline_keyboard"] for item in row]
    assert "Показати стіл" in labels
    assert "Автоорієнтація" not in labels
    assert "Як у файлі" not in labels
    assert "Частини однієї деталі" not in labels
    assert "положенні, заданому у файлі" in menu["text"]
    for action, value in (("orientation", "auto"), ("mode", "assembly")):
        assert "зафіксовано" in ctx.flow.handle_callback(111, button(ctx, action, value))
    assert draft.mode == "separate"
    assert draft.orientation == "original"
    assert draft.models[0].orientation == "original"
    click(ctx, button(ctx, "preview"))
    ctx.executor.drain()
    assert draft.overrides["enable_support"] is False


def test_new_calibration_selection_replaces_previous_calibration_plate(workflow):
    ctx = workflow
    def calibration(kind):
        ctx.flow.receive_document(111, {"file_id": f"virtual:calib_{kind}", "file_name": f"calib_{kind}.stl",
                                        "file_size": 100, "calibration_type": kind}, private=True)
        ctx.executor.drain()

    calibration("retraction")
    previous = ctx.flow._drafts[111]
    calibration("cube")
    current = ctx.flow._drafts[111]
    assert current.id != previous.id
    assert current.calibration_type == "cube"
    assert len(current.models) == 1
    assert current.orientation == "original"


def test_upload_quota_reserves_input_and_placed_model_before_download(workflow):
    ctx = workflow
    directory = config.workdir() / "telegram" / "aaaaaaaaaaaa"
    directory.mkdir(parents=True)
    with (directory / "input.stl").open("wb") as stream:
        stream.truncate(MAX_UPLOAD_STORAGE - 2 * MAX_DOCUMENT_BYTES + 1)
    os.utime(directory, (ctx.clock[0], ctx.clock[0]))
    upload(ctx)
    ctx.executor.drain()
    assert not ctx.downloads
    assert ctx.flow._drafts[111].state == "failed"
    assert "Каталог підготовки заповнений" in ctx.messages[-1]["text"]


def test_upload_maintenance_cleans_only_old_inactive_managed_directories(workflow, tmp_path):
    ctx = workflow
    receive(ctx)
    draft = ctx.flow._drafts[111]
    ctx.clock[0] = 200000
    draft.expires = ctx.clock[0] + DRAFT_TTL
    root = config.workdir() / "telegram"
    old = root / "aaaaaaaaaaaa"
    recent = root / "bbbbbbbbbbbb"
    user = root / "my-models"
    outside = tmp_path / "outside-models"
    for directory in (old, recent, user, outside):
        directory.mkdir(parents=True)
        (directory / "model.stl").write_bytes(b"keep except old managed")
        os.utime(directory, (0, 0))
    os.utime(draft.directory, (0, 0))
    os.utime(recent, (ctx.clock[0], ctx.clock[0]))
    link = root / "cccccccccccc"
    link.symlink_to(outside, target_is_directory=True)
    ctx.flow._maintain_uploads()
    assert not old.exists()
    assert draft.directory.is_dir()
    assert recent.is_dir() and user.is_dir()
    assert link.is_symlink() and (outside / "model.stl").is_file()


def test_expiry_replacement_and_restart_invalidate_confirmation(workflow):
    ctx = workflow
    ready(ctx)
    old_start = button(ctx, "start")
    ctx.clock[0] += DRAFT_TTL + 1
    click(ctx, old_start)
    assert not ctx.executor.tasks
    upload(ctx)
    ctx.executor.drain()
    click(ctx, old_start)
    assert ctx.flow._drafts[111].state == "options"
    ctx.flow.close()
    ctx.bot.print_workflow = PrintWorkflow(ctx.bot, ctx.backend, clock=lambda: ctx.clock[0], executor=ManualExecutor())
    click(ctx, old_start)
    assert "застаріла" in ctx.messages[-1]["text"]
    assert not any(c[0] == "start" for c in ctx.backend.calls)


@pytest.mark.parametrize("chat,sender,chat_type", [(999, 999, "private"), (111, 222, "private"), (-100, 111, "group")])
def test_upload_authorization_and_private_chat(workflow, chat, sender, chat_type):
    ctx = workflow
    if chat == -100:
        ctx.bot.journal.allow_chat(-100)
    upload(ctx, chat=chat, sender=sender, chat_type=chat_type)
    ctx.executor.drain()
    assert not ctx.downloads
    assert not ctx.flow._drafts


def test_callback_authorization_before_workflow(workflow):
    ctx = workflow
    receive(ctx)
    data = button(ctx, "preview")
    ctx.bot.journal.allow_chat(222)
    click(ctx, data, chat=222)
    click(ctx, data, sender=222)
    click(ctx, data, chat=999)
    assert not ctx.executor.tasks
    assert not ctx.backend.calls


@pytest.mark.parametrize("name,size", [("model.obj", 100), ("model.stl", 0), ("model.stl", True),
                                         ("model.stl", MAX_DOCUMENT_BYTES + 1), ("model.stl", None)])
def test_document_limits_checked_before_download(workflow, name, size):
    ctx = workflow
    upload(ctx, name=name, size=size)
    assert not ctx.executor.tasks
    assert not ctx.downloads


def test_only_one_background_operation_and_cancel_while_preparing(workflow):
    ctx = workflow
    receive(ctx)
    ctx.bot.journal.allow_chat(222)
    click(ctx, button(ctx, "preview"))
    upload(ctx, chat=222)
    assert len(ctx.executor.tasks) == 1
    ctx.backend.on_prepare = lambda: ctx.flow.cancel(111)
    ctx.executor.drain()
    assert 111 not in ctx.flow._drafts
    assert not ctx.photos
    assert not ctx.flow._busy
    assert not any(c[0] == "start" for c in ctx.backend.calls)


def test_cancel_during_slicing_prevents_ready_and_start(workflow):
    ctx = workflow
    receive(ctx)
    click(ctx, button(ctx, "preview"))
    ctx.executor.drain()
    ctx.backend.on_slice = lambda: ctx.flow.cancel(111)
    click(ctx, button(ctx, "slice"))
    ctx.executor.drain()
    assert 111 not in ctx.flow._drafts
    assert len(ctx.photos) == 1
    assert not any(c[0] == "previews" for c in ctx.backend.calls)


def test_changed_ams_blocks_start(workflow):
    ctx = workflow
    ready(ctx)
    ctx.backend.trays[0]["color"] = "#FF0000"
    click(ctx, button(ctx, "start"))
    ctx.executor.drain()
    assert ctx.flow._drafts[111].state == "failed"
    assert "AMS змінився" in ctx.messages[-1]["text"]
    assert not any(c[0] == "start" for c in ctx.backend.calls)


@pytest.mark.parametrize("failed_phase", ["before", "after", "checklist"])
def test_failed_delivery_never_exposes_start(workflow, failed_phase):
    ctx = workflow
    receive(ctx)
    if failed_phase == "before":
        ctx.responses["photo"] = False
    click(ctx, button(ctx, "preview"))
    ctx.executor.drain()
    if failed_phase != "before":
        click(ctx, button(ctx, "slice"))
        if failed_phase == "after":
            ctx.responses["photo"] = False
        else:
            send = ctx.bot.send_message

            def fail_checklist(chat, text, reply_markup=None):
                result = send(chat, text, reply_markup=reply_markup)
                return {"ok": False} if "Перед запуском:" in text else result

            ctx.bot.send_message = fail_checklist
        ctx.executor.drain()
    draft = ctx.flow._drafts[111]
    assert draft.state == "failed"
    if failed_phase == "checklist":
        assert len(ctx.photos) == 3
    ctx.responses.update(photo=True, message=True)
    click(ctx, button(ctx, "start"))
    ctx.executor.drain()
    assert not any(c[0] == "start" for c in ctx.backend.calls)


def test_cancel_cannot_claim_to_cancel_start_already_dispatched(workflow):
    ctx = workflow
    ready(ctx)
    click(ctx, button(ctx, "start"))
    result = ctx.flow.cancel(111)
    assert "Запуск уже передано" in result
    assert ctx.flow._drafts[111].state == "starting"
    ctx.executor.drain()
    assert len([c for c in ctx.backend.calls if c[0] == "start"]) == 1


def test_mismatched_slice_material_never_reaches_confirmation(workflow):
    ctx = workflow
    receive(ctx)
    click(ctx, button(ctx, "preview"))
    ctx.executor.drain()
    slice_model = ctx.backend.slice

    def mismatched(draft):
        result = slice_model(draft)
        result["slot_mapping"][0]["filament_id"] = "different-material"
        return result

    ctx.backend.slice = mismatched
    click(ctx, button(ctx, "slice"))
    ctx.executor.drain()
    assert ctx.flow._drafts[111].state == "failed"
    assert len(ctx.photos) == 1
    assert "Матеріал результату" in ctx.messages[-1]["text"]


@pytest.mark.parametrize("filename", ["model.3mf", "plate_1.gcode", "job_info.json", "result.json"])
def test_changed_artifact_blocks_start(workflow, filename):
    ctx = workflow
    ready(ctx)
    draft = ctx.flow._drafts[111]
    from pathlib import Path
    (Path(draft.result["job_dir"]) / filename).write_bytes(b"modified")
    click(ctx, button(ctx, "start"))
    ctx.executor.drain()
    assert not any(c[0] == "start" for c in ctx.backend.calls)
    assert "змінилися після прев’ю" in ctx.messages[-1]["text"]


def test_switch_off_before_or_after_click_prevents_start(workflow, monkeypatch):
    ctx = workflow
    ready(ctx)
    data = button(ctx, "start")
    monkeypatch.setenv("BAMBU_ALLOW_COMMANDS", "0")
    click(ctx, data)
    assert not ctx.executor.tasks
    monkeypatch.setenv("BAMBU_ALLOW_COMMANDS", "1")
    click(ctx, data)
    monkeypatch.setenv("BAMBU_ALLOW_COMMANDS", "0")
    ctx.executor.drain()
    assert not any(c[0] == "start" for c in ctx.backend.calls)


def test_unknown_start_result_is_not_retried(workflow):
    ctx = workflow
    ready(ctx)
    ctx.backend.start_result = {"sent": False}
    data = button(ctx, "start")
    click(ctx, data)
    ctx.executor.drain()
    click(ctx, data)
    ctx.executor.drain()
    assert len([c for c in ctx.backend.calls if c[0] == "start"]) == 1
    assert ctx.flow._drafts[111].state == "complete"


def test_artifact_digest_rejects_path_outside_job(tmp_path):
    outside = tmp_path / "outside.3mf"
    outside.write_bytes(b"data")
    root = tmp_path / "job"
    root.mkdir()
    with pytest.raises(WorkflowError):
        artifact_digest({"job_dir": str(root), "three_mf": str(outside)})


def test_download_document_bounded_and_errors_hide_token(tmp_path):
    journal = Journal(tmp_path / "journal")
    reads = []

    class Response(io.BytesIO):
        def read(self, limit=-1):
            reads.append(limit)
            return super().read(limit)

    bot = TelegramBot("download-secret-token", journal, urlopen_fn=lambda *_args, **_kw: Response(b"12345"))
    bot.api_call = lambda *args, **kwargs: {"ok": True, "result": {"file_path": "documents/model.stl", "file_size": 5}}
    assert bot.download_document("file-1", 5) == b"12345"
    assert reads == [6]
    with pytest.raises(WorkflowError) as error:
        bot.download_document("file-1", 4)
    assert "download-secret-token" not in str(error.value)
    bot.api_call = lambda *args, **kwargs: {"ok": True, "result": {"file_path": "documents/model.stl"}}
    with pytest.raises(WorkflowError):
        bot.download_document("file-1", 4)


@pytest.mark.parametrize("path", ["/absolute", "../secret", "documents/../secret"])
def test_download_rejects_remote_traversal(tmp_path, path):
    bot = TelegramBot("download-secret-token", Journal(tmp_path / "journal"))
    bot.api_call = lambda *args, **kwargs: {"ok": True, "result": {"file_path": path}}
    with pytest.raises(WorkflowError):
        bot.download_document("file-1", 5)


def test_daemon_timestamp_only_from_status_report(workflow, monkeypatch):
    ctx = workflow
    daemon = SupervisorDaemon(PrinterSettings(ip="fake", serial="serial", access_code="code"),
                              ctx.bot.journal, telegram_bot=ctx.bot)
    monkeypatch.setattr(daemon, "_dispatch_events", lambda _events: None)
    assert ctx.bot.status_observed_at_fn() is None
    daemon._on_mqtt_message(None, None, SimpleNamespace(payload=json.dumps({"print": {"command": "pause"}})))
    assert ctx.bot.status_observed_at_fn() is None
    before = time.time()
    daemon._on_mqtt_message(None, None, SimpleNamespace(payload=json.dumps({"print": {"command": "push_status", "gcode_state": "RUNNING"}})))
    assert before <= ctx.bot.status_observed_at_fn() <= time.time()
