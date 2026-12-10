"""Shared portable paths; environment overrides existing user configuration."""

from __future__ import annotations

import json
import os
from pathlib import Path


def home_dir() -> Path:
    return Path(os.environ.get("BAMBU_STUDIO_AI_HOME", "~/.bambu-studio-ai")).expanduser().resolve()


def load_config() -> dict:
    path = home_dir() / "config.json"
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        raise ValueError(f"Cannot read configuration: {path}") from None
    if not isinstance(data, dict):
        raise ValueError(f"Configuration must be a JSON object: {path}")
    return data


def default_studio_bin() -> Path:
    bundled = home_dir() / "runtime/BambuStudio.app/Contents/MacOS/BambuStudio"
    official = Path("/Applications/BambuStudio.app/Contents/MacOS/BambuStudio")
    return bundled if bundled.is_file() else official


def path_setting(env: str, key: str, default: str | Path) -> Path:
    value = os.environ.get(env)
    if value is None:
        value = load_config().get(key, str(default))
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"Configuration field {key} must be a non-empty path string")
    path = Path(value).expanduser()
    if not path.is_absolute():
        path = home_dir() / path
    return path.resolve()


def default_user_datadir() -> Path:
    development = Path(__file__).resolve().parents[3] / ".studio-data"
    if development.is_dir():
        return development
    official = Path.home() / "Library/Application Support/BambuStudio"  # read-only: copied, never written
    return official if official.is_dir() else home_dir() / "studio-data"


def workdir() -> Path:
    return path_setting("BAMBU_MCP_WORKDIR", "workdir", "~/BambuAI")


def supervisor_dir() -> Path:
    return path_setting("BAMBU_SUPERVISOR_DIR", "supervisor_dir", workdir() / "supervisor")
