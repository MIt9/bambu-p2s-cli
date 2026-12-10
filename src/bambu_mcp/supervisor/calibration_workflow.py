"""Calibration workflow for Telegram bot: Closed-Loop Photo Calibration for Bambu Lab printers.

Provides built-in calibration test models (cube, first layer, retraction towers),
manages test selection and dispatch into print_workflow, performs vision analysis of
user-submitted test photos with numeric parameter deltas (flow ratio, k-factor, bed temp),
and persists calibration overrides to workdir() / "calibration_overrides.json".
"""

from __future__ import annotations

import json
import logging
import math
import struct
import tempfile
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .. import config
from ..server import (
    find_calibration_for_preset,
    get_workdir,
    load_calibration_overrides,
    save_calibration_overrides,
)
from .journal import sanitize_text

__all__ = [
    "CALIBRATION_MENU_KEYBOARD",
    "CalibrationSession",
    "CalibrationWorkflow",
    "TEST_NAMES",
    "find_calibration_for_preset",
    "get_test_model_bytes",
    "load_calibration_overrides",
    "save_calibration_overrides",
]

log = logging.getLogger("bambu_mcp.supervisor.calibration_workflow")

MAX_DOCUMENT_BYTES = 20 * 1024 * 1024  # 20 MB limit
CALIBRATION_TTL = 3600.0  # 1 hour active calibration session TTL

TEST_NAMES: dict[str, str] = {
    "cube": "Калібрувальний кубик 20 мм",
    "first_layer": "Тест 1-го шару (Bed Adhesion)",
    "retraction": "Тест стрингінгу (Retraction)",
}

CALIBRATION_MENU_KEYBOARD: dict[str, Any] = {
    "inline_keyboard": [
        [{"text": "📦 Калібрувальний кубик 20 мм", "callback_data": "calib:test:cube"}],
        [{"text": "📄 Тест 1-го шару (Bed Adhesion)", "callback_data": "calib:test:first_layer"}],
        [{"text": "🗼 Тест стрингінгу (Retraction)", "callback_data": "calib:test:retraction"}],
        [{"text": "❌ Скасувати", "callback_data": "calib:close"}],
    ]
}


@dataclass
class CalibrationSession:
    chat_id: int
    test_type: str
    material: str = "PETG"
    file_name: str = ""
    started_at: float = field(default_factory=time.time)
    expires_at: float = field(default_factory=lambda: time.time() + CALIBRATION_TTL)
    photos: list[Path] = field(default_factory=list)
    caption: str = ""
    analyzing: bool = False


def _get_resources_dir() -> Path:
    return Path(__file__).resolve().parent.parent / "resources" / "calibration"


def _generate_box_stl(x0: float, y0: float, z0: float, x1: float, y1: float, z1: float) -> list[tuple]:
    p = [
        (x0, y0, z0), (x1, y0, z0), (x1, y1, z0), (x0, y1, z0),
        (x0, y0, z1), (x1, y0, z1), (x1, y1, z1), (x0, y1, z1),
    ]
    return [
        (p[0], p[2], p[1]), (p[0], p[3], p[2]),
        (p[4], p[5], p[6]), (p[4], p[6], p[7]),
        (p[0], p[1], p[5]), (p[0], p[5], p[4]),
        (p[2], p[3], p[7]), (p[2], p[7], p[6]),
        (p[0], p[4], p[7]), (p[0], p[7], p[3]),
        (p[1], p[2], p[6]), (p[1], p[6], p[5]),
    ]


def _generate_cylinder_stl(cx: float, cy: float, z0: float, z1: float, radius: float, segments: int = 24) -> list[tuple]:
    triangles = []
    bot = [
        (cx + radius * math.cos(2 * math.pi * i / segments),
         cy + radius * math.sin(2 * math.pi * i / segments), z0)
        for i in range(segments)
    ]
    top = [
        (cx + radius * math.cos(2 * math.pi * i / segments),
         cy + radius * math.sin(2 * math.pi * i / segments), z1)
        for i in range(segments)
    ]
    bot_center = (cx, cy, z0)
    top_center = (cx, cy, z1)
    for i in range(segments):
        nxt = (i + 1) % segments
        triangles.append((bot_center, bot[nxt], bot[i]))
        triangles.append((top_center, top[i], top[nxt]))
        triangles.append((bot[i], bot[nxt], top[nxt]))
        triangles.append((bot[i], top[nxt], top[i]))
    return triangles


def _to_binary_stl(triangles: list[tuple], title: str = "Bambu Calibration") -> bytes:
    header = title.encode("ascii", errors="replace")[:80].ljust(80, b"\x00")
    data = bytearray(header)
    data.extend(struct.pack("<I", len(triangles)))
    for v1, v2, v3 in triangles:
        ax, ay, az = v2[0] - v1[0], v2[1] - v1[1], v2[2] - v1[2]
        bx, by, bz = v3[0] - v1[0], v3[1] - v1[1], v3[2] - v1[2]
        nx, ny, nz = ay * bz - az * by, az * bx - ax * bz, ax * by - ay * bx
        length = math.sqrt(nx * nx + ny * ny + nz * nz)
        if length > 1e-9:
            nx, ny, nz = nx / length, ny / length, nz / length
        else:
            nx, ny, nz = 0.0, 0.0, 0.0
        data.extend(struct.pack("<12fH", nx, ny, nz, v1[0], v1[1], v1[2], v2[0], v2[1], v2[2], v3[0], v3[1], v3[2], 0))
    return bytes(data)


def get_test_model_bytes(test_type: str) -> tuple[bytes, str]:
    """Retrieve or generate STL bytes for the given calibration test type.

    Returns:
        (stl_bytes, suggested_filename)
    """
    res_dir = _get_resources_dir()

    if test_type == "cube":
        # First check official BambuStudio cube
        root_cube = Path(__file__).resolve().parents[4] / "BambuStudio" / "resources" / "model" / "Bambu_Cube.stl"
        if root_cube.is_file():
            try:
                return root_cube.read_bytes(), "calib_cube_20mm.stl"
            except Exception:
                pass
        # Check bundled resource
        bundled = res_dir / "cube20.stl"
        if bundled.is_file():
            return bundled.read_bytes(), "calib_cube_20mm.stl"
        # Generate on the fly
        tris = _generate_box_stl(0, 0, 0, 20, 20, 20)
        return _to_binary_stl(tris, "Cube 20mm Calibration"), "calib_cube_20mm.stl"

    elif test_type == "first_layer":
        bundled = res_dir / "first_layer.stl"
        if bundled.is_file():
            return bundled.read_bytes(), "calib_first_layer.stl"
        # 5 squares 20x20x0.2 mm (4 corners and center on 256x256 bed)
        coords = [(20, 20), (216, 20), (20, 216), (216, 216), (118, 118)]
        tris = []
        for x, y in coords:
            tris.extend(_generate_box_stl(x, y, 0, x + 20, y + 20, 0.2))
        return _to_binary_stl(tris, "First Layer 5 Squares"), "calib_first_layer.stl"

    elif test_type == "retraction":
        # Two towers with narrow crossbars and open gaps for visible stringing.
        tris = []
        tris.extend(_generate_box_stl(0, 0, 0, 50, 15, 1.0))
        tris.extend(_generate_cylinder_stl(10, 7.5, 1.0, 25.0, 2.0))
        tris.extend(_generate_cylinder_stl(40, 7.5, 1.0, 25.0, 2.0))
        for height in (8.0, 17.0):
            tris.extend(_generate_box_stl(10, 6.0, height, 40, 9.0, height + 0.8))
        return _to_binary_stl(tris, "Retraction Towers"), "calib_retraction.stl"

    raise ValueError(f"Unknown calibration test type: {test_type}")


class CalibrationWorkflow:
    """Manages Closed-Loop Photo Calibration workflow in Telegram bot."""

    def __init__(self, bot: Any, print_workflow: Any = None) -> None:
        self.bot = bot
        self.print_workflow = print_workflow
        self._sessions: dict[int, CalibrationSession] = {}
        self._proposals: dict[str, dict[str, Any]] = {}
        self._timers: dict[int, threading.Timer] = {}
        self._preselected_materials: dict[int, str] = {}
        self._preselected_slots: dict[int, tuple[int | None, int]] = {}
        self.auto_analyze_delay: float = 3.0
        self._lock = threading.RLock()
        self._executor = ThreadPoolExecutor(max_workers=2, thread_name_prefix="bambu-calib")

    def handle_command(
        self, chat_id: int, material: str | None = None, slot_info: tuple[int | None, int] | None = None
    ) -> None:
        """Handle /calibrate command: display interactive test selection menu."""
        with self._lock:
            if material:
                self._preselected_materials[chat_id] = material
            if slot_info:
                self._preselected_slots[chat_id] = slot_info

        mat_info = f" ({material})" if material else ""
        text = (
            f"🎯 *Калібрування 3D-друку (Closed-Loop Photo Calibration){mat_info}*\n\n"
            "Оберіть тестову модель для запуску друку. Після друку надішліть фото готового результату сюди — "
            "штучний інтелект проаналізує дефекти друку та запропонує числові коригування параметрів:\n\n"
            "• 📦 *Калібрувальний кубик 20 мм* — оцінка Flow Ratio (екструзія) та K-Factor (Pressure Advance/кути)\n"
            "• 📄 *Тест 1-го шару (Bed Adhesion)* — адгезія, рівномірність столу та температура\n"
            "• 🗼 *Тест стрингінгу (Retraction)* — натягування ниток та довжина/швидкість відкату"
        )
        self.bot.send_message(chat_id, text, reply_markup=CALIBRATION_MENU_KEYBOARD)

    def handle_callback(self, chat_id: int, msg_id: int | None, query_id: str, data: str) -> None:
        """Route calib:* callbacks."""
        if data == "calib:close":
            self.bot.answer_callback_query(query_id, "Калібрування скасовано")
            with self._lock:
                timer = self._timers.pop(chat_id, None)
                if timer:
                    timer.cancel()
                self._sessions.pop(chat_id, None)
            self.bot.send_message(chat_id, "Меню калібрування закрито.")
            return

        if data == "calib:analyze" or data.startswith("calib:analyze:"):
            with self._lock:
                session = self._sessions.get(chat_id)
                if not session or not session.photos:
                    self.bot.answer_callback_query(query_id, "Немає фото для аналізу")
                    return
                if session.analyzing:
                    self.bot.answer_callback_query(query_id, "Аналіз уже виконується")
                    return
            self.bot.answer_callback_query(query_id, "Запускаю аналіз...")
            self._trigger_analysis(chat_id)
            return

        if data.startswith("calib:test:"):
            test_type = data.split(":", 2)[2]
            if test_type not in TEST_NAMES:
                self.bot.answer_callback_query(query_id, "Невідомий тест")
                return

            self.bot.answer_callback_query(query_id, f"Готую {TEST_NAMES[test_type]}...")
            self._start_test(chat_id, test_type)
            return

        if data.startswith("calib:apply:"):
            token = data.split(":", 2)[2]
            with self._lock:
                proposal = self._proposals.get(token)

            if not proposal:
                self.bot.answer_callback_query(query_id, "⚠️ Пропозиція застаріла або вже застосована")
                return

            if proposal.get("chat_id") is not None and proposal.get("chat_id") != chat_id:
                self.bot.answer_callback_query(query_id, "⚠️ Пропозиція призначена для іншого чату")
                return

            if time.time() - proposal.get("created_at", 0) > 1800:
                with self._lock:
                    self._proposals.pop(token, None)
                self.bot.answer_callback_query(query_id, "⚠️ Термін дії пропозиції закінчився")
                return

            with self._lock:
                self._proposals.pop(token, None)

            self.bot.answer_callback_query(query_id, "Параметри застосовано!")
            material = proposal.get("material", "PETG")
            overrides = proposal.get("overrides", {})
            save_calibration_overrides(material, overrides, config.workdir())

            with self._lock:
                timer = self._timers.pop(chat_id, None)
                if timer:
                    timer.cancel()
                self._sessions.pop(chat_id, None)

            self.bot.send_message(
                chat_id,
                f"✅ Параметри успішно збережено для *{material}*:\n"
                + "\n".join(f"• `{k}`: `{v}`" for k, v in overrides.items())
                + "\n\nНаступні друки цим пластиком використовуватимуть оновлені налаштування."
            )
            return

        if data.startswith("calib:reject"):
            token = data.split(":", 2)[2] if data.count(":") == 2 else None
            with self._lock:
                if token:
                    proposal = self._proposals.get(token)
                    if proposal and proposal.get("chat_id") is not None and proposal.get("chat_id") != chat_id:
                        self.bot.answer_callback_query(query_id, "⚠️ Пропозиція призначена для іншого чату")
                        return
                    self._proposals.pop(token, None)
                timer = self._timers.pop(chat_id, None)
                if timer:
                    timer.cancel()
            self.bot.answer_callback_query(query_id, "Відхилено")
            self.bot.send_message(chat_id, "❌ Калібрувальні налаштування відхилено.")
            return

    def _resolve_recent_test_type_and_material(self, chat_id: int) -> tuple[str, str]:
        """Infer test type and material from recent journal events or fallback to defaults."""
        test_type = "cube"
        material = self._resolve_active_material(chat_id)
        try:
            for event in reversed(self.bot.journal.read_events(limit=100)):
                if event.get("kind") == "telegram_start_result":
                    data = event.get("data", {})
                    if data.get("chat_id") == chat_id and data.get("sent"):
                        title = str(data.get("title", "")).lower()
                        if "retraction" in title or "string" in title:
                            test_type = "retraction"
                        elif "first_layer" in title or "bed" in title:
                            test_type = "first_layer"
                        elif "cube" in title:
                            test_type = "cube"
                        break
                elif event.get("kind") == "own_command":
                    data = event.get("data", {})
                    presets = data.get("presets_used", {}).get("filaments", [])
                    if presets:
                        preset_name = presets[0]
                        if "PLA" in preset_name.upper():
                            material = "PLA"
                        elif "PETG" in preset_name.upper():
                            material = "PETG"
                        elif "ABS" in preset_name.upper():
                            material = "ABS"
                        elif "TPU" in preset_name.upper():
                            material = "TPU"
                        if material:
                            break
        except Exception:
            pass
        return test_type, material or "PETG"

    def _resolve_active_material(self, chat_id: int) -> str:
        """Determine material for the current session (from AMS or draft or default PETG)."""
        with self._lock:
            pending = self._preselected_materials.pop(chat_id, None)
            if pending:
                return pending
        if self.print_workflow:
            try:
                draft = self.print_workflow._drafts.get(chat_id)
                if draft and getattr(draft, "tray", None) and draft.tray.get("material"):
                    return str(draft.tray["material"])
                trays = self.print_workflow.backend.ams()
                if trays and trays[0].get("material"):
                    return str(trays[0]["material"])
            except Exception:
                pass
        return "PETG"

    def _start_test(self, chat_id: int, test_type: str) -> None:
        """Load test STL into print_workflow via virtual document cache."""
        try:
            stl_bytes, file_name = get_test_model_bytes(test_type)
            material = self._resolve_active_material(chat_id)
            with self._lock:
                slot_info = self._preselected_slots.pop(chat_id, None)

            with self._lock:
                self._sessions[chat_id] = CalibrationSession(
                    chat_id=chat_id,
                    test_type=test_type,
                    material=material,
                    file_name=file_name,
                    started_at=time.time(),
                    expires_at=time.time() + CALIBRATION_TTL,
                )

            virtual_id = f"virtual:calib_{uuid.uuid4().hex[:10]}"
            if not hasattr(self.bot, "_virtual_files"):
                self.bot._virtual_files = {}
            self.bot._virtual_files[virtual_id] = stl_bytes

            doc_meta = {
                "file_id": virtual_id,
                "file_name": file_name,
                "file_size": len(stl_bytes),
                "calibration_type": test_type,
            }

            self.bot.send_message(
                chat_id,
                f"✓ Завантажено калібрувальний тест «{TEST_NAMES.get(test_type, test_type)}» ({len(stl_bytes) / 1024:.1f} КБ).\n"
                "Відкриваю стіл підготовки до друку..."
            )

            if self.print_workflow:
                self.print_workflow.receive_document(chat_id, doc_meta, private=True)
                if slot_info:
                    draft = getattr(self.print_workflow, "_drafts", {}).get(chat_id)
                    if draft and hasattr(draft, "trays"):
                        u_tgt, s_tgt = slot_info
                        for t in draft.trays:
                            if t.get("unit") == u_tgt and t.get("slot") == s_tgt:
                                draft.tray = t
                                if getattr(draft, "models", None):
                                    draft.models[0].tray = t
                                break
            else:
                self.bot.send_message(chat_id, "⚠️ Модуль підготовки друку не підключено. Спробуйте пізніше.")
        except Exception as exc:
            log.exception("Failed to launch calibration test %s for chat %s: %s", test_type, chat_id, exc)
            self.bot.send_message(chat_id, f"❌ Помилка підготовки тесту: {exc}")

    def has_active_calibration(self, chat_id: int) -> bool:
        """Check if chat currently has an active, non-expired calibration session."""
        with self._lock:
            session = self._sessions.get(chat_id)
            if session and time.time() < session.expires_at:
                return True
            if session:
                timer = self._timers.pop(chat_id, None)
                if timer:
                    timer.cancel()
                self._sessions.pop(chat_id, None)
            return False

    def is_calibration_photo(self, chat_id: int, caption: str = "") -> bool:
        """Detect whether an incoming photo is related to a calibration test."""
        if self.has_active_calibration(chat_id):
            return True
        cap_lower = caption.lower()
        keywords = ("calib", "калібр", "cube", "кубик", "перший шар", "first layer", "retraction", "стринг")
        if any(kw in cap_lower for kw in keywords):
            return True
        # Check journal for recent start of a calib model
        try:
            for event in reversed(self.bot.journal.read_events(limit=500)):
                if event.get("kind") == "telegram_start_result":
                    data = event.get("data", {})
                    if data.get("chat_id") == chat_id and data.get("sent"):
                        title = str(data.get("title", "")).lower()
                        if any(kw in title for kw in ("calib", "калібр", "cube", "кубик", "retraction", "стринг", "tower")):
                            return True
                        break
        except Exception:
            pass
        return False

    def handle_photo(
        self,
        chat_id: int,
        photo: dict,
        caption: str = "",
        media_group_id: str | None = None,
    ) -> None:
        """Handle incoming calibration photo, accumulating into active session."""
        if not self.bot.journal.is_chat_allowed(chat_id):
            return
        size = photo.get("file_size", 0)
        if not photo.get("file_id") or type(size) is not int or not 0 < size <= MAX_DOCUMENT_BYTES:
            self.bot.send_message(chat_id, "Надішліть фото калібрувального тесту до 20 МБ.")
            return

        with self._lock:
            session = self._sessions.get(chat_id)
            if not session or time.time() >= session.expires_at:
                inferred_type, inferred_mat = self._resolve_recent_test_type_and_material(chat_id)
                session = CalibrationSession(
                    chat_id=chat_id,
                    test_type=inferred_type,
                    material=inferred_mat,
                )
                self._sessions[chat_id] = session
            if caption and not session.caption:
                session.caption = caption

            # Cancel existing timer
            timer = self._timers.pop(chat_id, None)
            if timer:
                timer.cancel()

        try:
            data = self.bot.download_document(photo["file_id"], MAX_DOCUMENT_BYTES)
            if not data or len(data) > MAX_DOCUMENT_BYTES:
                raise ValueError("Invalid image size")
        except Exception as exc:
            log.warning("Failed to download calibration photo for chat %s: %s", chat_id, exc)
            self.bot.send_message(chat_id, "Не вдалося завантажити фото тесту.")
            return

        session_dir = Path(tempfile.gettempdir()) / f"bambu-calib-{chat_id}"
        session_dir.mkdir(parents=True, exist_ok=True)

        with self._lock:
            idx = len(session.photos) + 1
            frame_path = session_dir / f"frame_{idx}_{uuid.uuid4().hex[:6]}.jpg"
            frame_path.write_bytes(data)
            session.photos.append(frame_path)
            photo_count = len(session.photos)

        if photo_count >= 3:
            self.bot.send_message(
                chat_id,
                f"📸 Отримано фото ({photo_count}/3). Запускаю аналіз...",
            )
            self._trigger_analysis(chat_id)
        else:
            status_text = (
                f"📸 Отримано фото ({photo_count}/3). "
                "Ви можете надіслати ще ракурси (Top, 45° кут, Bottom) або запустити аналіз."
            )
            markup = {
                "inline_keyboard": [
                    [{"text": f"🔍 Проаналізувати ({photo_count} фото)", "callback_data": "calib:analyze"}]
                ]
            }
            self.bot.send_message(chat_id, status_text, reply_markup=markup)

            if self.auto_analyze_delay is not None and self.auto_analyze_delay > 0:
                with self._lock:
                    timer = threading.Timer(self.auto_analyze_delay, self._on_auto_analyze_timeout, args=(chat_id,))
                    timer.daemon = True
                    self._timers[chat_id] = timer
                    timer.start()

    def receive_photo(
        self,
        chat_id: int,
        photo: dict,
        caption: str = "",
        media_group_id: str | None = None,
    ) -> None:
        """Analyze a calibration test photo or accumulate into active session."""
        self.handle_photo(chat_id, photo, caption=caption, media_group_id=media_group_id)

    def _on_auto_analyze_timeout(self, chat_id: int) -> None:
        """Auto-trigger analysis if debounce timer expired without new photos."""
        self._trigger_analysis(chat_id)

    def _trigger_analysis(self, chat_id: int) -> None:
        """Launch background vision analysis for accumulated calibration photos."""
        with self._lock:
            timer = self._timers.pop(chat_id, None)
            if timer:
                timer.cancel()

            session = self._sessions.get(chat_id)
            if not session or not session.photos:
                return
            if session.analyzing:
                return
            session.analyzing = True
            test_type = session.test_type
            material = session.material
            caption = session.caption
            frames = list(session.photos)

        self.bot.send_message(chat_id, "⏳ Аналізую фото калібрувального тесту за допомогою AI-зору...")

        if self._executor._shutdown:
            self._executor = ThreadPoolExecutor(max_workers=2, thread_name_prefix="bambu-calib")

        def run():
            try:
                from .vision import evaluate_calibration
                context_hint = f"Test: {test_type} ({TEST_NAMES.get(test_type, test_type)}). Material: {material}. User note: {caption}"
                result = evaluate_calibration(frames, prompt_context=context_hint)

                flow_delta = float(result.get("flow_ratio_delta", 0.0))
                k_factor = float(result.get("k_factor", 0.0))
                bed_temp_delta = float(result.get("bed_temperature_delta", 0.0))
                nozzle_temp_delta = max(-10.0, min(10.0, float(result.get("nozzle_temperature_delta", 0.0))))
                overhang_fan_speed_delta = max(-30.0, min(30.0, float(result.get("overhang_fan_speed_delta", 0.0))))
                bridge_speed_delta = max(-25.0, min(25.0, float(result.get("bridge_speed_delta", 0.0))))
                reason = str(result.get("reason", "Аналіз завершено."))

                # Calculate new target values based on current overrides or defaults
                existing_map = load_calibration_overrides(config.workdir())
                existing_calib = find_calibration_for_preset(material, existing_map) or {}

                base_flow = float(existing_calib.get("filament_flow_ratio", 0.98 if "PETG" in material.upper() else 1.0))
                new_flow = max(0.70, min(1.30, round(base_flow + flow_delta, 2)))

                if k_factor > 0:
                    new_k = max(0.005, min(0.10, round(k_factor, 4)))
                else:
                    new_k = float(existing_calib.get("k_value", 0.032))

                base_bed_temp = int(existing_calib.get("hot_plate_temp", 70 if "PETG" in material.upper() else 55))
                new_bed_temp = max(35, min(100, int(base_bed_temp + bed_temp_delta)))

                overrides: dict[str, Any] = {
                    "filament_flow_ratio": new_flow,
                    "k_value": new_k,
                }
                if bed_temp_delta != 0:
                    overrides["hot_plate_temp"] = new_bed_temp

                # ponytail: Bambu Generic preset defaults (PETG 255, PLA 220); read the sliced preset if other filaments drift
                base_nozzle_temp = int(existing_calib.get("nozzle_temperature", 255 if "PETG" in material.upper() else 220))
                new_nozzle_temp = max(190, min(280, int(base_nozzle_temp + nozzle_temp_delta)))
                if nozzle_temp_delta != 0:
                    overrides["nozzle_temperature"] = new_nozzle_temp

                # ponytail: Generic PETG / 0.20mm Standard @BBL P2S effective defaults
                # (overhang_fan_speed=90, process bridge_speed=50); reading the sliced preset is the upgrade path.
                base_overhang_fan_speed = int(existing_calib.get("overhang_fan_speed", 90))
                base_bridge_speed = int(existing_calib.get("filament_bridge_speed", 50))
                new_overhang_fan_speed = max(30, min(100, int(base_overhang_fan_speed + overhang_fan_speed_delta)))
                new_bridge_speed = max(10, min(80, int(base_bridge_speed + bridge_speed_delta)))
                if overhang_fan_speed_delta != 0:
                    overrides["overhang_fan_speed"] = new_overhang_fan_speed
                if bridge_speed_delta != 0:
                    overrides["filament_bridge_speed"] = new_bridge_speed

                token = uuid.uuid4().hex[:8]
                with self._lock:
                    self._proposals[token] = {
                        "material": material,
                        "overrides": overrides,
                        "chat_id": chat_id,
                        "created_at": time.time(),
                    }

                msg_lines = [
                    f"🎯 *Результати аналізу калібрування ({TEST_NAMES.get(test_type, test_type)})*\n",
                    f"📝 *Висновки AI*: {reason}\n",
                    "📊 *Розраховані параметри*:",
                    f"• Flow Ratio (потік): `{base_flow:.2f}` {flow_delta:+.2f} → новий: *`{new_flow:.2f}`*",
                    f"• K-Factor (Pressure Advance): *`{new_k:.4f}`*",
                    "_База: збережене калібрування_" if existing_calib else "_База: дефолт (збереженого калібрування немає)_",
                ]
                if bed_temp_delta != 0:
                    msg_lines.append(f"• Температура столу: `{int(bed_temp_delta):+d}°C` → нова: *`{new_bed_temp}°C`*")
                if nozzle_temp_delta != 0:
                    msg_lines.append(f"• Температура сопла: `{base_nozzle_temp}°C` {int(nozzle_temp_delta):+d} → нова: *`{new_nozzle_temp}°C`*")
                if overhang_fan_speed_delta != 0:
                    msg_lines.append(f"• Обдув нависань/мостів: `{base_overhang_fan_speed}%` {int(overhang_fan_speed_delta):+d} → новий: *`{new_overhang_fan_speed}%`*")
                if bridge_speed_delta != 0:
                    msg_lines.append(f"• Швидкість мостів: `{base_bridge_speed} мм/с` {int(bridge_speed_delta):+d} → нова: *`{new_bridge_speed} мм/с`*")

                msg_lines.append(f"\nБажаєте застосувати ці параметри до профілю *{material}*?")

                markup = {
                    "inline_keyboard": [
                        [{"text": f"⚙️ Застосувати ці параметри до {material}", "callback_data": f"calib:apply:{token}"}],
                        [{"text": "❌ Відхилити", "callback_data": f"calib:reject:{token}"}],
                    ]
                }

                self.bot.journal.record_event(
                    "calibration_analyzed",
                    data={
                        "chat_id": chat_id,
                        "material": material,
                        "test_type": test_type,
                        "flow_ratio_delta": flow_delta,
                        "k_factor": k_factor,
                        "bed_temperature_delta": bed_temp_delta,
                        "overhang_fan_speed_delta": overhang_fan_speed_delta,
                        "bridge_speed_delta": bridge_speed_delta,
                        "new_overrides": overrides,
                        "frames_count": len(frames),
                    },
                )
                self.bot.send_message(chat_id, "\n".join(msg_lines), reply_markup=markup)

            except Exception as exc:
                log.exception("Calibration vision analysis failed: %s", exc)
                self.bot.journal.record_event("calibration_photo_error", "warn", data={"error": str(exc)})
                self.bot.send_message(
                    chat_id,
                    "Фото отримано, але візуальний аналіз недоступний. Перевірте Claude CLI на сервері та спробуйте ще раз."
                )
            finally:
                with self._lock:
                    if chat_id in self._sessions:
                        session = self._sessions[chat_id]
                        session.analyzing = False
                        session.photos.clear()

        self._executor.submit(run)
