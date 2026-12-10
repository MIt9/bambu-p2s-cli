"""Telegram bot long-polling, owner allowlist access control, and alert delivery."""

from __future__ import annotations

import json
import logging
import math
import subprocess
import urllib.error
import urllib.parse
import urllib.request
import uuid
import time
from collections.abc import Callable
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from .. import config
from ..printer.client import PrinterSettings
from ..printer.commands import build_ams_drying, build_chamber_light, commands_enabled, drying_preset, send_command
from ..printer.report import (AmsUnit, PrinterStatus, Tray, error_meaning, hms_wiki_url, parse_ams_units,
                              parse_status, parse_trays)
from .journal import Journal, register_secret, sanitize_text

log = logging.getLogger("bambu_mcp.supervisor.telegram")

VISION_ACTIONS = {"resume": "▶️ Продовжити друк", "skip_objects": "⏭ Пропустити зіпсовані деталі",
                  "stop": "🛑 Зупинити друк", "wait_human": "👀 Подивитись самому"}
SPEED_BUTTONS = {"silent": "🐢 Тихо", "standard": "🚶 Стандарт", "sport": "⚡ Спорт"}
FEEDBACK_ANSWERS = ("ok", "підтримки", "спагеті", "відклеїлось", "інше")
MAIN_MENU_KEYBOARD = {
    "keyboard": [
        [{"text": "📊 Статус"}, {"text": "📸 Камера"}],
        [{"text": "🧵 AMS"}, {"text": "🔍 Пошук"}],
        [{"text": "🎯 Калібрування"}, {"text": "🛑 Зупинка"}],
    ],
    "resize_keyboard": True,
}


def _explain_codes(codes: list[str]) -> list[str]:
    lines: list[str] = []
    for code in codes:
        meaning = error_meaning(code)
        line = f"• {meaning}" if meaning else f"• Код {code}: {hms_wiki_url(code)}"
        if line not in lines:
            lines.append(line)
    return lines


def event_text(event: dict[str, Any]) -> str:
    """Human Ukrainian text for a supervisor event: what happened and what to do."""
    kind, data = event.get("kind"), event.get("data", {})
    icon = "🚨" if event.get("severity") == "alarm" else "⚠️"
    if kind == "auto_pause":
        inner = event_text({**event, "kind": data.get("trigger")})
        return "⏸ Бот поставив друк на паузу.\n" + inner + "\nПеревірте фото; якщо все гаразд — «▶️ Продовжити»."
    if kind == "state_transition" and data.get("to") == "PAUSE":
        codes = list(data.get("codes") or {})
        lines = [f"⏸ Принтер сам поставив друк на паузу ({data.get('file') or 'друк'})."]
        lines += _explain_codes(codes) or ["Причину принтер не повідомив — подивіться на його екран."]
        lines.append("Коли усунете причину — «▶️ Продовжити» нижче (сопло нагріється саме).")
        return "\n".join(lines)
    if kind == "state_transition" and data.get("to") == "FAILED":
        return f"🛑 Друк {data.get('file') or ''} зупинено.".replace("  ", " ")
    if kind in ("print_error", "hms_code"):
        return "\n".join([f"{icon} Сигнал принтера:", *_explain_codes([data.get("code", "")])])
    if kind == "layer_stall":
        return (f"{icon} Шар {data.get('layer')} не змінюється вже {data.get('stall_minutes')} хв. "
                "Можливо, друк завис — подивіться фото.")
    if kind == "temp_deviation":
        heater = "сопла" if data.get("heater") == "nozzle" else "столу"
        return (f"{icon} Температура {heater} {data.get('temp')}°C замість {data.get('target')}°C "
                "понад 3 хв. Перевірте нагрівач і обдув.")
    return f"{icon} {event.get('message', '')}"


def get_telegram_token() -> str:
    """Retrieve bot token from macOS Keychain with fallback to .secrets.json or environment."""
    import os
    import subprocess
    from ..config import home_dir

    try:
        proc = subprocess.run(
            ["security", "find-generic-password", "-a", "bambu", "-s", "bambu-telegram-bot", "-w"],
            capture_output=True,
            text=True,
            check=True,
        )
        found = proc.stdout.strip()
        if found:
            register_secret(found)
            return found
    except Exception:
        pass

    try:
        base = home_dir()
        candidates = [
            base / "config" / ".secrets.json",
            base / ".secrets.json",
            base.parent / "config" / ".secrets.json",
            base.parent / ".secrets.json",
            Path.home() / "bambu-ai" / "config" / ".secrets.json",
            Path.home() / "bambu-ai" / ".secrets.json",
            Path.home() / ".bambu-studio-ai" / ".secrets.json",
        ]
        for candidate in candidates:
            if candidate.is_file():
                data = json.loads(candidate.read_text(encoding="utf-8"))
                found = data.get("telegram_bot_token") or data.get("telegram_token")
                if found and isinstance(found, str) and found.strip():
                    token = found.strip()
                    register_secret(token)
                    return token
    except Exception:
        pass

    env_token = os.environ.get("TELEGRAM_BOT_TOKEN")
    if env_token:
        found = env_token.strip()
        register_secret(found)
        return found

    raise RuntimeError("Telegram bot token not found in Keychain or .secrets.json")


def format_slot_label(unit: int | None, slot: int) -> str:
    """Return studio-style slot name, e.g. A1, A2, Ext."""
    if unit is None:
        return "Ext"
    if unit >= 128:
        return f"HT{unit - 127}"
    return f"{chr(ord('A') + unit)}{slot + 1}"


def _unit_label(unit: int) -> str:
    """AMS unit name without slot: A, B, HT1."""
    label = format_slot_label(unit, 0)
    return label if unit >= 128 else label[:-1]


def format_calibration_summary(calib: dict[str, Any] | None) -> str:
    """Format calibration status line based on overrides map."""
    if not calib:
        return "⚪ Базовий профіль"
    flow = calib.get("filament_flow_ratio", calib.get("flow_ratio", calib.get("flow")))
    k = calib.get("k_value", calib.get("k", calib.get("k_factor", calib.get("pressure_advance"))))
    bed = calib.get("hot_plate_temp", calib.get("bed_temp", calib.get("bed_temperature")))

    flow_str = str(flow) if flow is not None else "—"
    k_str = str(k) if k is not None else "—"
    if bed is not None:
        bed_s = str(bed)
        bed_str = bed_s if bed_s.endswith("°C") else f"{bed_s}°C"
    else:
        bed_str = "—"
    return f"⚙️ Калібровано: Flow: {flow_str} | K: {k_str} | Bed: {bed_str}"


class TelegramBot:
    """Telegram bot interface using stdlib urllib, strictly enforcing allowlist."""

    def __init__(
        self,
        token: str,
        journal: Journal,
        printer_settings: PrinterSettings | None = None,
        get_status_fn: Callable[[], PrinterStatus | None] | None = None,
        grab_frame_fn: Callable[[], bytes | None] | None = None,
        urlopen_fn: Callable[..., Any] = urllib.request.urlopen,
        status_fn: Callable[[], Any] | None = None,
    ) -> None:
        self.token = token.strip()
        register_secret(self.token)
        self.journal = journal
        self.printer_settings = printer_settings
        self._status_fn = status_fn
        self.get_status_fn = get_status_fn
        self.grab_frame_fn = grab_frame_fn
        self.urlopen_fn = urlopen_fn
        self.base_url = f"https://api.telegram.org/bot{self.token}"
        self._pending_notes: dict[int, tuple[float, dict[str, Any]]] = {}
        self.approval_fn: Callable[[str, str], str] | None = None
        self.clear_job_fn: Callable[[], None] | None = None
        self.status_observed_at_fn: Callable[[], float | None] | None = None
        self.runtime_command_fn: Callable[[str, PrinterStatus], dict[str, Any]] | None = None
        self._control_tokens: dict[str, dict[str, Any]] = {}
        self._stop_confirmations: dict[str, dict[str, Any]] = {}
        self._print_workflow: Any = None
        self._virtual_files: dict[str, bytes] = {}
        self._menu_sent_chats: set[int] = set()
        from .search_workflow import SearchWorkflow
        self.search_workflow = SearchWorkflow(bot=self)
        from .calibration_workflow import CalibrationWorkflow
        self.calibration_workflow = CalibrationWorkflow(bot=self)

    @property
    def status_fn(self) -> Callable[[], Any] | None:
        return self._status_fn if self._status_fn is not None else self.get_status_fn

    @status_fn.setter
    def status_fn(self, value: Callable[[], Any] | None) -> None:
        self._status_fn = value

    @property
    def print_workflow(self) -> Any:
        return self._print_workflow

    @print_workflow.setter
    def print_workflow(self, value: Any) -> None:
        self._print_workflow = value
        if hasattr(self, "search_workflow") and self.search_workflow is not None:
            self.search_workflow.print_workflow = value
        if hasattr(self, "calibration_workflow") and self.calibration_workflow is not None:
            self.calibration_workflow.print_workflow = value

    def api_call(
        self,
        method: str,
        params: dict[str, Any] | None = None,
        multipart_files: dict[str, tuple[str, bytes, str]] | None = None,
        timeout: float = 30.0,
    ) -> dict[str, Any]:
        """Make an API call to Telegram bot API using urllib."""
        url = f"{self.base_url}/{method}"
        req_headers: dict[str, str] = {}
        data_bytes: bytes | None = None

        if multipart_files:
            boundary = f"----BambuSupervisorBoundary{uuid.uuid4().hex}"
            req_headers["Content-Type"] = f"multipart/form-data; boundary={boundary}"
            chunks: list[bytes] = []

            # Add plain fields
            if params:
                for k, v in params.items():
                    val_str = json.dumps(v) if isinstance(v, (dict, list)) else str(v)
                    chunks.append(f"--{boundary}\r\n".encode("utf-8"))
                    chunks.append(
                        f'Content-Disposition: form-data; name="{k}"\r\n\r\n{val_str}\r\n'.encode("utf-8")
                    )

            # Add files
            for field_name, (filename, file_bytes, content_type) in multipart_files.items():
                chunks.append(f"--{boundary}\r\n".encode("utf-8"))
                chunks.append(
                    f'Content-Disposition: form-data; name="{field_name}"; filename="{filename}"\r\n'.encode("utf-8")
                )
                chunks.append(f"Content-Type: {content_type}\r\n\r\n".encode("utf-8"))
                chunks.append(file_bytes)
                chunks.append(b"\r\n")

            chunks.append(f"--{boundary}--\r\n".encode("utf-8"))
            data_bytes = b"".join(chunks)
        elif params is not None:
            req_headers["Content-Type"] = "application/json"
            data_bytes = json.dumps(params).encode("utf-8")

        req = urllib.request.Request(url, data=data_bytes, headers=req_headers)

        retries = 3 if method != "getUpdates" else 1
        for attempt in range(retries):
            try:
                with self.urlopen_fn(req, timeout=timeout) as resp:
                    resp_bytes = resp.read()
                    return json.loads(resp_bytes.decode("utf-8"))
            except urllib.error.HTTPError as err:
                err_body = ""
                try:
                    err_body = err.read().decode("utf-8", errors="replace")
                except Exception:
                    pass
                sanitized = sanitize_text(f"Telegram HTTP {err.code}: {err.reason} - {err_body}")
                if err.code in (429, 500, 502, 503, 504) and attempt < retries - 1:
                    time.sleep(0.5 * (attempt + 1))
                    continue
                log.warning("Telegram API error: %s", sanitized)
                return {"ok": False, "error_code": err.code, "description": sanitized}
            except Exception as exc:
                if attempt < retries - 1:
                    time.sleep(0.5 * (attempt + 1))
                    continue
                sanitized = sanitize_text(f"Telegram request failed: {exc}")
                log.warning("Telegram exception: %s", sanitized)
                return {"ok": False, "description": sanitized}
        return {"ok": False, "description": "Request failed after retries"}

    def send_message(
        self,
        chat_id: int,
        text: str,
        reply_markup: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Send plain text message to a chat."""
        payload: dict[str, Any] = {"chat_id": chat_id, "text": sanitize_text(text)}
        if reply_markup:
            payload["reply_markup"] = reply_markup
        return self.api_call("sendMessage", params=payload)

    def edit_message_text(
        self,
        chat_id: int,
        message_id: int,
        text: str,
        reply_markup: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Edit text and reply markup of an existing message."""
        payload: dict[str, Any] = {
            "chat_id": chat_id,
            "message_id": message_id,
            "text": sanitize_text(text),
        }
        if reply_markup is not None:
            payload["reply_markup"] = reply_markup
        return self.api_call("editMessageText", params=payload)

    def delete_message(self, chat_id: int, message_id: int) -> dict[str, Any]:
        """Delete a message in a chat."""
        return self.api_call("deleteMessage", params={"chat_id": chat_id, "message_id": message_id})

    def send_photo(
        self,
        chat_id: int,
        photo_bytes: bytes | str,
        caption: str = "",
        reply_markup: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Send photo with caption to a chat (photo_bytes can be image bytes or a public URL string)."""
        params: dict[str, Any] = {"chat_id": chat_id}
        if caption:
            params["caption"] = sanitize_text(caption)
        if reply_markup:
            params["reply_markup"] = reply_markup

        if isinstance(photo_bytes, str):
            params["photo"] = photo_bytes
            return self.api_call("sendPhoto", params=params)

        png = photo_bytes.startswith(b"\x89PNG\r\n\x1a\n")
        files = {"photo": ("frame.png" if png else "frame.jpg", photo_bytes, "image/png" if png else "image/jpeg")}
        return self.api_call("sendPhoto", params=params, multipart_files=files)

    def send_milestone_photo(self, caption: str) -> bool:
        """Capture camera frame with chamber light and send milestone photo to all allowed chats."""
        allowed_chats = self.journal.get_all_allowed()
        if not allowed_chats:
            return False

        photo_bytes = self._capture_photo()
        if not photo_bytes:
            log.warning("Камера не відповідає або кадр None для milestone: %s", sanitize_text(caption))
            self.journal.record_event(
                kind="camera_warning",
                severity="warn",
                message=f"Камера не відповідає або кадр None ({caption})",
                data={"caption": caption},
            )
            return False

        self.journal.record_event(
            kind="milestone_photo",
            severity="info",
            message=caption,
            data={"caption": caption, "chats": allowed_chats},
        )
        sent_any = False
        for chat_id in allowed_chats:
            try:
                res = self.send_photo(chat_id, photo_bytes, caption=caption)
                if isinstance(res, dict) and res.get("ok"):
                    sent_any = True
            except Exception as exc:
                log.warning("Failed to send milestone photo to chat %s: %s", chat_id, sanitize_text(str(exc)))
        return sent_any

    def download_document(self, file_id: str, max_bytes: int) -> bytes:
        """Download a bounded Telegram file without exposing its token-bearing URL."""
        if hasattr(self, "_virtual_files") and file_id in self._virtual_files:
            return self._virtual_files.pop(file_id)
        from .print_workflow import WorkflowError
        result = self.api_call("getFile", params={"file_id": file_id})
        remote = result.get("result", {}) if result.get("ok") else {}
        path = remote.get("file_path") if isinstance(remote, dict) else None
        size = remote.get("file_size") if isinstance(remote, dict) else None
        if (not isinstance(path, str) or not path or path.startswith("/") or ".." in path.split("/")
                or (size is not None and (not isinstance(size, int) or size > max_bytes))):
            raise WorkflowError("Telegram не надав доступний файл потрібного розміру.")
        url = f"https://api.telegram.org/file/bot{self.token}/{urllib.parse.quote(path, safe='/')}"
        data = None
        for attempt in range(3):
            try:
                with self.urlopen_fn(urllib.request.Request(url), timeout=30) as response:
                    data = response.read(max_bytes + 1)
                    break
            except Exception:
                if attempt < 2:
                    time.sleep(0.5 * (attempt + 1))
                    continue
                raise WorkflowError("Не вдалося завантажити файл із Telegram.") from None
        if not data:
            raise WorkflowError("Не вдалося завантажити файл із Telegram.")
        if len(data) > max_bytes:
            raise WorkflowError("Файл перевищує дозволений розмір.")
        return data

    def answer_callback_query(self, callback_query_id: str, text: str = "") -> dict[str, Any]:
        """Acknowledge inline button press."""
        payload = {"callback_query_id": callback_query_id}
        if text:
            payload["text"] = sanitize_text(text)
        return self.api_call("answerCallbackQuery", params=payload)

    def get_updates(self, offset: int = 0, timeout: int = 20) -> list[dict[str, Any]]:
        """Poll updates from Telegram."""
        res = self.api_call("getUpdates", params={"offset": offset, "timeout": timeout}, timeout=timeout + 10)
        if isinstance(res, dict) and res.get("ok"):
            return res.get("result", [])
        if isinstance(res, dict) and not res.get("ok"):
            err_desc = res.get("description", "Request failed")
            raise RuntimeError(f"getUpdates failed: {err_desc}")
        return []

    def format_status_text(self, status: PrinterStatus | None) -> str:
        """Format current printer status into concise text."""
        if not status:
            return "Стан принтера: інформація недоступна."

        state = status.state or "НЕВІДОМО"
        if state == "IDLE":
            lines = [
                "Стан: Вільний (IDLE) 🟢",
                "Файл: немає активного друку",
                f"Сопло: {status.nozzle_temp or 0}°C (ціль: {status.nozzle_target or 0}°C)",
                f"Стіл: {status.bed_temp or 0}°C (ціль: {status.bed_target or 0}°C)",
            ]
        elif state == "FINISH":
            lines = [
                "Стан: Друк завершено (FINISH) ✅",
                f"Файл: {status.file or 'немає активного друку'}",
                f"Прогрес: 100% (шарів: {status.total_layers or status.layer or 0})",
                f"Сопло: {status.nozzle_temp or 0}°C (ціль: {status.nozzle_target or 0}°C)",
                f"Стіл: {status.bed_temp or 0}°C (ціль: {status.bed_target or 0}°C)",
            ]
        elif state == "FAILED":
            pct = status.progress_pct if status.progress_pct is not None else 0
            lines = [
                "Стан: Зупинено / Помилка (FAILED) 🛑",
                f"Файл: {status.file or 'немає активного друку'}",
                f"Прогрес: {pct}% (шар: {status.layer or 0}/{status.total_layers or 0})",
                f"Сопло: {status.nozzle_temp or 0}°C (ціль: {status.nozzle_target or 0}°C)",
                f"Стіл: {status.bed_temp or 0}°C (ціль: {status.bed_target or 0}°C)",
            ]
        else:
            pct = status.progress_pct if status.progress_pct is not None else 0
            if status.total_layers and status.layer and status.layer >= status.total_layers and pct >= 99:
                pct_str = "100% (завершення)"
            else:
                pct_str = f"{pct}%"
            lines = [
                f"Стан: {state}",
                f"Прогрес: {pct_str}",
                f"Шар: {status.layer or 0}/{status.total_layers or 0}",
                f"Сопло: {status.nozzle_temp or 0}°C (ціль: {status.nozzle_target or 0}°C)",
                f"Стіл: {status.bed_temp or 0}°C (ціль: {status.bed_target or 0}°C)",
                f"Файл: {status.file or 'немає активного друку'}",
            ]
        if status.speed and state not in ("IDLE", "FINISH"):
            lines.append(f"Швидкість: {status.speed}")
        age = self._status_age()
        if age is None:
            lines.append("Актуальність даних: невідома")
        else:
            lines.append(f"Дані отримано {int(age)} с тому" + (" — застарілі" if age > 120 else ""))
        if status.remaining_min is not None and status.state in ("RUNNING", "PREPARE", "PAUSE"):
            hours, minutes = divmod(status.remaining_min, 60)
            lines.append(f"Залишилось: {hours} год {minutes} хв")
            if status.state == "PAUSE":
                lines.append("Час завершення буде уточнено після продовження друку")
            elif age is not None and age <= 120:
                observed = datetime.now().astimezone() - timedelta(seconds=age)
                finish = observed + timedelta(minutes=status.remaining_min)
                lines.append(f"Орієнтовне завершення: {finish:%d.%m %H:%M %Z}")
            else:
                lines.append("Час завершення недоступний без свіжого стану")
        if status.print_error:
            lines.append(f"Помилка {status.print_error}:")
            lines += _explain_codes([status.print_error])
        return "\n".join(lines)

    def _status_age(self) -> float | None:
        observed = self.status_observed_at_fn() if self.status_observed_at_fn else None
        if observed is None or not isinstance(observed, (int, float)) or not math.isfinite(observed):
            return None
        age = time.time() - observed
        return age if age >= 0 else None

    def _fresh_status(self) -> PrinterStatus | None:
        age = self._status_age()
        return self.get_status_fn() if self.get_status_fn and age is not None and age <= 120 else None

    def _control_job_key(self, status: PrinterStatus) -> tuple[Any, ...]:
        start = self.journal.latest_start(status.file)
        boundary = next((e["ts"] for e in reversed(self.journal.read_events(limit=0))
                         if e.get("kind") == "state_transition"
                         and e.get("data", {}).get("to") == "RUNNING"
                         and e.get("data", {}).get("from") != "PAUSE"), None)
        return status.file, status.total_layers, start.get("start_ts"), boundary

    def status_keyboard(self, chat_id: int, status: PrinterStatus | None = None) -> dict[str, Any]:
        rows = [[{"text": "Статус", "callback_data": "ctl:status"},
                 {"text": "Камера", "callback_data": "ctl:photo"}]]
        self._control_tokens = {k: v for k, v in self._control_tokens.items()
                                if v["expires"] > time.time() and v["chat_id"] != chat_id}
        status = status or self._fresh_status()
        if status and status.file and status.state in ("RUNNING", "PAUSE"):
            token = uuid.uuid4().hex[:16]
            self._control_tokens[token] = {"chat_id": chat_id, "job": self._control_job_key(status),
                                           "status": status, "expires": time.time() + 600}
            controls = []
            if status.state == "RUNNING":
                controls.append({"text": "Пауза", "callback_data": f"ctl:pause:{token}"})
            else:
                controls.append({"text": "▶️ Продовжити", "callback_data": f"ctl:resume:{token}"})
            controls.append({"text": "Зупинити", "callback_data": f"ctl:stop:{token}"})
            rows.append(controls)
            if status.state == "RUNNING":
                rows.append([{"text": ("✓ " if status.speed == level else "") + label,
                              "callback_data": f"ctl:speed_{level}:{token}"}
                             for level, label in SPEED_BUTTONS.items()])
        elif status and (status.state in ("FINISH", "FAILED", "COMPLETE", "SUCCESS") or (status.file and status.state not in ("RUNNING", "PAUSE"))):
            rows.append([{"text": "🧹 Очистити статус", "callback_data": "ctl:clear_status"}])
        return {"inline_keyboard": rows}

    def _show_status(self, chat_id: int) -> None:
        status = self.get_status_fn() if self.get_status_fn else None
        self.send_message(chat_id, self.format_status_text(status), reply_markup=self.status_keyboard(chat_id))

    def _fetch_printer_status_data(self) -> Any:
        fn = getattr(self, "status_fn", None) or getattr(self, "get_status_fn", None)
        if callable(fn):
            try:
                return fn()
            except Exception as exc:
                log.warning("Printer status fetch failed: %s", exc)
        return None

    def _get_trays_from_status(self, status_data: Any) -> list[Tray]:
        if status_data is None:
            return []
        if isinstance(status_data, dict):
            report = status_data.get("print", status_data) if isinstance(status_data.get("print"), dict) else status_data
            try:
                return parse_trays(report)
            except Exception as exc:
                log.warning("parse_trays failed on dict: %s", exc)
                return []
        if hasattr(status_data, "trays"):
            return list(status_data.trays)
        try:
            return parse_trays(status_data)
        except Exception as exc:
            log.warning("parse_trays failed on object: %s", exc)
            return []

    def _build_ams_card(self) -> tuple[str, dict[str, Any]]:
        status_data = self._fetch_printer_status_data()
        if status_data is None:
            text = (
                "🧵 Стан AMS та котушок філаменту:\n\n"
                "⚠️ Дані стану принтера недоступні. Перевірте з'єднання з принтером."
            )
            markup = {
                "inline_keyboard": [
                    [
                        {"text": "🔄 Оновити", "callback_data": "ams:refresh"},
                        {"text": "❌ Закрити", "callback_data": "ams:close"},
                    ]
                ]
            }
            return text, markup

        trays = self._get_trays_from_status(status_data)

        from .calibration_workflow import find_calibration_for_preset, load_calibration_overrides
        overrides_map: dict[str, dict[str, Any]] = {}
        try:
            overrides_map = load_calibration_overrides(config.workdir())
        except Exception as exc:
            log.warning("Failed to load calibration overrides: %s", exc)

        unit_ids: list[int] = []
        if isinstance(status_data, dict):
            report = status_data.get("print", status_data) if isinstance(status_data.get("print"), dict) else status_data
            raw_ams = report.get("ams", {}) if isinstance(report.get("ams"), dict) else {}
            for u in raw_ams.get("ams", []):
                if isinstance(u, dict) and u.get("id") is not None:
                    try:
                        unit_ids.append(int(u["id"]))
                    except (ValueError, TypeError):
                        pass
        if not unit_ids:
            ams_units_in_trays = {t.unit for t in trays if t.unit is not None}
            unit_ids = sorted(ams_units_in_trays) if ams_units_in_trays else [0]

        tray_map: dict[tuple[int | None, int], Tray] = {}
        for t in trays:
            tray_map[(t.unit, t.slot)] = t

        lines = ["🧵 Стан AMS та котушок філаменту:"]
        occupied_buttons: list[tuple[Tray, str]] = []
        units = {a.id: a for a in self._get_ams_units(status_data)}
        dry_buttons: list[dict[str, str]] = []

        for u in unit_ids:
            unit = units.get(u)
            if unit is not None:
                lines.append(f"\n{self._format_ams_unit(unit)}")
                dry_buttons.extend(self._dry_buttons(unit, [t for t in trays if t.unit == u]))
            for s in range(4):
                slot_label = format_slot_label(u, s)
                tray = tray_map.get((u, s))
                if tray is not None:
                    occupied_buttons.append((tray, slot_label))
                    brand = tray.name.strip() if tray.name else ""
                    mat = tray.material.strip() if tray.material else ""
                    if brand and mat:
                        brand_mat = brand if mat.upper() in brand.upper() else f"{brand} {mat}"
                    else:
                        brand_mat = brand or mat or "Філамент"
                    feeding_str = " 🟢 Подається" if tray.active else ""
                    lines.append(f"\n• Слот {slot_label}: {brand_mat}{feeding_str}")

                    details = []
                    if tray.color:
                        details.append(f"Колір: {tray.color}")
                    rem = f"{tray.remaining_pct}%" if tray.remaining_pct is not None else "невідомо"
                    details.append(f"Залишок: {rem}")
                    lines.append(f"  {' | '.join(details)}")

                    calib = (
                        find_calibration_for_preset(tray.name, overrides_map)
                        or find_calibration_for_preset(f"{tray.name} {tray.material}".strip(), overrides_map)
                        or find_calibration_for_preset(tray.material, overrides_map)
                        or (find_calibration_for_preset(tray.filament_id, overrides_map) if tray.filament_id else None)
                    )
                    lines.append(f"  {format_calibration_summary(calib)}")
                else:
                    lines.append(f"\n• Слот {slot_label}: [Пусто]")

        ext_tray = tray_map.get((None, 0))
        if ext_tray is not None:
            occupied_buttons.append((ext_tray, "Ext"))
            brand = ext_tray.name.strip() if ext_tray.name else ""
            mat = ext_tray.material.strip() if ext_tray.material else ""
            if brand and mat:
                brand_mat = brand if mat.upper() in brand.upper() else f"{brand} {mat}"
            else:
                brand_mat = brand or mat or "Філамент"
            feeding_str = " 🟢 Подається" if ext_tray.active else ""
            lines.append(f"\n• Слот Ext (External Spool): {brand_mat}{feeding_str}")

            details = []
            if ext_tray.color:
                details.append(f"Колір: {ext_tray.color}")
            rem = f"{ext_tray.remaining_pct}%" if ext_tray.remaining_pct is not None else "невідомо"
            details.append(f"Залишок: {rem}")
            lines.append(f"  {' | '.join(details)}")

            calib = (
                find_calibration_for_preset(ext_tray.name, overrides_map)
                or find_calibration_for_preset(f"{ext_tray.name} {ext_tray.material}".strip(), overrides_map)
                or find_calibration_for_preset(ext_tray.material, overrides_map)
                or (find_calibration_for_preset(ext_tray.filament_id, overrides_map) if ext_tray.filament_id else None)
            )
            lines.append(f"  {format_calibration_summary(calib)}")
        else:
            lines.append("\n• Слот Ext (External Spool): [Пусто]")

        calib_buttons = []
        for tray, slot_label in occupied_buttons:
            u_tag = "ext" if tray.unit is None else str(tray.unit)
            calib_buttons.append({
                "text": f"🎯 Калібрувати {slot_label}",
                "callback_data": f"ams:calib:{u_tag}:{tray.slot}",
            })

        keyboard: list[list[dict[str, str]]] = []
        for i in range(0, len(calib_buttons), 2):
            keyboard.append(calib_buttons[i : i + 2])
        keyboard.extend([b] for b in dry_buttons)
        keyboard.append([
            {"text": "🔄 Оновити", "callback_data": "ams:refresh"},
            {"text": "❌ Закрити", "callback_data": "ams:close"},
        ])

        return "\n".join(lines), {"inline_keyboard": keyboard}

    def _get_ams_units(self, status_data: Any) -> list[AmsUnit]:
        if hasattr(status_data, "ams_units"):
            return list(status_data.ams_units)
        if isinstance(status_data, dict):
            report = status_data.get("print", status_data) if isinstance(status_data.get("print"), dict) else status_data
            return parse_ams_units(report)
        return []

    @staticmethod
    def _format_ams_unit(unit: AmsUnit) -> str:
        parts = [f"📦 {unit.type or 'AMS'} {_unit_label(unit.id)}"]
        if unit.humidity_pct is not None:
            parts.append(f"вологість {unit.humidity_pct}%")
        if unit.temp is not None:
            parts.append(f"{unit.temp:.0f}°C")
        if unit.dry_status in ("drying", "checking"):
            left = f", лишилось {unit.dry_left_min // 60} год {unit.dry_left_min % 60} хв" if unit.dry_left_min else ""
            parts.append(f"💨 сушка{left}")
        elif unit.dry_status == "cooling":
            parts.append("💨 охолодження після сушки")
        elif unit.dry_status == "error":
            parts.append("⚠️ помилка сушки")
        return " · ".join(parts)

    @staticmethod
    def _dry_buttons(unit: AmsUnit, trays: list[Tray]) -> list[dict[str, str]]:
        if not unit.can_dry:
            return []
        if unit.dry_status in ("drying", "checking", "cooling"):
            return [{"text": f"⏹ Зупинити сушку {_unit_label(unit.id)}", "callback_data": f"ams:dry:{unit.id}:stop"}]
        # Mixed spools: the coolest preset is the one that softens none of them (Studio picks the min too)
        presets = [p for p in (drying_preset(t.material, unit.type) for t in trays) if p]
        if presets:
            presets = [min(presets, key=lambda p: p[1])]
        else:
            # After drying the AMS often reports no spools until RFID is re-read: let the user pick
            presets = [p for p in (drying_preset(m, unit.type) for m in ("PETG", "PLA")) if p]
        return [{"text": f"💨 Сушити {name} {temp}°C · {hours} год", "callback_data": f"ams:dry:{unit.id}:start:{name}"}
                for name, temp, hours, _ in presets]

    def _handle_dry(self, chat_id: int, unit_id: int, action: str, material: str = "") -> str:
        """Start/stop AMS drying; returns a user-facing result line."""
        if not commands_enabled():
            return "Керування принтером вимкнено (BAMBU_ALLOW_COMMANDS)."
        if not self.printer_settings:
            return "Немає налаштувань принтера."
        status_data = self._fetch_printer_status_data()
        unit = next((a for a in self._get_ams_units(status_data) if a.id == unit_id), None)
        if unit is None or not unit.can_dry:
            return "Цей AMS не підтримує сушку."
        if action == "stop":
            payload = build_ams_drying(unit_id)
        else:
            if getattr(status_data, "active", False):
                return "Під час друку сушку не запускаю."
            if unit.dry_blockers:
                return f"Принтер не дозволяє сушку зараз (коди {', '.join(map(str, unit.dry_blockers))})."
            preset = drying_preset(material, unit.type)
            if not preset:
                return "Невідомий матеріал для сушки. Оновіть картку AMS."
            name, temp, hours, cooling = preset
            payload = build_ams_drying(unit_id, name, temp, hours, cooling)
        try:
            result = send_command(self.printer_settings, payload, timeout=10.0)
        except Exception as exc:
            log.warning("AMS drying command failed: %s", sanitize_text(str(exc)))
            return "Не вдалося надіслати команду сушки."
        ack = result.get("ack") or {}
        if ack.get("result") not in (None, "success", "SUCCESS", 0, "0"):
            return f"Принтер відхилив команду сушки ({ack.get('result')}, {ack.get('err_code')})."
        self.journal.record_event("telegram_command", data={"command": f"ams_drying_{action}", "ams_id": unit_id,
                                                             "chat_id": chat_id, "source": "telegram"})
        if action == "stop":
            return "⏹ Сушку зупинено."
        return f"💨 Сушка {name}: {temp}°C, {hours} год. Котушки можна не виймати."

    def _show_ams(self, chat_id: int) -> None:
        text, markup = self._build_ams_card()
        self.send_message(chat_id, text, reply_markup=markup)

    def _handle_ams_callback(
        self, chat_id: int, msg_id: int | None, query_id: str, data: str
    ) -> None:
        """Route ams:* callbacks."""
        if data == "ams:close":
            self.answer_callback_query(query_id, "Закрито")
            if msg_id is not None:
                try:
                    self.delete_message(chat_id, msg_id)
                except Exception as exc:
                    log.warning("Failed to delete AMS message: %s", exc)
            return

        if data == "ams:refresh":
            self.answer_callback_query(query_id, "Оновлено")
            text, markup = self._build_ams_card()
            if msg_id is not None:
                try:
                    self.edit_message_text(chat_id, msg_id, text, reply_markup=markup)
                    return
                except Exception as exc:
                    log.warning("Failed to edit AMS message: %s", exc)
            self.send_message(chat_id, text, reply_markup=markup)
            return

        if data.startswith("ams:dry:"):
            parts = data.split(":")
            if len(parts) in (4, 5) and parts[2].isdigit() and parts[3] in ("start", "stop"):
                self.answer_callback_query(query_id, "Надсилаю команду…")
                material = parts[4] if len(parts) == 5 else ""
                self.send_message(chat_id, self._handle_dry(chat_id, int(parts[2]), parts[3], material))
                text, markup = self._build_ams_card()
                if msg_id is not None:
                    try:
                        self.edit_message_text(chat_id, msg_id, text, reply_markup=markup)
                    except Exception as exc:
                        log.warning("Failed to edit AMS message: %s", exc)
            return

        if data.startswith("ams:calib:"):
            parts = data.split(":")
            if len(parts) >= 4:
                u_str, s_str = parts[2], parts[3]
                u_val = None if u_str.lower() in ("ext", "none") else int(u_str)
                s_val = int(s_str)

                status_data = self._fetch_printer_status_data()
                trays = self._get_trays_from_status(status_data)
                target_tray = next((t for t in trays if t.unit == u_val and t.slot == s_val), None)
                if target_tray:
                    brand = target_tray.name.strip() if target_tray.name else ""
                    mat = target_tray.material.strip() if target_tray.material else ""
                    if brand and mat:
                        filament_name = brand if mat.upper() in brand.upper() else f"{brand} {mat}"
                    else:
                        filament_name = brand or mat or "PETG"
                else:
                    filament_name = f"Слот {format_slot_label(u_val, s_val)}"

                self.answer_callback_query(query_id, f"Калібрування для {filament_name}")
                if hasattr(self, "calibration_workflow") and self.calibration_workflow:
                    self.calibration_workflow.handle_command(
                        chat_id, material=filament_name, slot_info=(u_val, s_val)
                    )
                else:
                    self.send_message(chat_id, "Калібрування тимчасово недоступне.")
            return

    def _request_stop(self, chat_id: int, status: PrinterStatus | None = None) -> None:
        if not commands_enabled():
            self.send_message(chat_id, "Керування принтером вимкнено (BAMBU_ALLOW_COMMANDS).")
            return
        status = status or self._fresh_status()
        if not status or not status.file or status.state not in ("RUNNING", "PAUSE"):
            self.send_message(chat_id, "Немає свіжого стану активного друку. Оновіть /status.")
            return
        self._stop_confirmations = {k: v for k, v in self._stop_confirmations.items()
                                    if v["expires"] > time.time() and v["chat_id"] != chat_id}
        token = uuid.uuid4().hex[:16]
        self._stop_confirmations[token] = {"chat_id": chat_id, "job": self._control_job_key(status),
                                           "status": status, "expires": time.time() + 60}
        self.send_message(chat_id, f"Зупинити друк «{status.file}»? Підтвердження діє 60 с.", reply_markup={
            "inline_keyboard": [[{"text": "Так, зупинити", "callback_data": f"ctl:confirm:{token}"},
                                 {"text": "Скасувати", "callback_data": f"ctl:cancel:{token}"}]]})

    def _execute_runtime(self, chat_id: int, command: str, expected: PrinterStatus) -> None:
        if not commands_enabled():
            self.send_message(chat_id, "Керування принтером вимкнено (BAMBU_ALLOW_COMMANDS).")
            return
        current = self._fresh_status()
        level = command.removeprefix("speed_") if command.startswith("speed_") else ""
        allowed_states = {"pause": ("RUNNING",), "resume": ("PAUSE",)}.get(
            command, ("RUNNING",) if level else ("RUNNING", "PAUSE"))
        if (not current or not current.file or current.state not in allowed_states
                or self._control_job_key(current) != self._control_job_key(expected)
                or (current.layer is not None and expected.layer is not None and current.layer < expected.layer)):
            self.send_message(chat_id, "Команду відхилено: стан або завдання змінились. Оновіть /status.")
            return
        try:
            if self.runtime_command_fn:
                result = self.runtime_command_fn(command, expected)
            else:
                from .. import server

                def validate(report: dict[str, Any]) -> None:
                    check = {"pause": server.check_pause_preconditions,
                             "resume": server.check_resume_preconditions}.get(
                        command, server.check_speed_preconditions if level else server.check_stop_preconditions)
                    check(report)
                    fresh = parse_status(report)
                    if (fresh.file != expected.file or fresh.total_layers != expected.total_layers
                            or (fresh.layer is not None and expected.layer is not None and fresh.layer < expected.layer)):
                        raise ValueError("Завдання принтера змінилось")

                if level:
                    result = server._execute_command_tool("print_speed", server.build_print_speed, (level,), validate)
                else:
                    builder = {"pause": server.build_pause, "resume": server.build_resume}.get(command, server.build_stop)
                    result = server._execute_command_tool(command, builder, (), validate)
        except Exception:
            self.send_message(chat_id, "Не вдалося підтвердити виконання команди. Перевірте /status; автоматичного повтору немає.")
            return
        sent = bool(result.get("sent"))
        if sent:
            self.journal.record_event("telegram_command", data={"command": command, "chat_id": chat_id,
                                                                 "file": expected.file, "source": "telegram"})
        ack = result.get("ack")
        rejected = isinstance(ack, dict) and ack.get("result") not in (None, "success", "SUCCESS", 0, "0")
        if not sent:
            message = "Команду не надіслано. Перевірте стан і підключення принтера."
        elif rejected:
            message = "Принтер відхилив команду. Перевірте /status."
        else:
            message = {"pause": "Команду паузи надіслано.", "resume": "▶️ Друк продовжено."}.get(
                command, f"Швидкість: {SPEED_BUTTONS[level]}." if level else "Команду зупинки надіслано.")
        self.send_message(chat_id, message)

    def _handle_control_callback(self, chat_id: int, data: str, query_id: str) -> None:
        parts = data.split(":")
        action = parts[1] if len(parts) > 1 else ""
        if action == "photo":
            self.answer_callback_query(query_id, "📸 Отримую фото...")
            self._handle_authorized_command(chat_id, "/photo")
            return
        if action == "status":
            self.answer_callback_query(query_id, "📊 Оновлюю статус...")
            self._handle_authorized_command(chat_id, "/status")
            return
        if action == "clear_status":
            if self.clear_job_fn and callable(self.clear_job_fn):
                self.clear_job_fn()
            self.answer_callback_query(query_id, "Очищено")
            self.send_message(chat_id, "Статус друку очищено. Принтер готовий до роботи.")
            self._show_status(chat_id)
            return
        self.answer_callback_query(query_id, "Прийнято")
        token = parts[2] if len(parts) == 3 else ""
        entries = self._stop_confirmations if action in ("confirm", "cancel") else self._control_tokens
        entry = entries.get(token)
        if not entry or entry["chat_id"] != chat_id:
            self.send_message(chat_id, "Ця кнопка вже неактуальна. Оновіть /status.")
            return
        speed = action.startswith("speed_") and action.removeprefix("speed_") in SPEED_BUTTONS
        if action in ("confirm", "cancel", "pause", "resume") or speed:
            entries.pop(token, None)
        if action == "cancel":
            self.send_message(chat_id, "Зупинку скасовано.")
            return
        current = self._fresh_status()
        if (time.time() > entry["expires"] or not current
                or self._control_job_key(current) != entry["job"]):
            self.send_message(chat_id, "Підтвердження застаріло або друк змінився. Оновіть /status.")
            return
        if action == "stop":
            self._request_stop(chat_id, current)
        elif action in ("pause", "resume", "confirm") or speed:
            self._execute_runtime(chat_id, "stop" if action == "confirm" else action, entry["status"])

    def process_update(self, update: dict[str, Any]) -> None:
        """Process one incoming Telegram update."""
        # 1. Callback query (inline buttons)
        if "callback_query" in update:
            self._handle_callback_query(update["callback_query"])
            return

        # 2. Plain message
        msg = update.get("message")
        if not isinstance(msg, dict):
            return

        chat = msg.get("chat", {})
        chat_id = chat.get("id")
        if chat_id is None:
            return

        chat_type = str(chat.get("type", ""))
        text = str(msg.get("text", "")).strip()

        # Check allowlist empty -> FIRST private chat sending /start becomes owner
        if self.journal.is_allowlist_empty():
            if text.startswith("/start") and chat_type == "private":
                self.journal.bind_first_owner(chat_id)
                self.journal.record_event(
                    kind="owner_bound",
                    severity="info",
                    message=f"Chat {chat_id} became supervisor owner",
                    data={"chat_id": chat_id},
                )
                self.send_message(
                    chat_id,
                    "Ви зареєстровані як власник сповіщень Bambu AI.\n"
                    "Команди: /status, /photo, /pause, /stop, /prepare, /cancel, /allow <chat_id>, /revoke <chat_id>",
                    reply_markup=MAIN_MENU_KEYBOARD,
                )
                self._menu_sent_chats.add(chat_id)
                return
            else:
                # Allowlist is empty and message is not /start from private chat
                self.journal.record_event(
                    kind="unauthorized_message",
                    severity="warn",
                    message=f"Message from unknown chat {chat_id} while allowlist empty",
                    data={"chat_id": chat_id, "text": text},
                )
                return

        # Allowlist is not empty -> verify authorization
        if not self.journal.is_chat_allowed(chat_id):
            # Unknown chat: silently ignore, record in journal, NO reply
            self.journal.record_event(
                kind="unauthorized_message",
                severity="warn",
                message=f"Ignored message from unauthorized chat {chat_id}",
                data={"chat_id": chat_id, "text": text},
            )
            return

        document = msg.get("document")
        photos = msg.get("photo")
        image_document = isinstance(document, dict) and document.get("mime_type") in ("image/jpeg", "image/png")
        if photos or image_document:
            if chat_type != "private" or msg.get("from", {}).get("id") != chat_id:
                self.send_message(chat_id, "Фото результату приймаються лише в особистому чаті.")
            elif hasattr(self, "calibration_workflow") and self.calibration_workflow and self.calibration_workflow.is_calibration_photo(chat_id, str(msg.get("caption", ""))):
                photo = photos[-1] if isinstance(photos, list) and photos else document
                if isinstance(photo, dict):
                    media_group_id = msg.get("media_group_id")
                    if hasattr(self.calibration_workflow, "handle_photo"):
                        self.calibration_workflow.handle_photo(
                            chat_id, photo, str(msg.get("caption", "")), media_group_id=media_group_id
                        )
                    else:
                        self.calibration_workflow.receive_photo(chat_id, photo, str(msg.get("caption", "")))
            elif self.print_workflow:
                photo = photos[-1] if isinstance(photos, list) and photos else document
                if isinstance(photo, dict):
                    self.print_workflow.receive_photo(chat_id, photo, str(msg.get("caption", "")))
            else:
                self.send_message(chat_id, "Аналіз фото не підключено. Перезапустіть оновлений демон.")
            return

        if isinstance(document, dict):
            if chat_type != "private" or msg.get("from", {}).get("id") != chat_id:
                self.send_message(chat_id, "Моделі приймаються лише в особистому чаті.")
            elif self.print_workflow:
                self.print_workflow.receive_document(chat_id, msg["document"], private=True)
            else:
                self.send_message(chat_id, "Підготовку моделей не підключено. Перезапустіть оновлений демон.")
            return

        # Quick menu buttons
        clean_text = text.strip()
        clean_lower = clean_text.lower()
        if clean_text in ("📊 Статус", "Статус") or clean_lower in ("📊 статус", "статус"):
            self._show_status(chat_id)
            return
        if clean_text in ("📸 Камера", "Камера") or clean_lower in ("📸 камера", "камера", "фото", "📸 фото"):
            self._send_camera_photo(chat_id)
            return
        if clean_text in ("🧵 AMS", "AMS") or clean_lower in ("🧵 ams", "ams"):
            self._show_ams(chat_id)
            return
        if clean_text in ("🔍 Пошук", "Пошук") or clean_lower in ("🔍 пошук", "пошук"):
            if hasattr(self, "search_workflow") and self.search_workflow:
                self.search_workflow.handle_command(chat_id, "")
            else:
                self.send_message(chat_id, "Пошук моделей тимчасово недоступний.")
            return
        if clean_text in ("🎯 Калібрування", "Калібрування", "🎯 Калібрувати", "Калібрувати") or clean_lower in (
            "🎯 калібрування", "калібрування", "🎯 калібрувати", "калібрувати"
        ):
            if hasattr(self, "calibration_workflow") and self.calibration_workflow:
                self.calibration_workflow.handle_command(chat_id)
            else:
                self.send_message(chat_id, "Калібрування тимчасово недоступне.")
            return
        if clean_text in ("🛑 Зупинка", "Зупинка") or clean_lower in ("🛑 зупинка", "зупинка"):
            if chat_type != "private":
                self.send_message(chat_id, "Керування друком доступне лише в особистому чаті.")
            else:
                self._request_stop(chat_id)
            return

        # Direct model URL detection
        from .search_workflow import extract_model_link
        link_info = extract_model_link(clean_text)
        if link_info:
            if hasattr(self, "search_workflow") and self.search_workflow:
                site, model_id = link_info
                self.search_workflow.handle_link(chat_id, site, model_id)
            else:
                self.send_message(chat_id, "Пошук моделей тимчасово недоступний.")
            return

        # Authorized chat commands
        if text.split(" ", 1)[0].lower() in ("/pause", "/stop") and chat_type != "private":
            self.send_message(chat_id, "Керування друком доступне лише в особистому чаті.")
            return
        if text and not text.startswith("/"):
            pending = self._pending_notes.pop(chat_id, None)
            if pending and time.time() <= pending[0]:
                self.journal.record_event("print_feedback", data={**pending[1], "note": text})
                self.send_message(chat_id, "Дякую, записано.")
                return

        first_msg = chat_type == "private" and chat_id not in self._menu_sent_chats
        if first_msg:
            self._menu_sent_chats.add(chat_id)

        self._handle_authorized_command(chat_id, text, chat_type=chat_type, first_msg=first_msg)

    def _send_camera_photo(self, chat_id: int) -> None:
        """Capture and send camera frame to chat."""
        photo_bytes = self._capture_photo()
        if photo_bytes:
            self.send_photo(chat_id, photo_bytes, caption="Поточний кадр камери")
        else:
            self.send_message(chat_id, "Не вдалося отримати кадр камери (камера недоступна).")

    def _handle_authorized_command(
        self, chat_id: int, text: str, chat_type: str = "private", first_msg: bool = False
    ) -> None:
        """Handle command from authorized chat."""
        parts = text.split()
        cmd = parts[0].lower() if parts else ""
        args = parts[1:]
        owner_id = self.journal.get_owner()

        if cmd in ("/start", "/help"):
            self.send_message(
                chat_id,
                "Бот спостереження Bambu AI активний.\n"
                "Команди: /search <запит>, /calibrate, /status, /ams, /photo, /pause, /stop, /prepare, /cancel, /allow <chat_id>, /revoke <chat_id>",
                reply_markup=MAIN_MENU_KEYBOARD if chat_type == "private" else None,
            )
        elif cmd in ("/search", "/find"):
            if hasattr(self, "search_workflow") and self.search_workflow:
                self.search_workflow.handle_command(chat_id, " ".join(args))
            else:
                self.send_message(chat_id, "Пошук моделей тимчасово недоступний.")
        elif cmd == "/calibrate":
            if hasattr(self, "calibration_workflow") and self.calibration_workflow:
                self.calibration_workflow.handle_command(chat_id)
            else:
                self.send_message(chat_id, "Калібрування тимчасово недоступне.")
        elif cmd == "/ams":
            self._show_ams(chat_id)
        elif cmd == "/prepare":
            self.send_message(chat_id, "Надішліть STL-файли або однопластинний кольоровий 3MF до 20 МБ в особистий чат. "
                              "STL додаються до однієї пластини; оберіть «Частини однієї деталі» для збірки зі спільними координатами. "
                              "3MF відкривається окремим проєктом зі збереженням розфарбовування та призначенням AMS кожному кольору. "
                              "Оберіть модель, її AMS, копії й орієнтацію; якість спільна. До 8 моделей і 16 екземплярів. "
                              "Різні кольори мають бути одного типу пластику. /cancel починає нову пластину/проєкт. "
                              "Бот покаже стіл до та після нарізки; друк почнеться лише після окремого підтвердження.")
        elif cmd == "/cancel":
            result = self.print_workflow.cancel(chat_id) if self.print_workflow else "Немає активної підготовки."
            self.send_message(chat_id, result)
        elif cmd == "/status":
            self._show_status(chat_id)
        elif cmd == "/pause":
            status = self._fresh_status()
            if status:
                self._execute_runtime(chat_id, "pause", status)
            else:
                self.send_message(chat_id, "Немає свіжого стану принтера. Оновіть /status.")
        elif cmd == "/stop":
            self._request_stop(chat_id)
        elif cmd == "/photo":
            self._send_camera_photo(chat_id)
        elif cmd == "/allow":
            if chat_id != owner_id:
                self.send_message(chat_id, "Лише власник може додавати дозволені чати.")
                return
            if not args or not args[0].lstrip("-").isdigit():
                self.send_message(chat_id, "Використання: /allow <chat_id>")
                return
            target_id = int(args[0])
            self.journal.allow_chat(target_id)
            self.journal.record_event(
                kind="chat_allowed",
                severity="info",
                message=f"Chat {target_id} allowed by owner {chat_id}",
                data={"chat_id": target_id, "by": chat_id},
            )
            self.send_message(chat_id, f"Чат {target_id} додано до списку дозволених.")
        elif cmd == "/revoke":
            if chat_id != owner_id:
                self.send_message(chat_id, "Лише власник може видаляти дозволені чати.")
                return
            if not args or not args[0].lstrip("-").isdigit():
                self.send_message(chat_id, "Використання: /revoke <chat_id>")
                return
            target_id = int(args[0])
            self.journal.revoke_chat(target_id)
            self.journal.record_event(
                kind="chat_revoked",
                severity="info",
                message=f"Chat {target_id} revoked by owner {chat_id}",
                data={"chat_id": target_id, "by": chat_id},
            )
            self.send_message(chat_id, f"Чат {target_id} видалено зі списку дозволених.")
        else:
            self.send_message(
                chat_id,
                f"Невідома команда {cmd}. Доступні: /search, /calibrate, /status, /photo, /pause, /stop, /prepare, /cancel, /allow, /revoke",
                reply_markup=MAIN_MENU_KEYBOARD if (chat_type == "private" and first_msg) else None,
            )

    def _handle_callback_query(self, query: dict[str, Any]) -> None:
        """Route authorized controls, preparation, vision approvals and feedback."""
        query_id = query.get("id", "")
        from_user = query.get("from", {})
        user_id = from_user.get("id")
        msg = query.get("message", {})
        chat = msg.get("chat", {}) if isinstance(msg, dict) else {}
        chat_id = chat.get("id") or user_id
        msg_id = msg.get("message_id") if isinstance(msg, dict) else None
        data = str(query.get("data", ""))

        # Check authorization
        if not chat_id or not self.journal.is_chat_allowed(chat_id):
            if query_id:
                self.answer_callback_query(query_id, text="Доступ заборонено")
            return

        if data.startswith("search:"):
            if chat.get("type") != "private" or user_id != chat_id:
                self.answer_callback_query(query_id, "Пошук доступний лише в особистому чаті")
                return
            if hasattr(self, "search_workflow") and self.search_workflow:
                self.search_workflow.handle_callback(chat_id, msg_id, query_id, data)
            return

        if data.startswith("calib:"):
            if chat.get("type") != "private" or user_id != chat_id:
                self.answer_callback_query(query_id, "Калібрування доступне лише в особистому чаті")
                return
            if hasattr(self, "calibration_workflow") and self.calibration_workflow:
                self.calibration_workflow.handle_callback(chat_id, msg_id, query_id, data)
            return

        if data.startswith("ams:"):
            if chat.get("type") != "private" or user_id != chat_id:
                self.answer_callback_query(query_id, "Керування AMS доступне лише в особистому чаті")
                return
            self._handle_ams_callback(chat_id, msg_id, query_id, data)
            return

        if data.startswith("prep:"):
            if chat.get("type") != "private" or user_id != chat_id:
                self.answer_callback_query(query_id, "Підготовка доступна лише в особистому чаті")
                return
            self.answer_callback_query(query_id, "Прийнято")
            result = self.print_workflow.handle_callback(chat_id, data) if self.print_workflow else "Підготовка недоступна після перезапуску. Надішліть STL повторно."
            self.send_message(chat_id, result)
            return

        if data.startswith("ctl:"):
            parts = data.split(":")
            action = parts[1] if len(parts) > 1 else ""
            if action in ("status", "photo", "clear_status"):
                target_chat = user_id or chat_id
                if not target_chat or not self.journal.is_chat_allowed(target_chat):
                    if query_id:
                        self.answer_callback_query(query_id, "Доступ заборонено")
                    return
                self._handle_control_callback(target_chat, data, query_id)
                return
            if chat.get("type") != "private" or user_id != chat_id:
                self.answer_callback_query(query_id, "Керування доступне лише в особистому чаті")
                return
            self._handle_control_callback(chat_id, data, query_id)
            return

        if data.startswith("vision:"):
            if chat.get("type") in ("group", "supergroup", "channel") or (user_id and chat_id and user_id != chat_id):
                if query_id:
                    self.answer_callback_query(query_id, "Керування доступне лише в особистому чаті")
                return
            parts = data.split(":", 2)
            if len(parts) != 3 or parts[2] not in ("Так", "Ні", "Стоп"):
                return
            result = self.approval_fn(parts[1], parts[2]) if self.approval_fn else "Рекомендація недоступна"
            self.journal.record_event("human_reply", data={"chat_id": chat_id, "message_id": msg_id,
                                      "choice": parts[2], "recommendation_id": parts[1]})
            self._mark_answered(chat_id, msg, parts[2])
            self.answer_callback_query(query_id, result)
            self.send_message(chat_id, result)
            return

        # Extract button choice
        entries = self.journal.read_events(limit=0)
        if msg_id is not None and any(
                e.get("kind") in ("print_feedback", "human_reply")
                and e.get("data", {}).get("chat_id") == chat_id
                and e.get("data", {}).get("message_id") == msg_id for e in entries):
            if query_id:
                self.answer_callback_query(query_id, "Вже записано")
            return
        if data.startswith("feedback:"):
            parts = data.split(":", 2)
            prompt = next((e for e in reversed(self.journal.read_events(limit=0))
                           if e.get("kind") == "feedback_prompt"
                           and e.get("data", {}).get("feedback_id") == parts[1]), None)
            answer = parts[2] if len(parts) == 3 else ""
            if (not prompt or answer not in FEEDBACK_ANSWERS
                    or chat_id not in prompt["data"].get("chats", [])):
                self.answer_callback_query(query_id, "Відгук недоступний")
                self.send_message(chat_id, "Відгук недоступний.")
                return
            metadata = {k: v for k, v in prompt["data"].items() if k != "chats"}
            metadata.update(answer=answer, chat_id=chat_id, message_id=msg_id)
            self.journal.record_event("print_feedback", data=metadata)
            self._mark_answered(chat_id, msg, answer)
            self._pending_notes.pop(chat_id, None)
            if self.clear_job_fn and callable(self.clear_job_fn):
                self.clear_job_fn()
            if answer == "інше":
                self._pending_notes[chat_id] = (time.time() + 1800, metadata)
            self.answer_callback_query(query_id, "Дякую, записано")
            self.send_message(
                chat_id,
                "Опишіть результат текстом протягом 30 хв."
                if answer == "інше"
                else "Дякую за відгук! Статус друку скинуто, принтер готовий до роботи.",
            )
            return
        choice = data.removeprefix("reply:")
        if not data.startswith("reply:") or choice not in ("Так", "Ні", "Стоп"):
            return
        # Record human_reply in journal (per D10: ONLY records approval flag, NO printer commands in 4a)
        self.journal.record_event(
            kind="human_reply",
            severity="info",
            message=f"Human reply: {choice}",
            data={
                "chat_id": chat_id,
                "user_id": user_id,
                "message_id": msg_id,
                "choice": choice,
                "raw_data": data,
            },
        )
        self._mark_answered(chat_id, msg, choice)
        if query_id:
            self.answer_callback_query(query_id, text=f"Зафіксовано: {choice}")
        self.send_message(chat_id, f"Зафіксовано: {choice}")

    def _mark_answered(self, chat_id: int, message: dict[str, Any], answer: str) -> None:
        """Remove the original keyboard and leave the recorded choice visible."""
        message_id = message.get("message_id")
        if message_id is None:
            return
        params = {"chat_id": chat_id, "message_id": message_id}
        self.api_call("editMessageReplyMarkup", params={**params, "reply_markup": {"inline_keyboard": []}})
        field = "caption" if "caption" in message or "photo" in message else "text"
        self.api_call("editMessageCaption" if field == "caption" else "editMessageText", params={
            **params, field: sanitize_text(str(message.get(field, "")) + f"\n✓ {answer}"),
        })

    def notify_event(self, event: dict[str, Any]) -> None:
        """Send warn or alarm events to all allowed chats with camera frame attached when available."""
        severity = event.get("severity", "info").lower()
        finished = (event.get("kind") == "state_transition"
                    and event.get("data", {}).get("from") == "RUNNING"
                    and event.get("data", {}).get("to") == "FINISH")
        if severity not in ("warn", "alarm") and not finished:
            return

        allowed_chats = self.journal.get_all_allowed()
        if not allowed_chats:
            return

        text = event_text(event)
        is_failed = (
            event.get("kind") == "state_transition"
            and event.get("data", {}).get("to") == "FAILED"
        ) or "transitioned to FAILED" in event.get("message", "")
        if is_failed:
            markup = {"inline_keyboard": [[{"text": "🧹 Очистити статус", "callback_data": "ctl:clear_status"}]]}
        else:
            markup = None  # per chat below: status_keyboard gives real actions (resume/pause/stop)
        if finished:
            file = event["data"].get("file")
            feedback_id = uuid.uuid4().hex[:16]
            metadata = self.journal.latest_start(file)
            self.journal.record_event("feedback_prompt", data={
                **metadata, "feedback_id": feedback_id, "chats": allowed_chats,
            })
            text = f"Друк {file or 'job'} завершено. Як результат?"
            markup = {"inline_keyboard": [[
                {"text": answer, "callback_data": f"feedback:{feedback_id}:{answer}"}
                for answer in row
            ] for row in (("ok", "інше"), ("підтримки", "спагеті"), ("відклеїлось",))]}

        photo_bytes = self._capture_photo()

        for chat_id in allowed_chats:
            chat_markup = markup or self.status_keyboard(chat_id)
            sent_photo = False
            if photo_bytes:
                res = self.send_photo(chat_id, photo_bytes, caption=text[:1024], reply_markup=chat_markup)
                if isinstance(res, dict) and res.get("ok"):
                    sent_photo = True

            if not sent_photo:
                self.send_message(chat_id, text, reply_markup=chat_markup)

    def _capture_photo(self) -> bytes | None:
        """Capture camera frame bytes via injected grab_frame_fn or printer settings."""
        status = self.get_status_fn() if self.get_status_fn else None
        if (status and status.light == "off" and self.printer_settings
                and commands_enabled()):
            try:
                send_command(self.printer_settings, build_chamber_light(True), timeout=10.0)
                self.journal.record_event("own_command", data={
                    "command": "chamber_light", "source": "supervisor", "on": True,
                })
                time.sleep(2)
            except Exception as exc:
                log.warning("Photo light failed: %s", sanitize_text(str(exc)))
        if self.grab_frame_fn:
            try:
                return self.grab_frame_fn()
            except Exception as exc:
                log.warning("grab_frame_fn failed: %s", sanitize_text(str(exc)))
                return None

        if self.printer_settings:
            from ..printer.camera import grab_frame  # noqa: PLC0415
            import tempfile  # noqa: PLC0415

            for attempt in range(2):
                try:
                    with tempfile.NamedTemporaryFile(suffix=".jpg") as tmp:
                        tmp_path = Path(tmp.name)
                        grab_frame(self.printer_settings, tmp_path, timeout=10)
                        if tmp_path.is_file() and tmp_path.stat().st_size > 0:
                            return tmp_path.read_bytes()
                except Exception as exc:
                    log.warning("grab_frame failed (attempt %d/2): %s", attempt + 1, sanitize_text(str(exc)))
                    if attempt == 0:
                        time.sleep(1.0)
            return None

        return None

    def notify_vision(self, photo: bytes, reason: str, recommendation: dict[str, Any], recommendation_id: str) -> None:
        """Send a recommendation-bound approval keyboard to authorized chats."""
        action = recommendation["action"]
        # One button per row: three in a row get truncated by Telegram.
        markup = {"inline_keyboard": [
            [{"text": label, "callback_data": f"vision:{recommendation_id}:{choice}"}]
            for label, choice in ((f"✅ Так: {VISION_ACTIONS.get(action, action)}", "Так"),
                                  ("⏸ Ні, лишити на паузі", "Ні"), ("🛑 Зупинити друк", "Стоп"))
        ]}
        objects = f" (деталі {recommendation['object_ids']})" if recommendation.get("object_ids") else ""
        text = (f"🚨 Камера бачить проблему, друк на паузі.\n{reason}\n\n"
                f"Порада: {VISION_ACTIONS.get(action, action)}{objects}.\n{recommendation['reason']}")
        for chat_id in self.journal.get_all_allowed():
            result = self.send_photo(chat_id, photo, caption=text[:1024], reply_markup=markup)
            if not result.get("ok"):
                self.send_message(chat_id, text, reply_markup=markup)
