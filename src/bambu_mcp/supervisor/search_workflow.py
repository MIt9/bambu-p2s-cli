"""Search workflow for Telegram bot: search models on MakerWorld & Printables,

display rich photo cards with stats, and provide one-click download for Printables STLs
directly into the /prepare print workflow.
"""

from __future__ import annotations

import json
import logging
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ..search import ModelResult, search
from .journal import sanitize_text

log = logging.getLogger("bambu_mcp.supervisor.search_workflow")

MAX_SESSIONS = 16
SESSION_TTL = 1800.0  # 30 minutes
MAX_STL_DOWNLOAD_BYTES = 20 * 1024 * 1024  # 20 MB limit (matches Telegram doc limit)
PRINTABLES_GRAPHQL = "https://api.printables.com/graphql/"
PRINTABLES_USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
)
MAKERWORLD_DESIGN_API = "https://api.bambulab.com/v1/design-service/design/"

PRINTABLES_URL_RE = re.compile(r"https?://(?:www\.)?printables\.com/(?:[a-zA-Z-]+/)?models?/(\d+)")
MAKERWORLD_URL_RE = re.compile(r"https?://(?:www\.)?makerworld\.com/(?:[a-zA-Z-]+/)?models?/(\d+)")


def extract_model_link(text: str) -> tuple[str, str] | None:
    """Extract (site, model_id) if text contains Printables or MakerWorld model URL."""
    p_match = PRINTABLES_URL_RE.search(text)
    if p_match:
        return ("printables", p_match.group(1))
    m_match = MAKERWORLD_URL_RE.search(text)
    if m_match:
        return ("makerworld", m_match.group(1))
    return None


def fetch_printables_model(model_id: str, timeout: float = 10.0) -> ModelResult | None:
    """Fetch model metadata from Printables GraphQL by model ID."""
    query = (
        "query PrintDetail($id: ID!) { "
        "print(id: $id) { "
        "id name slug likesCount downloadCount makesCount datePublished "
        "license { name abbreviation } "
        "user { publicUsername handle } "
        "image { filePath } "
        "} }"
    )
    payload = {
        "operationName": "PrintDetail",
        "query": query,
        "variables": {"id": model_id},
    }
    req = urllib.request.Request(
        PRINTABLES_GRAPHQL,
        data=json.dumps(payload).encode(),
        headers={
            "Content-Type": "application/json",
            "Origin": "https://www.printables.com",
            "User-Agent": PRINTABLES_USER_AGENT,
        },
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        body = json.loads(resp.read().decode())
    p = body.get("data", {}).get("print")
    if not p or not isinstance(p, dict):
        return None
    slug = p.get("slug")
    url = f"https://www.printables.com/model/{model_id}-{slug}" if slug else f"https://www.printables.com/model/{model_id}"
    image_obj = p.get("image")
    image_path = image_obj.get("filePath") if isinstance(image_obj, dict) else None
    thumbnail = f"https://media.printables.com/{image_path}" if image_path else ""
    user = p.get("user") if isinstance(p.get("user"), dict) else {}
    license_info = p.get("license") if isinstance(p.get("license"), dict) else {}
    return ModelResult(
        site="printables",
        id=str(p.get("id") or model_id),
        title=str(p.get("name") or f"Model {model_id}"),
        url=url,
        author=str(user.get("publicUsername") or user.get("handle") or ""),
        license=str(license_info.get("abbreviation") or license_info.get("name") or ""),
        likes=p.get("likesCount"),
        downloads=p.get("downloadCount"),
        prints=p.get("makesCount"),
        published=str(p.get("datePublished") or ""),
        thumbnail=thumbnail,
    )


def fetch_makerworld_model(model_id: str, timeout: float = 10.0) -> ModelResult | None:
    """Fetch model metadata from MakerWorld API by model ID."""
    url = f"{MAKERWORLD_DESIGN_API}{model_id}"
    req = urllib.request.Request(
        url,
        headers={"User-Agent": PRINTABLES_USER_AGENT},
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        data = json.loads(resp.read().decode())
    if not isinstance(data, dict) or not data.get("title"):
        return None
    page_url = f"https://makerworld.com/en/models/{model_id}"
    creator = data.get("designCreator") if isinstance(data.get("designCreator"), dict) else {}
    cover = data.get("coverUrl") or ""
    return ModelResult(
        site="makerworld",
        id=str(data.get("id") or model_id),
        title=str(data.get("title")),
        url=page_url,
        author=str(creator.get("name") or creator.get("handle") or ""),
        license=str(data.get("license") or ""),
        likes=data.get("likeCount"),
        downloads=data.get("downloadCount"),
        prints=data.get("printCount"),
        published=str(data.get("createTime") or ""),
        thumbnail=cover if isinstance(cover, str) and cover.startswith("https://") else "",
    )


@dataclass
class SearchSession:
    chat_id: int
    query: str
    results: list[ModelResult]
    index: int = 0
    message_id: int | None = None
    created_at: float = field(default_factory=time.time)
    stls_cache: dict[str, list[dict[str, Any]]] = field(default_factory=dict)


def _safe_filename(name: str) -> str:
    """Sanitize filename to avoid path traversal and illegal characters."""
    clean = re.sub(r'[/\\:*?"<>|]', "_", name).strip()
    return clean if clean else "model.stl"


def fetch_image_bytes(url: str, timeout: float = 8.0, max_bytes: int = 10 * 1024 * 1024) -> bytes | None:
    """Fetch image bytes from URL with browser User-Agent."""
    if not url or not url.startswith(("http://", "https://")):
        return None
    try:
        req = urllib.request.Request(url, headers={"User-Agent": PRINTABLES_USER_AGENT})
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = resp.read(max_bytes + 1)
            if len(data) <= max_bytes:
                return data
    except Exception as exc:
        log.warning("Failed to fetch image %s: %s", url, exc)
    return None


def get_printables_model_stls(model_id: str, timeout: float = 10.0) -> list[dict[str, Any]]:
    """Retrieve list of STL files for a Printables model via public GraphQL."""
    query = "query PrintDetail($id: ID!) { print(id: $id) { name stls { id name fileSize } } }"
    payload = {
        "operationName": "PrintDetail",
        "query": query,
        "variables": {"id": model_id},
    }
    req = urllib.request.Request(
        PRINTABLES_GRAPHQL,
        data=json.dumps(payload).encode(),
        headers={
            "Content-Type": "application/json",
            "Origin": "https://www.printables.com",
            "User-Agent": PRINTABLES_USER_AGENT,
        },
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        body = json.loads(resp.read().decode())
    stls = body.get("data", {}).get("print", {}).get("stls", [])
    return stls if isinstance(stls, list) else []


def get_printables_download_url(model_id: str, stl_id: str, timeout: float = 10.0) -> str:
    """Request signed download link for an STL on Printables."""
    mutation = (
        "mutation GetDownloadLink($id: ID!, $printId: ID!) { "
        "getDownloadLink(id: $id, printId: $printId, fileType: stl, source: model_detail) { "
        "ok output { link } errors { code } } }"
    )
    payload = {
        "operationName": "GetDownloadLink",
        "query": mutation,
        "variables": {"id": stl_id, "printId": model_id},
    }
    req = urllib.request.Request(
        PRINTABLES_GRAPHQL,
        data=json.dumps(payload).encode(),
        headers={
            "Content-Type": "application/json",
            "Origin": "https://www.printables.com",
            "User-Agent": PRINTABLES_USER_AGENT,
        },
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        body = json.loads(resp.read().decode())
    out = body.get("data", {}).get("getDownloadLink", {})
    if not out.get("ok"):
        errors = out.get("errors") or []
        code = errors[0].get("code") if errors and isinstance(errors, list) else "unknown"
        raise RuntimeError(f"Printables download rejected (code: {code})")
    link = out.get("output", {}).get("link")
    if not link or not isinstance(link, str):
        raise RuntimeError("No download link returned by Printables")
    return link


def download_stl_bytes(url: str, max_bytes: int = MAX_STL_DOWNLOAD_BYTES, timeout: float = 30.0) -> bytes:
    """Download STL payload bounded by max_bytes."""
    req = urllib.request.Request(url, headers={"User-Agent": PRINTABLES_USER_AGENT})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        data = resp.read(max_bytes + 1)
        if len(data) > max_bytes:
            raise ValueError(f"STL перевищує дозволений ліміт {max_bytes // (1024 * 1024)} МБ")
        return data


class SearchWorkflow:
    """Handles /search commands, result pagination with photos, and model downloads."""

    def __init__(self, bot: Any, print_workflow: Any = None) -> None:
        self.bot = bot
        self.print_workflow = print_workflow
        self._sessions: dict[int, SearchSession] = {}
        self._lock = threading.Lock()
        self._executor = ThreadPoolExecutor(max_workers=3, thread_name_prefix="bambu-search")

    def handle_command(self, chat_id: int, query: str) -> None:
        """Handle /search or /find command from user."""
        clean_query = query.strip()
        link_match = extract_model_link(clean_query)
        if link_match:
            site, model_id = link_match
            self.handle_link(chat_id, site, model_id)
            return

        if not clean_query:
            self.bot.send_message(
                chat_id,
                "🔍 Пошук 3D-моделей на MakerWorld та Printables.\n\n"
                "Використання: `/search <назва або опис>`\n"
                "Приклади:\n"
                "• `/search benchy`\n"
                "• `/search articulated dragon`\n"
                "• `/search tool holder`",
            )
            return

        self.bot.send_message(chat_id, f"🔍 Шукаю «{clean_query}» на MakerWorld та Printables...")
        self._executor.submit(self._run_search, chat_id, clean_query)

    def handle_link(self, chat_id: int, site: str, model_id: str) -> None:
        """Fetch model by ID directly from Printables or MakerWorld and display its card."""
        site_name = "MakerWorld" if site == "makerworld" else "Printables"
        self.bot.send_message(chat_id, f"🔍 Отримую дані моделі #{model_id} з {site_name}...")
        self._executor.submit(self._run_fetch_link, chat_id, site, model_id)

    def _run_fetch_link(self, chat_id: int, site: str, model_id: str) -> None:
        try:
            if site == "printables":
                result = fetch_printables_model(model_id)
            elif site == "makerworld":
                result = fetch_makerworld_model(model_id)
            else:
                result = None

            if not result:
                site_name = "MakerWorld" if site == "makerworld" else "Printables"
                self.bot.send_message(chat_id, f"❌ Не вдалося знайти модель #{model_id} на {site_name}.")
                return

            with self._lock:
                self._expire_stale_sessions()
                session = SearchSession(chat_id=chat_id, query=f"link:{site}:{model_id}", results=[result], index=0)
                self._sessions[chat_id] = session

            self._send_card(session)
        except Exception as exc:
            log.exception("Error fetching model for %s #%s: %s", site, model_id, exc)
            self.bot.send_message(chat_id, f"❌ Помилка завантаження моделі: {exc}")

    def _run_search(self, chat_id: int, query: str) -> None:
        try:
            report = search(query, limit=8, sort="downloads", timeout=12.0)
            raw_results = list(report.results)
            if not raw_results:
                self.bot.send_message(
                    chat_id,
                    f"За запитом «{query}» моделей не знайдено.\nСпробуйте інший запит або синоніми.",
                )
                return

            # Prioritize Printables (which supports direct 1-click download to printer)
            results = sorted(raw_results, key=lambda r: (0 if r.site == "printables" else 1, -(r.downloads or 0)))

            with self._lock:
                self._expire_stale_sessions()
                session = SearchSession(chat_id=chat_id, query=query, results=results, index=0)
                self._sessions[chat_id] = session

            self._send_card(session)
        except Exception as exc:
            log.exception("Error executing search for '%s': %s", query, exc)
            self.bot.send_message(chat_id, f"Помилка пошуку моделей: {exc}")

    def _expire_stale_sessions(self) -> None:
        now = time.time()
        expired = [cid for cid, s in self._sessions.items() if now - s.created_at > SESSION_TTL]
        for cid in expired:
            self._sessions.pop(cid, None)

    def _build_card(self, session: SearchSession) -> tuple[str, dict[str, Any], str]:
        """Return (caption, inline_keyboard, thumbnail_url)."""
        idx = session.index
        total = len(session.results)
        result = session.results[idx]

        site_name = "MakerWorld" if result.site == "makerworld" else "Printables"
        badge = "🟢 MakerWorld" if result.site == "makerworld" else "🟠 Printables"

        likes = f"{result.likes:,}" if result.likes is not None else "0"
        downloads = f"{result.downloads:,}" if result.downloads is not None else "0"
        license_str = result.license or "Не вказана"
        author = result.author or "Невідомий"

        caption_lines = [
            f"🔍 Результат {idx + 1} з {total}",
            f"📌 {result.title}",
            f"🌐 {badge}",
            f"👤 Автор: {author}",
            f"⭐ Лайки: {likes} | 📥 Завантаження: {downloads}",
            f"📜 Ліцензія: {license_str}",
            f"🔗 {result.url}",
        ]
        if result.site == "makerworld":
            caption_lines.append("\nℹ️ Для друку з MakerWorld: завантажте 3MF/STL через сайт та надішліть боту в чат.")

        caption = "\n".join(caption_lines)

        nav_row: list[dict[str, str]] = []
        if total > 1:
            nav_row.append({"text": "◀️ Попередня", "callback_data": "search:prev"})
            nav_row.append({"text": f"{idx + 1} / {total}", "callback_data": "search:noop"})
            nav_row.append({"text": "Наступна ▶️", "callback_data": "search:next"})

        action_row: list[dict[str, str]] = []
        if result.site == "printables":
            action_row.append({
                "text": "🖨 Надрукувати цю модель",
                "callback_data": f"search:dl:printables:{result.id}",
            })
        else:
            action_row.append({
                "text": "🌐 Завантажити на MakerWorld",
                "url": result.url,
            })

        close_row = [{"text": "❌ Закрити пошук", "callback_data": "search:close"}]

        keyboard_rows = []
        if nav_row:
            keyboard_rows.append(nav_row)
        if action_row:
            keyboard_rows.append(action_row)
        keyboard_rows.append(close_row)

        reply_markup = {"inline_keyboard": keyboard_rows}
        return caption, reply_markup, result.thumbnail

    def _send_card(self, session: SearchSession) -> None:
        caption, reply_markup, thumbnail = self._build_card(session)
        chat_id = session.chat_id

        # Try sending photo with thumbnail URL or downloaded bytes
        photo_sent = False
        if thumbnail:
            try:
                # First attempt: directly pass URL to Telegram send_photo
                res = self.bot.send_photo(chat_id, thumbnail, caption=caption, reply_markup=reply_markup)
                if res and res.get("ok"):
                    session.message_id = res.get("result", {}).get("message_id")
                    photo_sent = True
            except Exception as exc:
                log.info("Direct photo URL send failed for %s, trying byte download: %s", thumbnail, exc)

            if not photo_sent:
                # Second attempt: fetch image bytes locally and send multipart
                img_bytes = fetch_image_bytes(thumbnail)
                if img_bytes:
                    try:
                        res = self.bot.send_photo(chat_id, img_bytes, caption=caption, reply_markup=reply_markup)
                        if res and res.get("ok"):
                            session.message_id = res.get("result", {}).get("message_id")
                            photo_sent = True
                    except Exception as exc:
                        log.warning("Multipart photo send failed: %s", exc)

        if not photo_sent:
            # Fallback to text message with link preview
            res = self.bot.send_message(chat_id, caption, reply_markup=reply_markup)
            if res and res.get("ok"):
                session.message_id = res.get("result", {}).get("message_id")

    def handle_callback(self, chat_id: int, msg_id: int | None, query_id: str | None, data: str) -> None:
        """Handle incoming inline button callbacks starting with 'search:'."""
        with self._lock:
            session = self._sessions.get(chat_id)

        if data == "search:noop":
            if query_id:
                self.bot.answer_callback_query(query_id)
            return

        if data == "search:close":
            with self._lock:
                self._sessions.pop(chat_id, None)
            if query_id:
                self.bot.answer_callback_query(query_id, "Пошук закрито")
            if msg_id:
                self.bot.api_call("editMessageReplyMarkup", params={
                    "chat_id": chat_id,
                    "message_id": msg_id,
                    "reply_markup": {"inline_keyboard": []},
                })
            return

        if not session or not session.results:
            if query_id:
                self.bot.answer_callback_query(query_id, "Сесія пошуку застаріла. Виконайте /search знову.")
            return

        if data == "search:next":
            session.index = (session.index + 1) % len(session.results)
            if query_id:
                self.bot.answer_callback_query(query_id)
            self._send_card(session)
            return

        if data == "search:prev":
            session.index = (session.index - 1) % len(session.results)
            if query_id:
                self.bot.answer_callback_query(query_id)
            self._send_card(session)
            return

        if data.startswith("search:dl:printables:"):
            model_id = data.removeprefix("search:dl:printables:")
            if query_id:
                self.bot.answer_callback_query(query_id, "Отримую файли моделі...")
            self._executor.submit(self._handle_printables_download, chat_id, session, model_id)
            return

        if data.startswith("search:dlstl:printables:"):
            parts = data.split(":")
            if len(parts) >= 5:
                model_id, stl_id = parts[3], parts[4]
                if query_id:
                    self.bot.answer_callback_query(query_id, "Завантажую вибраний STL...")
                self._executor.submit(self._download_and_feed_stl, chat_id, model_id, stl_id)
            return

    def _handle_printables_download(self, chat_id: int, session: SearchSession, model_id: str) -> None:
        """Fetch list of STLs for model, download immediately if single file or prompt user."""
        try:
            stls = session.stls_cache.get(model_id) or get_printables_model_stls(model_id)
            session.stls_cache[model_id] = stls
            if not stls:
                self.bot.send_message(chat_id, "❌ У цієї моделі немає доступних STL-файлів на Printables.")
                return

            if len(stls) == 1:
                stl = stls[0]
                self._download_and_feed_stl(chat_id, model_id, str(stl["id"]), str(stl.get("name", "model.stl")))
            else:
                # Multiple STLs: prompt user to pick one
                buttons = []
                for s in stls[:8]:  # Limit to 8 buttons
                    name = str(s.get("name", "part.stl"))
                    size_mb = (s.get("fileSize") or 0) / (1024 * 1024)
                    label = f"{name[:25]} ({size_mb:.1f} MB)" if size_mb > 0 else name[:30]
                    buttons.append([{"text": f"🖨 {label}", "callback_data": f"search:dlstl:printables:{model_id}:{s['id']}"}])
                buttons.append([{"text": "❌ Скасувати", "callback_data": "search:close"}])
                self.bot.send_message(
                    chat_id,
                    f"У моделі знайдено {len(stls)} STL-файлів. Оберіть файл для друку:",
                    reply_markup={"inline_keyboard": buttons},
                )
        except Exception as exc:
            log.exception("Failed to query Printables STLs for %s: %s", model_id, exc)
            self.bot.send_message(chat_id, f"❌ Помилка отримання файлів із Printables: {exc}")

    def _download_and_feed_stl(
        self, chat_id: int, model_id: str, stl_id: str, stl_name: str | None = None
    ) -> None:
        try:
            if not stl_name:
                # Resolve name from cache if available
                session = self._sessions.get(chat_id)
                stls = session.stls_cache.get(model_id, []) if session else []
                match = next((s for s in stls if str(s.get("id")) == str(stl_id)), None)
                stl_name = str(match.get("name", f"model_{stl_id}.stl")) if match else f"model_{stl_id}.stl"

            safe_name = _safe_filename(stl_name)
            if not safe_name.lower().endswith((".stl", ".3mf")):
                safe_name += ".stl"

            self.bot.send_message(chat_id, f"⏳ Завантажую «{safe_name}» з Printables...")
            link = get_printables_download_url(model_id, stl_id)
            stl_bytes = download_stl_bytes(link)

            self.bot.send_message(chat_id, f"✓ Завантажено {len(stl_bytes) / 1024 / 1024:.2f} МБ. Готую пластину до друку...")

            if self.print_workflow:
                # Pass into print_workflow using virtual document cache in bot
                virtual_id = f"virtual:{uuid.uuid4().hex[:12]}"
                if not hasattr(self.bot, "_virtual_files"):
                    self.bot._virtual_files = {}
                self.bot._virtual_files[virtual_id] = stl_bytes

                doc_meta = {
                    "file_id": virtual_id,
                    "file_name": safe_name,
                    "file_size": len(stl_bytes),
                }
                self.print_workflow.receive_document(chat_id, doc_meta, private=True)
            else:
                self.bot.send_message(chat_id, "⚠️ Модуль підготовки друку не підключено. Спробуйте пізніше.")
        except Exception as exc:
            log.exception("Download failed for Printables model %s (stl: %s): %s", model_id, stl_id, exc)
            self.bot.send_message(chat_id, f"❌ Помилка завантаження файлу: {exc}")
