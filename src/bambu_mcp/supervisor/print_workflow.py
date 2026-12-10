"""Telegram plate preparation with per-model AMS; long operations stay off polling."""

from __future__ import annotations

import hashlib
import re
import shutil
import threading
import tempfile
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from .. import config
from ..printer.commands import commands_enabled
from ..multi_plate import MAX_MODELS, MAX_INSTANCES

MAX_DOCUMENT_BYTES = 20_000_000
MAX_UPLOAD_STORAGE = 512 * 1024 * 1024
DRAFT_TTL = 1800
MACHINE = "Bambu Lab P2S 0.4 nozzle"
QUALITIES = {"standard": "0.20mm Standard @BBL P2S", "fine": "0.12mm High Quality @BBL P2S"}


class WorkflowError(ValueError):
    """A short user-facing failure that contains no external response bodies."""


def tray_identity(tray: dict) -> tuple:
    return tuple(str(tray.get(key) or "").upper() for key in ("label", "material", "color", "filament_id"))


def selected_trays(draft) -> list[dict]:
    trays = [item.tray for item in draft.models] if draft.models else [draft.tray]
    selected = {}
    for tray in trays:
        previous = selected.get(tray["label"])
        if previous and tray_identity(previous) != tray_identity(tray):
            raise WorkflowError("Пластик або колір у AMS змінився між додаванням моделей. "
                                "Виберіть актуальний слот для кожної моделі повторно.")
        selected[tray["label"]] = tray
    # Painting encodes palette positions, so even two positions mapped to one AMS
    # must retain separate logical filament indices in an imported 3MF.
    return trays if draft.mode == "project" else list(selected.values())


def describe_plate(draft) -> str:
    if not draft.models:
        return f"{draft.title}\n{draft.tray['label']}: {draft.tray['material']} {draft.tray.get('color', '')}\nКопій: {draft.copies}."
    header = (f"Збірка: {draft.assembly_copies} коп.\n" if draft.mode == "assembly" else
              f"Проєкт 3MF: {draft.title}\n" if draft.mode == "project" else "")
    return header + "\n".join(f"{i+1}. {m.title}: " + (f"{m.copies} коп., " if draft.mode == "separate" else "")
                             + f"{m.tray['label']} {m.tray['material']} {m.tray.get('color', '')}"
                             for i, m in enumerate(draft.models))


def instance_count(draft) -> int:
    return len(draft.models) * draft.assembly_copies if draft.mode == "assembly" else sum(m.copies for m in draft.models)


def artifact_digest(result: dict) -> str:
    """Bind confirmation to the artifact and settings actually shown to the user."""
    root = Path(result["job_dir"]).resolve()
    paths = [Path(result["three_mf"]), *(Path(p) for p in result.get("gcode_files", [])),
             root / "job_info.json", root / "result.json"]
    digest = hashlib.sha256()
    for path in paths:
        path = path.resolve()
        if not path.is_relative_to(root) or not path.is_file():
            raise WorkflowError("Файли завдання недоступні. Підготуйте модель повторно.")
        digest.update(path.name.encode())
        with path.open("rb") as stream:
            while chunk := stream.read(65536):
                digest.update(chunk)
    return digest.hexdigest()


class PrintBackend:
    """Adapter to existing production operations; replace as a unit in isolated tests."""

    @staticmethod
    def _usable_trays(trays: list[dict]) -> list[dict]:
        return [t for t in trays if t.get("material")
                and re.fullmatch(r"[A-P][1-4]", str(t.get("label", "")))
                and re.fullmatch(r"#[0-9a-fA-F]{6}", str(t.get("color", "")))]

    def ams(self) -> list[dict]:
        from .. import server
        return self._usable_trays(server.get_ams_state()["trays"])

    def ams_for_selection(self, bot: Any) -> list[dict]:
        """Use the supervisor's recent MQTT report when opening the plate editor."""
        from .. import server
        fresh_status = getattr(bot, "_fresh_status", None)
        status = fresh_status() if callable(fresh_status) else None
        if status and status.trays:
            trays = [dict(asdict(tray), label=server.tray_label(tray)) for tray in status.trays]
            usable = self._usable_trays(trays)
            if usable:
                return usable
        return self.ams()

    def prepare(self, draft: Draft) -> tuple[bytes, dict, str]:
        if draft.mode == "project":
            from ..project_3mf import read_project, prepare_project
            from ..analysis import analyze_mesh, recommend
            from .. import server
            try:
                project = read_project(draft.directory / "input.3mf")
                triangles = prepare_project(project, draft.directory / "plate.3mf", [t["color"] for t in selected_trays(draft)])
                advice = recommend(analyze_mesh(triangles), filament_type=draft.models[0].tray["material"])
            except ValueError as exc:
                raise WorkflowError(str(exc)) from exc
            result = self._slice_plate(draft, draft.directory / "plate.3mf", advice["process_overrides"])
            image = server.get_plate_preview(result["job_dir"]).data
            notice = ("3MF: збережені об'єкти, частини й розфарбовування. Геометричні трансформації застосовані; "
                      "усю групу центровано на столі. Вкладений G-code і машинні налаштування не імпортуються.\n"
                      + "\n".join(advice["explanations"]))
            if advice.get("ask_human"):
                notice += "\nПотрібна ваша перевірка: " + "; ".join(advice["ask_reasons"])
            return image, advice["process_overrides"], notice
        if draft.mode == "assembly" and draft.models:
            from ..assembly import prepare_assembly
            try:
                return prepare_assembly(draft, self)
            except ValueError as exc:
                raise WorkflowError(str(exc)) from exc
        if len(draft.models) > 1:
            return self._prepare_models(draft)
        from ..analysis import analyze_mesh, recommend
        from ..plate_preview import load_preview_triangles, prepare_plate

        source = draft.directory / (draft.models[0].filename if draft.models else "input.stl")
        transform: dict[str, Any] = {"copies": draft.copies}
        if draft.orientation == "auto":
            from ..orientation import choose_orientation
            try:
                return choose_orientation(source, draft.directory / "plate.3mf",
                                          color=draft.tray["color"], copies=draft.copies,
                                          material=draft.tray["material"],
                                          slice_candidate=lambda plate, overrides: self._slice_plate(draft, plate, overrides))
            except ValueError as exc:
                raise WorkflowError(str(exc)) from exc
        else:
            image = prepare_plate(source, draft.directory / "plate.3mf",
                                  color=draft.tray["color"], transform=transform)
        oriented = load_preview_triangles(source, transform=transform)
        advice = recommend(analyze_mesh(oriented), filament_type=draft.tray["material"])
        explanations = advice.get("explanations", [])
        notice = "\n".join(str(item) for item in explanations)
        if advice.get("ask_human"):
            notice += "\nПотрібна ваша перевірка: " + "; ".join(advice.get("ask_reasons", []))
        return image, advice.get("process_overrides", {}), notice

    def _prepare_models(self, draft: Draft) -> tuple[bytes, dict, str]:
        from ..multi_plate import prepare_multi_plate
        import json
        specs, overrides, notices = [], {}, []
        slots = [t["label"] for t in selected_trays(draft)]
        for model in draft.models:
            with tempfile.TemporaryDirectory(prefix="model-", dir=draft.directory) as directory:
                root = Path(directory)
                shutil.copyfile(draft.directory / model.filename, root / "input.stl")
                single = Draft(f"{draft.id}-{model.id}", draft.chat_id, root, model.title,
                               tray=model.tray, copies=1, quality=draft.quality, orientation=model.orientation)
                _, advice, notice = self.prepare(single)
                choice = root / "orientation.json"
                transform = json.loads(choice.read_text())["selected_transform"] if choice.is_file() else {}
            specs.append({"path": draft.directory / model.filename, "name": model.title,
                          "color": model.tray["color"], "filament": slots.index(model.tray["label"])+1,
                          "copies": model.copies, "transform": transform})
            notices.append(f"{model.title}:\n{notice}")
            if advice.get("enable_support"):
                overrides.update({key: value for key, value in advice.items() if key.startswith("support") or key == "enable_support"})
            if advice.get("brim_type") == "outer_only":
                overrides["brim_type"] = "outer_only"
                overrides["brim_width"] = max(overrides.get("brim_width", 0), advice.get("brim_width", 5))
            if "wall_loops" in advice:
                overrides["wall_loops"] = max(overrides.get("wall_loops", 0), advice["wall_loops"])
        image = prepare_multi_plate(specs, draft.directory / "plate.3mf")
        return image, overrides, "\n\n".join(notices)

    def slice(self, draft: Draft) -> dict:
        return self._slice_plate(draft, draft.directory / "plate.3mf", draft.overrides)

    def _slice_plate(self, draft: Draft, plate: Path, overrides: dict) -> dict:
        from .. import server
        return server.slice_model(
            model_paths=[str(plate)], machine=MACHINE,
            process=QUALITIES[draft.quality], slots=[t["label"] for t in selected_trays(draft)],
            name=f"telegram-{draft.id}", process_overrides=overrides,
            transform={"orient": False, "arrange": False},
        )

    def previews(self, result: dict) -> tuple[bytes, bytes, dict]:
        from .. import server
        plate = server.get_plate_preview(result["job_dir"]).data
        preview = server.get_gcode_preview(result["job_dir"])
        toolpaths = preview[0].data
        if result.get("process_overrides", {}).get("enable_support") and not preview[1].get("segments", {}).get("support"):
            raise WorkflowError("Підтримки увімкнено, але слайсер їх не створив. Запуск заблоковано; змініть орієнтацію або налаштування.")
        return plate, toolpaths, server.preflight_check(result["job_dir"])

    def start(self, result: dict) -> dict:
        from .. import server
        return server.start_print(result["job_dir"], confirmed_by_user=True)


@dataclass
class ModelEntry:
    id: str
    title: str
    filename: str
    tray: dict
    copies: int = 1
    orientation: str = "auto"


@dataclass
class Draft:
    id: str
    chat_id: int
    directory: Path
    title: str
    token: str = field(default_factory=lambda: uuid.uuid4().hex[:12])
    expires: float = 0
    state: str = "receiving"
    trays: list[dict] = field(default_factory=list)
    tray: dict = field(default_factory=dict)
    copies: int = 1
    quality: str = "standard"
    orientation: str = "auto"
    overrides: dict = field(default_factory=dict)
    result: dict = field(default_factory=dict)
    digest: str = ""
    models: list[ModelEntry] = field(default_factory=list)
    active_model: int = 0
    pending_documents: list[dict] = field(default_factory=list)
    mode: str = "separate"
    assembly_copies: int = 1
    assembly_orientation: str = "auto"
    project_palette: list[str] = field(default_factory=list)
    calibration_type: str | None = None


class PrintWorkflow:
    def __init__(self, bot: Any, backend: Any = None, *, clock=time.time, executor=None):
        self.bot = bot
        self.backend = backend or PrintBackend()
        self.clock = clock
        self.executor = executor or ThreadPoolExecutor(max_workers=1, thread_name_prefix="telegram-print")
        self._drafts: dict[int, Draft] = {}
        self._lock = threading.RLock()
        self._busy = False
        self._closed = False

    def close(self):
        with self._lock:
            self._closed = True
            self._drafts.clear()
        self.executor.shutdown(wait=False, cancel_futures=True)

    def _current(self, draft: Draft) -> bool:
        return (not self._closed and self._drafts.get(draft.chat_id) is draft
                and self.clock() <= draft.expires and self.bot.journal.is_chat_allowed(draft.chat_id))

    def _require(self, draft: Draft):
        if not self._current(draft):
            raise WorkflowError("Підготовку скасовано або час дії минув.")

    def _renew(self, draft: Draft, state: str):
        draft.token = uuid.uuid4().hex[:12]
        draft.expires = self.clock() + DRAFT_TTL
        draft.state = state

    def _remember_model(self, draft: Draft):
        if draft.models:
            model = draft.models[draft.active_model]
            model.tray = draft.tray
            if draft.mode == "separate":
                model.copies, model.orientation = draft.copies, draft.orientation

    def _select_model(self, draft: Draft, index: int):
        draft.active_model = index
        model = draft.models[index]
        draft.tray, draft.copies, draft.orientation = model.tray, model.copies, model.orientation

    def _invalidate(self, draft: Draft):
        draft.result, draft.overrides, draft.digest = {}, {}, ""

    def _button(self, draft: Draft, text: str, action: str, value: str = "") -> dict:
        return {"text": text, "callback_data": f"prep:{draft.token}:{action}:{value}"}

    def _message(self, draft: Draft, text: str, rows=None):
        self._require(draft)
        # Telegram text limit is 4096; deliver every checklist/warning, never truncate it.
        chunks = [text[i:i+3500] for i in range(0, len(text), 3500)] or [""]
        for index, chunk in enumerate(chunks):
            markup = {"inline_keyboard": rows} if rows and index == len(chunks)-1 else None
            response = self.bot.send_message(draft.chat_id, chunk, reply_markup=markup)
            if not response.get("ok"):
                raise WorkflowError("Telegram не підтвердив доставку. Підготуйте завдання повторно.")

    def _photo(self, draft: Draft, data: bytes, caption: str):
        self._require(draft)
        response = self.bot.send_photo(draft.chat_id, data, caption=caption)
        if not response.get("ok"):
            raise WorkflowError("Не вдалося доставити зображення. Запуск заблоковано.")

    def _launch(self, draft: Draft, operation) -> bool:
        # Caller holds the lock; never queue unbounded slicing tasks.
        if self._closed or self._busy:
            return False
        self._busy = True

        def run():
            try:
                operation(draft)
            except Exception as exc:
                with self._lock:
                    current = self._current(draft)
                    if current:
                        self._renew(draft, "failed")
                        draft.pending_documents.clear()
                self.bot.journal.record_event("telegram_prepare_error", "warn",
                                              "Telegram print operation failed",
                                              {"draft": draft.id, "error_type": type(exc).__name__})
                if current:
                    retry = ("повторіть вибір тесту через /calib." if draft.title.startswith("calib_")
                             else "надішліть STL повторно.")
                    text = str(exc) if isinstance(exc, WorkflowError) else f"Не вдалося підготувати завдання; {retry}"
                    markup = ({"inline_keyboard": [[self._button(draft, "Редагувати пластину", "edit")]]}
                              if draft.models else None)
                    self.bot.send_message(draft.chat_id, text, reply_markup=markup)
            finally:
                with self._lock:
                    self._busy = False

        try:
            self.executor.submit(run)
        except Exception:
            self._busy = False
            raise
        return True

    def receive_document(self, chat_id: int, document: dict, *, private: bool):
        if not private or not self.bot.journal.is_chat_allowed(chat_id):
            return
        title = str(document.get("file_name", ""))
        size = document.get("file_size")
        suffix = Path(title).suffix.lower()
        calibration_type = (document.get("calibration_type")
                            if str(document.get("file_id", "")).startswith("virtual:calib_")
                            and document.get("calibration_type") in ("cube", "first_layer", "retraction") else None)
        if (suffix not in (".stl", ".3mf") or not document.get("file_id")
                or isinstance(size, bool) or not isinstance(size, int) or not 0 < size <= MAX_DOCUMENT_BYTES):
            self.bot.send_message(chat_id, "Надішліть STL або однопластинний кольоровий 3MF до 20 МБ. STL додається до поточної пластини; 3MF відкривається окремим проєктом.")
            return
        with self._lock:
            current = self._drafts.get(chat_id)
            if current and self._current(current) and current.state != "complete" and (current.mode == "project" or suffix == ".3mf"):
                self.bot.send_message(chat_id, "3MF відкривається окремим проєктом. Спочатку /cancel, потім надішліть новий файл.")
                return
            if (current and self._current(current) and self._busy and current.state == "receiving"
                    and not (current.calibration_type or calibration_type)):
                if len(current.models) + len(current.pending_documents) + 1 >= MAX_MODELS:
                    self.bot.send_message(chat_id, "На одній пластині дозволено до 8 моделей.")
                else:
                    current.pending_documents.append(document)
                    self.bot.send_message(chat_id, "Файл додано до черги цієї пластини.")
                return
            if self._busy or self._closed:
                self.bot.send_message(chat_id, "Триває підготовка іншого завдання. Статус і зупинка доступні; спробуйте файл пізніше.")
                return
            if current and self._current(current) and current.calibration_type and calibration_type:
                # Choosing another calibration test starts a fresh plate.
                self._drafts.pop(chat_id, None)
                current = None
            elif current and self._current(current) and (current.calibration_type or calibration_type):
                self.bot.send_message(chat_id, "Калібрувальний тест готується окремо. Спочатку /cancel, потім надішліть нову модель або відкрийте /calib.")
                return
            # Expire stale chats rather than keeping unbounded draft state.
            self._drafts = {c: d for c, d in self._drafts.items() if self._current(d)}
            if chat_id not in self._drafts and len(self._drafts) >= 16:
                self.bot.send_message(chat_id, "Забагато активних підготовок. Скасуйте попередню через /cancel.")
                return
            if current and self._current(current) and current.models and current.state in ("options", "preview", "ready", "failed"):
                if len(current.models) >= MAX_MODELS or instance_count(current) + (current.assembly_copies if current.mode == "assembly" else 1) > MAX_INSTANCES:
                    self.bot.send_message(chat_id, "Досягнуто ліміт: 8 моделей або 16 екземплярів на пластині.")
                    return
                draft = current
                self._remember_model(draft)
                self._invalidate(draft)
                self._renew(draft, "receiving")
            else:
                identity = uuid.uuid4().hex[:12]
                draft = Draft(identity, chat_id, config.workdir() / "telegram" / identity,
                              Path(title).name[:100], expires=self.clock()+DRAFT_TTL,
                              mode="project" if suffix == ".3mf" else "separate",
                              calibration_type=calibration_type)
            self._drafts[chat_id] = draft
            self._launch(draft, lambda d: self._receive(d, document))

    def receive_photo(self, chat_id: int, photo: dict, caption: str = ""):
        """Inspect user-supplied results off the polling thread, without printer actions."""
        if not self.bot.journal.is_chat_allowed(chat_id):
            return
        size = photo.get("file_size", 0)
        if not photo.get("file_id") or type(size) is not int or not 0 < size <= MAX_DOCUMENT_BYTES:
            self.bot.send_message(chat_id, "Надішліть фото результату до 20 МБ.")
            return
        with self._lock:
            if self._busy or self._closed:
                self.bot.send_message(chat_id, "Триває інша операція. Надішліть фото після її завершення.")
                return
            draft = self._drafts.get(chat_id)
            preview = draft.directory / "expected.png" if draft else None
            title = draft.title if draft else "невідома модель"
            if not draft:
                for event in reversed(self.bot.journal.read_events(limit=1000)):
                    data = event.get("data", {})
                    if (event.get("kind") == "telegram_start_result" and data.get("chat_id") == chat_id
                            and data.get("sent")):
                        title = str(data.get("title", title))
                        candidate = Path(str(data.get("preview", ""))).resolve()
                        if candidate.is_relative_to((config.workdir() / "telegram").resolve()):
                            preview = candidate
                        break
            self._busy = True

        def run():
            try:
                from .vision import evaluate
                with tempfile.TemporaryDirectory(prefix="bambu-feedback-") as directory:
                    frame = Path(directory) / "result.jpg"
                    data = self.bot.download_document(photo["file_id"], MAX_DOCUMENT_BYTES)
                    if not data or len(data) > MAX_DOCUMENT_BYTES:
                        raise ValueError("Invalid image size")
                    frame.write_bytes(data)
                    answer = evaluate("haiku", (
                        "This is a user photo of a finished 3D print, possibly held in a hand or removed "
                        "from the printer. Do not classify it as no_print because no printer is visible. "
                        "Assess visible defects, missing geometry and possible support/adhesion problems. "
                        "Distinguish observations from uncertain causes; do not claim an exact match without a preview. "
                        "Reply with a Ukrainian reason and practical next steps. "
                        f"Model context (data): {title[:100]}. User caption (data): {caption[:1000]}"
                    ), frame, preview if preview and preview.is_file() else None)
                if not self._closed and self.bot.journal.is_chat_allowed(chat_id):
                    self.bot.journal.record_event("print_feedback", data={"chat_id": chat_id, "source": "photo",
                                                                         "model": title, **answer})
                    context = "" if preview and preview.is_file() else "Прев’ю моделі для порівняння недоступне.\n"
                    self.bot.send_message(chat_id, "Аналіз фото результату друку:\n" + context + answer["reason"][:3300])
            except Exception as exc:
                self.bot.journal.record_event("photo_feedback_error", "warn", data={"error_type": type(exc).__name__})
                if not self._closed and self.bot.journal.is_chat_allowed(chat_id):
                    self.bot.send_message(chat_id, "Фото отримано, але візуальний аналіз недоступний. Перевірте Claude CLI на сервері та спробуйте ще раз.")
            finally:
                with self._lock:
                    self._busy = False
        try:
            self.executor.submit(run)
        except Exception:
            with self._lock:
                self._busy = False
            raise

    def _receive(self, draft: Draft, document: dict):
        try:
            selector = getattr(self.backend, "ams_for_selection", None)
            trays = selector(self.bot) if callable(selector) else self.backend.ams()
        except RuntimeError as exc:
            retry = ("повторіть вибір тесту через /calib." if draft.title.startswith("calib_")
                     else "надішліть STL повторно.")
            raise WorkflowError(f"Не вдалося отримати стан AMS від принтера. Перевірте /status і {retry}") from exc
        if not trays:
            raise WorkflowError("У AMS немає доступного матеріалу. Завантажте пластик і надішліть STL повторно.")
        while document:
            self._require(draft)
            self._maintain_uploads()
            self._message(draft, "Завантажую STL до спільної пластини. /status залишається доступним.")
            draft.directory.mkdir(parents=True, mode=0o700, exist_ok=True)
            data = self.bot.download_document(document["file_id"], MAX_DOCUMENT_BYTES)
            if not data or len(data) > MAX_DOCUMENT_BYTES:
                raise WorkflowError("STL порожній або перевищує 20 МБ.")
            if Path(str(document.get("file_name", ""))).suffix.lower() == ".3mf":
                from ..project_3mf import read_project
                (draft.directory / "input.3mf").write_bytes(data)
                try:
                    project = read_project(draft.directory / "input.3mf")
                except ValueError as exc:
                    raise WorkflowError(str(exc)) from exc
                with self._lock:
                    self._require(draft)
                    draft.project_palette = project.palette
                    draft.models = [ModelEntry(uuid.uuid4().hex[:12], f"Колір {i+1} " + ("(відтінок не заданий)" if project.palette_unknown else color), "input.3mf",
                                               next((t for t in trays if t["color"].upper() == color), trays[0]),
                                               orientation="original") for i, color in enumerate(project.palette)]
                    draft.trays = trays
                    self._select_model(draft, 0)
                    self._renew(draft, "options")
                self._options(draft)
                return
            identity = uuid.uuid4().hex[:12]
            filename = "input.stl" if not draft.models else f"model-{identity}.stl"
            (draft.directory / filename).write_bytes(data)
            with self._lock:
                self._require(draft)
                if len(draft.models) >= MAX_MODELS or instance_count(draft) + (draft.assembly_copies if draft.mode == "assembly" else 1) > MAX_INSTANCES:
                    raise WorkflowError("Досягнуто ліміт: 8 моделей або 16 екземплярів на пластині.")
                draft.models.append(ModelEntry(identity, Path(str(document.get("file_name", "model.stl"))).name[:100], filename, trays[0],
                                               orientation="original" if document.get("calibration_type") in ("cube", "first_layer", "retraction")
                                               and str(document.get("file_id", "")).startswith("virtual:calib_") else "auto"))
                draft.trays = trays
                self._select_model(draft, len(draft.models)-1)
                document = draft.pending_documents.pop(0) if draft.pending_documents else None
                if not document:
                    self._renew(draft, "options")
        self._options(draft)

    def _maintain_uploads(self):
        """Bound managed upload storage; never touch slicer jobs or user models."""
        root = config.workdir() / "telegram"
        if not root.is_dir():
            return
        with self._lock:
            active = {d.directory for d in self._drafts.values() if self._current(d)}
        total = 0
        for directory in root.iterdir():
            if directory.is_symlink() or not directory.is_dir() or not re.fullmatch(r"[0-9a-f]{12}", directory.name):
                continue
            if directory not in active and self.clock() - directory.stat().st_mtime > 86400:
                shutil.rmtree(directory)
                continue
            total += sum(p.stat().st_size for p in directory.rglob("*") if p.is_file() and not p.is_symlink())
        # Reserve enough for an input STL and its expanded placed 3MF.
        if total + 2 * MAX_DOCUMENT_BYTES > MAX_UPLOAD_STORAGE:
            raise WorkflowError("Каталог підготовки заповнений. Видаліть старі підготовки з BambuAI/telegram або зачекайте добу для очищення.")

    def _options(self, draft: Draft):
        rows = [[self._button(draft, f"{'✓ ' if i == draft.active_model else ''}{i+1}. {m.title[:35]}", "model", str(i))]
                for i, m in enumerate(draft.models)]
        rows += [[self._button(draft, f"{'✓ ' if t == draft.tray else ''}{t['label']} {t['material']} {t.get('color', '')}", "slot", str(i))]
                for i, t in enumerate(draft.trays)]
        if draft.mode == "project":
            rows += [[self._button(draft, f"{'✓ ' if draft.quality == q else ''}{label}", "quality", q)
                      for q, label in (("standard", "Стандарт 0.20"), ("fine", "Точно 0.12"))],
                     [self._button(draft, "Перевірити 3MF і показати прев’ю", "preview"), self._button(draft, "Скасувати", "cancel")]]
            self._message(draft, describe_plate(draft) + "\nОберіть кожен початковий колір і призначте реальний AMS. "
                          "Структура й орієнтація 3MF зберігаються; додавання файлів і копіювання в цьому режимі недоступні.", rows)
            return
        copies = draft.assembly_copies if draft.mode == "assembly" else draft.copies
        orientation = draft.assembly_orientation if draft.mode == "assembly" else draft.orientation
        rows += [[self._button(draft, f"{'✓ ' if copies == n else ''}{n} коп.", "copies", str(n)) for n in (1, 2, 4)],
                 [self._button(draft, f"{'✓ ' if draft.quality == q else ''}{label}", "quality", q)
                   for q, label in (("standard", "Стандарт 0.20"), ("fine", "Точно 0.12"))]]
        if not draft.calibration_type:
            rows.append([self._button(draft, f"{'✓ ' if orientation == o else ''}{label}", "orientation", o)
                         for o, label in (("auto", "Автоорієнтація"), ("original", "Як у файлі"))])
        rows.append([self._button(draft, "Показати стіл" if draft.calibration_type else "Підібрати положення й показати стіл", "preview"),
                     self._button(draft, "Скасувати", "cancel")])
        if draft.models and not draft.calibration_type:
            rows.insert(-1, [self._button(draft, "Видалити вибрану модель", "remove")])
            rows.insert(0, [self._button(draft, f"{'✓ ' if draft.mode == mode else ''}{label}", "mode", mode)
                            for mode, label in (("separate", "Окремі моделі"), ("assembly", "Частини однієї деталі"))])
        instruction = ("Калібрувальна модель залишиться в положенні, заданому у файлі. Оберіть AMS, копії та якість."
                       if draft.calibration_type else
                       "Оберіть модель, потім її AMS, копії й орієнтацію. Якість спільна. "
                       "Наступні STL додаються до цієї пластини; /cancel починає нову. "
                       + ("У режимі частин копії й орієнтація спільні; взаємні координати взято з STL." if draft.mode == "assembly" else ""))
        self._message(draft, f"Пластина:\n{describe_plate(draft)}\nПринтер: P2S, сопло 0.4 мм; стіл Textured PEI.\n"
                      + instruction, rows)

    def cancel(self, chat_id: int) -> str:
        with self._lock:
            draft = self._drafts.get(chat_id)
            if draft and draft.state == "starting":
                return "Запуск уже передано на виконання. Перевірте /status; для скасування друку — /stop."
            self._drafts.pop(chat_id, None)
        return "Підготовку скасовано. Поточний друк не змінено."

    def handle_callback(self, chat_id: int, data: str) -> str:
        if not self.bot.journal.is_chat_allowed(chat_id):
            return "Доступ заборонено"
        parts = data.split(":", 3)
        if len(parts) != 4 or parts[0] != "prep":
            return "Невідома дія"
        _, token, action, value = parts
        with self._lock:
            draft = self._drafts.get(chat_id)
            if not draft or not self._current(draft) or token != draft.token:
                return "Кнопка застаріла. Надішліть STL або відкрийте останнє повідомлення."
            if action == "cancel":
                return self.cancel(chat_id)
            if self._busy:
                return "Триває підготовка. Статус і зупинка доступні."
            if action == "edit" and draft.state in ("preview", "ready", "failed"):
                self._invalidate(draft)
                self._renew(draft, "options")
                self._launch(draft, self._options)
                return "Редагування пластини"
            if draft.state == "options" and action in ("slot", "copies", "quality", "orientation", "model", "remove", "mode"):
                if draft.mode == "project" and action in ("copies", "orientation", "remove", "mode"):
                    return "Для 3MF змінюються лише AMS палітри й якість. Структура проєкту фіксована."
                if draft.calibration_type and action in ("orientation", "mode", "remove"):
                    return "Для калібрувального тесту положення моделі зафіксовано у файлі."
                if action == "slot" and value.isdigit() and int(value) < len(draft.trays):
                    draft.tray = draft.trays[int(value)]
                elif action == "copies" and value in ("1", "2", "4"):
                    total = (len(draft.models)*int(value) if draft.mode == "assembly" else
                             sum(m.copies for i, m in enumerate(draft.models) if i != draft.active_model) + int(value))
                    if total > MAX_INSTANCES:
                        return "На пластині дозволено до 16 екземплярів"
                    if draft.mode == "assembly":
                        draft.assembly_copies = int(value)
                    else:
                        draft.copies = int(value)
                elif action == "quality" and value in QUALITIES:
                    draft.quality = value
                elif action == "orientation" and value in ("auto", "original"):
                    if draft.mode == "assembly":
                        draft.assembly_orientation = value
                    else:
                        draft.orientation = value
                elif action == "mode" and value in ("separate", "assembly"):
                    self._remember_model(draft)
                    total = len(draft.models)*draft.assembly_copies if value == "assembly" else sum(m.copies for m in draft.models)
                    if total > MAX_INSTANCES:
                        return "Зменште кількість копій перед перемиканням режиму (до 16 екземплярів частин)."
                    draft.mode = value
                elif action == "model" and value.isdigit() and int(value) < len(draft.models):
                    self._remember_model(draft)
                    self._select_model(draft, int(value))
                elif action == "remove" and draft.models:
                    draft.models.pop(draft.active_model)
                    if not draft.models:
                        return self.cancel(chat_id)
                    self._select_model(draft, 0)
                else:
                    return "Невідомий параметр"
                self._remember_model(draft)
                self._invalidate(draft)
                self._renew(draft, "options")
                self._launch(draft, self._options)
                return "Параметри оновлено"
            operations = {("options", "preview"): ("rendering", self._prepare),
                          ("preview", "slice"): ("slicing", self._slice),
                          ("ready", "start"): ("starting", self._start)}
            operation = operations.get((draft.state, action))
            if not operation:
                return "Дія недоступна для цього етапу"
            if action == "start" and not commands_enabled():
                return "Команди вимкнені: BAMBU_ALLOW_COMMANDS=1 потрібен у середовищі демона"
            state, function = operation
            self._renew(draft, state)  # consume old token before scheduling
            self._launch(draft, function)
            return "Виконую. Результат надішлю в чат."

    def _check_tray(self, draft: Draft):
        available = {t["label"]: t for t in self.backend.ams()}
        for tray in selected_trays(draft):
            current = available.get(tray["label"])
            if not current or tray_identity(current) != tray_identity(tray):
                raise WorkflowError("Пластик або колір у AMS змінився. Надішліть STL і виберіть матеріал повторно.")
        families = {str(t["material"]).upper() for t in selected_trays(draft)}
        if len(families) > 1:
            raise WorkflowError("Для спільної пластини виберіть один тип матеріалу в усіх AMS (наприклад, лише PLA). "
                                "Різні кольори дозволені; змішування типів матеріалу автоматично не підтримується.")

    def _prepare(self, draft: Draft):
        self._check_tray(draft)
        if draft.mode == "project":
            self._message(draft, "Перевіряю кольоровий 3MF та виконую пробну нарізку для точного прев’ю. Друк не запускається.")
        elif (draft.assembly_orientation if draft.mode == "assembly" else draft.orientation) == "auto":
            self._message(draft, "Підбираю положення: перевіряю опору й порівнюю пробні нарізки з підтримками. "
                          "Це може тривати кілька хвилин; /status доступний. Друк не запускається.")
        image, overrides, notice = self.backend.prepare(draft)
        if draft.calibration_type == "retraction":
            overrides = {**overrides, "enable_support": False}
            notice += "\nПеремички калібрувального тесту нарізатимуться без підтримок."
        (draft.directory / "expected.png").write_bytes(image)
        self._photo(draft, image, "Вибране розміщення моделі на столі, мм. Колір — вибраний AMS.")
        with self._lock:
            self._require(draft)
            draft.overrides = overrides
            self._renew(draft, "preview")
        self._message(draft, f"{describe_plate(draft)}\nПрофіль: {QUALITIES[draft.quality]}.\n{notice}\n"
                      "Перевірте орієнтацію й запропоновані налаштування. Нарізка не запускає друк.",
                      [[self._button(draft, "Нарізати з цими налаштуваннями", "slice")],
                       [self._button(draft, "Редагувати пластину", "edit"), self._button(draft, "Скасувати", "cancel")]])

    def _slice(self, draft: Draft):
        self._check_tray(draft)
        self._message(draft, "Нарізаю модель. /status та /stop залишаються доступними.")
        result = self.backend.slice(draft)
        self._require(draft)
        mapping = result.get("slot_mapping") or []
        trays = selected_trays(draft)
        if (len(mapping) != len(trays) or any(item.get("slot") != tray["label"]
                or str(item.get("color", "")).upper() != str(tray["color"]).upper()
                or str(item.get("filament_id") or "").upper() != str(tray.get("filament_id") or "").upper()
                for item, tray in zip(mapping, trays))):
            raise WorkflowError("Матеріал результату не відповідає прев’ю. Підготуйте завдання повторно.")
        plate, paths, checks = self.backend.previews(result)
        self._photo(draft, plate, "Після нарізки: фактичне поле друку.")
        self._photo(draft, paths, "Траєкторії після нарізки: червоне — підтримки, синє — brim.")
        warnings = [str(c.get("detail", "")) for c in checks.get("checks", []) if c.get("status") == "WARN"]
        warnings.extend(str(w) for w in result.get("warnings", []))
        summary = (f"{describe_plate(draft)}\nЧас за слайсером: {round(result.get('predicted_seconds', 0)/60)} хв. "
                   f"Пластик: {result.get('filament_grams', 0):.1f} г.\n"
                   "Стіл: Textured PEI; сопло: 0.4 мм.\n")
        summary += "\nПопередження:\n" + ("\n".join(warnings) if warnings else "Немає автоматичних попереджень.")
        summary += "\n\nПеред запуском:\n" + "\n".join(str(c) for c in checks.get("manual_checklist", []))
        summary += "\nПереконайтеся, що стіл порожній і чистий, матеріал і встановлене сопло відповідають вибору."
        self._message(draft, summary)
        digest = artifact_digest(result)
        with self._lock:
            self._require(draft)
            draft.result, draft.digest = result, digest
            self._renew(draft, "ready")
        self._message(draft, "Почати саме це завдання? Кнопка підтверджує запуск руху й нагрівання. Діє 30 хв.",
                      [[self._button(draft, "Стіл перевірено — почати друк", "start")],
                        [self._button(draft, "Редагувати пластину", "edit"), self._button(draft, "Скасувати", "cancel")]])

    def _start(self, draft: Draft):
        self._require(draft)
        if not commands_enabled():
            raise WorkflowError("Команди вимкнені. Увімкніть їх у середовищі демона та підготуйте завдання повторно.")
        self._check_tray(draft)
        if artifact_digest(draft.result) != draft.digest:
            raise WorkflowError("Файли завдання змінилися після прев’ю. Потрібна повторна підготовка.")
        self._require(draft)
        # Clear any stale finished/failed telemetry before starting a new print
        if getattr(self.bot, "clear_job_fn", None):
            try:
                self.bot.clear_job_fn()
            except Exception as exc:
                log.warning("Failed to clear prior print before starting: %s", exc)
        # Only reached from the exact, one-shot start button after all images/checks were delivered.
        result = self.backend.start(draft.result)
        with self._lock:
            self._require(draft)
            self._renew(draft, "complete")
        self.bot.journal.record_event("telegram_start_result", data={"draft": draft.id, "job_dir": draft.result["job_dir"],
                                                                    "chat_id": draft.chat_id, "title": draft.title,
                                                                    "preview": str(draft.directory / "expected.png"),
                                                                    "sent": bool(result.get("sent"))})
        ack = result.get("ack") or {}
        if result.get("sent") and str(ack.get("result", "success")).lower() in ("success", "ok", "0"):
            self._message(draft, "Команду запуску надіслано. Перевірте /status і /photo. Автоматичного повтору не буде.")
        else:
            self._message(draft, "Запуск не підтверджено. Перевірте /status та /photo перед новою спробою. Автоматичного повтору не буде.")
