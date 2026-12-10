"""Supervisor journal and allowlist storage with credential sanitization."""

from __future__ import annotations

import json
import os
import re
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from .. import config as app_config

SEVERITY_LEVELS: dict[str, int] = {
    "info": 1,
    "warn": 2,
    "alarm": 3,
}

_JOURNAL_LOCK = threading.Lock()
_REGISTERED_SECRETS: set[str] = set()


def register_secret(secret: str | None) -> None:
    """Register a secret (e.g. token or access code) so it is scrubbed by sanitizers."""
    if secret and len(secret.strip()) >= 3:
        _REGISTERED_SECRETS.add(secret.strip())


def get_supervisor_dir(base_dir: Path | str | None = None) -> Path:
    """Return supervisor working directory (default ~/BambuAI/supervisor)."""
    if base_dir is not None:
        return Path(base_dir).expanduser().resolve()
    return app_config.supervisor_dir()


def get_events_path(base_dir: Path | str | None = None) -> Path:
    """Return path to supervisor events.jsonl."""
    return get_supervisor_dir(base_dir) / "events.jsonl"


def get_allowed_chats_path(base_dir: Path | str | None = None) -> Path:
    """Return path to supervisor allowed_chats.json."""
    return get_supervisor_dir(base_dir) / "allowed_chats.json"


def sanitize_text(text: str, extra_secrets: set[str] | None = None) -> str:
    """Scrub tokens, credentials, and bot URLs from strings."""
    if not text:
        return text

    result = text
    all_secrets = set(_REGISTERED_SECRETS)
    if extra_secrets:
        for s in extra_secrets:
            if s and len(s.strip()) >= 3:
                all_secrets.add(s.strip())

    # Replace exact registered secrets
    for secret in all_secrets:
        if secret in result:
            result = result.replace(secret, "***")

    # Redact Telegram bot tokens in URLs: /bot<token>/ -> /bot***/
    result = re.sub(r"(https?://api\.telegram\.org/bot)[^/]+(/?)", r"\1***\2", result)
    return result


def sanitize_data(data: Any, extra_secrets: set[str] | None = None) -> Any:
    """Recursively sanitize data structures."""
    if isinstance(data, str):
        return sanitize_text(data, extra_secrets)
    if isinstance(data, dict):
        return {
            sanitize_text(str(k), extra_secrets): sanitize_data(v, extra_secrets)
            for k, v in data.items()
        }
    if isinstance(data, list):
        return [sanitize_data(item, extra_secrets) for item in data]
    if isinstance(data, tuple):
        return tuple(sanitize_data(item, extra_secrets) for item in data)
    return data


class Journal:
    """Thread-safe events journal and allowlist manager."""

    def __init__(self, supervisor_dir: Path | str | None = None) -> None:
        self.supervisor_dir = get_supervisor_dir(supervisor_dir)
        self.events_path = self.supervisor_dir / "events.jsonl"
        self.allowed_chats_path = self.supervisor_dir / "allowed_chats.json"

    def record_event(
        self,
        kind: str,
        severity: str = "info",
        message: str = "",
        data: dict[str, Any] | None = None,
        ts: str | None = None,
    ) -> dict[str, Any]:
        """Format, sanitize, and append an event to events.jsonl."""
        sev = severity.lower() if severity.lower() in SEVERITY_LEVELS else "info"
        event = {
            "ts": ts or datetime.now(timezone.utc).isoformat(),
            "kind": kind,
            "severity": sev,
            "message": sanitize_text(message),
            "data": sanitize_data(data or {}),
        }
        self.append_event(event)
        return event

    def append_event(self, event: dict[str, Any]) -> None:
        """Append raw event dictionary to events.jsonl with directory creation and sanitization."""
        sanitized = sanitize_data(event)
        line = json.dumps(sanitized, ensure_ascii=False) + "\n"
        with _JOURNAL_LOCK:
            self.events_path.parent.mkdir(parents=True, exist_ok=True)
            with self.events_path.open("a", encoding="utf-8") as f:
                f.write(line)
                f.flush()

    def read_events(
        self,
        limit: int = 50,
        min_severity: str = "info",
    ) -> list[dict[str, Any]]:
        """Read recent events matching min_severity threshold."""
        if not self.events_path.is_file():
            return []

        min_level = SEVERITY_LEVELS.get(min_severity.lower(), 1)
        matched: list[dict[str, Any]] = []

        with _JOURNAL_LOCK:
            with self.events_path.open("r", encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        record = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if not isinstance(record, dict):
                        continue
                    sev = str(record.get("severity", "info")).lower()
                    if SEVERITY_LEVELS.get(sev, 1) >= min_level:
                        matched.append(record)

        if limit > 0:
            return matched[-limit:]
        return matched

    # Allowlist management
    def latest_start(self, file: str | None) -> dict[str, Any]:
        """Find the most recent MCP start matching a reported filename."""
        for event in reversed(self.read_events(limit=0)):
            data = event.get("data", {})
            if event.get("kind") == "own_command" and data.get("command") == "start_print":
                if file and file in (data.get("file"), data.get("subtask_name")):
                    return {**data, "start_ts": event["ts"]}
        return {"file": file}

    def load_allowed_chats(self) -> dict[str, Any]:
        """Load allowed_chats.json or return empty state."""
        if not self.allowed_chats_path.is_file():
            return {"owner": None, "allowed": []}
        try:
            with self.allowed_chats_path.open("r", encoding="utf-8") as f:
                data = json.load(f)
                if isinstance(data, dict):
                    owner = data.get("owner")
                    allowed = data.get("allowed", [])
                    return {
                        "owner": int(owner) if owner is not None else None,
                        "allowed": [int(cid) for cid in allowed if str(cid).lstrip("-").isdigit()],
                    }
        except Exception:
            pass
        return {"owner": None, "allowed": []}

    def save_allowed_chats(self, data: dict[str, Any]) -> None:
        """Write allowed_chats.json atomically."""
        self.allowed_chats_path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = self.allowed_chats_path.with_suffix(".tmp")
        payload = json.dumps(data, indent=2, ensure_ascii=False) + "\n"
        with tmp_path.open("w", encoding="utf-8") as f:
            f.write(payload)
            f.flush()
        tmp_path.replace(self.allowed_chats_path)

    def is_allowlist_empty(self) -> bool:
        """Return True if no chats have been allowed yet."""
        state = self.load_allowed_chats()
        return not state.get("allowed") and state.get("owner") is None

    def is_chat_allowed(self, chat_id: int) -> bool:
        """Check if chat_id is allowed."""
        state = self.load_allowed_chats()
        return int(chat_id) in state.get("allowed", [])

    def get_owner(self) -> int | None:
        """Return current owner chat_id or None."""
        state = self.load_allowed_chats()
        return state.get("owner")

    def get_all_allowed(self) -> list[int]:
        """Return list of all allowed chat IDs."""
        state = self.load_allowed_chats()
        return list(state.get("allowed", []))

    def bind_first_owner(self, chat_id: int) -> bool:
        """If allowlist is empty, set chat_id as owner and save."""
        state = self.load_allowed_chats()
        if not state.get("allowed") and state.get("owner") is None:
            state["owner"] = int(chat_id)
            state["allowed"] = [int(chat_id)]
            self.save_allowed_chats(state)
            return True
        return False

    def allow_chat(self, chat_id: int) -> bool:
        """Add chat_id to allowed chats list."""
        cid = int(chat_id)
        state = self.load_allowed_chats()
        allowed = set(state.get("allowed", []))
        if cid not in allowed:
            allowed.add(cid)
            state["allowed"] = sorted(allowed)
            self.save_allowed_chats(state)
            return True
        return False

    def revoke_chat(self, chat_id: int) -> bool:
        """Remove chat_id from allowed chats list."""
        cid = int(chat_id)
        state = self.load_allowed_chats()
        allowed = [c for c in state.get("allowed", []) if c != cid]
        if len(allowed) != len(state.get("allowed", [])):
            state["allowed"] = allowed
            if state.get("owner") == cid:
                state["owner"] = allowed[0] if allowed else None
            self.save_allowed_chats(state)
            return True
        return False
