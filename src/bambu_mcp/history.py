"""Print Memory Subsystem: SQLite-backed print history, model SHA256 caching, and parameter recall."""

from __future__ import annotations

from contextlib import contextmanager
import hashlib
import json
from pathlib import Path
import sqlite3
import time
from typing import Any, Generator


class ProfileResult(dict):
    """Dictionary holding print run details with fallback access to overrides & settings."""

    def __getitem__(self, key: str) -> Any:
        if key in self:
            return super().__getitem__(key)
        overrides = self.get("overrides")
        if isinstance(overrides, dict) and key in overrides:
            return overrides[key]
        settings = self.get("settings")
        if isinstance(settings, dict) and key in settings:
            return settings[key]
        raise KeyError(key)

    def get(self, key: str, default: Any = None) -> Any:
        if key in self:
            return super().get(key, default)
        overrides = super().get("overrides")
        if isinstance(overrides, dict) and key in overrides:
            return overrides[key]
        settings = super().get("settings")
        if isinstance(settings, dict) and key in settings:
            return settings[key]
        return default


def compute_file_sha256(file_path: Path | str) -> str:
    """Compute the lowercase SHA256 hex digest of a file using 64KB streaming chunks."""
    path = Path(file_path)
    if not path.is_file():
        raise FileNotFoundError(f"Model file not found: {path}")
    hasher = hashlib.sha256()
    with open(path, "rb") as f:
        while chunk := f.read(65536):
            hasher.update(chunk)
    return hasher.hexdigest().lower()


def _ensure_schema(conn: sqlite3.Connection) -> None:
    """Create or migrate the print_runs table and associated indexes."""
    with conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS print_runs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                model_sha256 TEXT,
                model_name TEXT,
                filament_name TEXT,
                slice_settings_json TEXT,
                overrides_json TEXT,
                started_at REAL,
                finished_at REAL,
                status TEXT,
                user_rating INTEGER,
                feedback TEXT,
                vision_verdict TEXT,
                photo_paths_json TEXT
            )
        """)

        # Auto-migration: check for missing columns and alter table if needed
        cursor = conn.execute("PRAGMA table_info(print_runs)")
        existing_cols = {row["name"].lower() for row in cursor.fetchall()}

        canonical_columns = {
            "model_sha256": "TEXT",
            "model_name": "TEXT",
            "filament_name": "TEXT",
            "slice_settings_json": "TEXT",
            "overrides_json": "TEXT",
            "started_at": "REAL",
            "finished_at": "REAL",
            "status": "TEXT",
            "user_rating": "INTEGER",
            "feedback": "TEXT",
            "vision_verdict": "TEXT",
            "photo_paths_json": "TEXT",
        }

        for col_name, col_type in canonical_columns.items():
            if col_name.lower() not in existing_cols:
                conn.execute(f"ALTER TABLE print_runs ADD COLUMN {col_name} {col_type}")

        # Indexes for fast lookup by model, status, and start time
        conn.execute("CREATE INDEX IF NOT EXISTS idx_print_runs_model_sha ON print_runs(model_sha256)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_print_runs_status ON print_runs(status)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_print_runs_started_at ON print_runs(started_at)")


def init_db(db_path: Path | str) -> sqlite3.Connection:
    """Initialize SQLite database with WAL mode, foreign keys, and auto-migration."""
    if str(db_path) == ":memory:":
        conn = sqlite3.connect(":memory:", timeout=30.0, check_same_thread=False)
    else:
        path = Path(db_path).resolve()
        path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(path), timeout=30.0, check_same_thread=False)

    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode = WAL;")
    conn.execute("PRAGMA synchronous = NORMAL;")
    conn.execute("PRAGMA busy_timeout = 30000;")
    conn.execute("PRAGMA foreign_keys = ON;")

    _ensure_schema(conn)
    return conn


@contextmanager
def get_db_connection(db_path: Path | str | sqlite3.Connection) -> Generator[sqlite3.Connection, None, None]:
    """Provide a database connection context manager, closing it only if newly opened."""
    if isinstance(db_path, sqlite3.Connection):
        yield db_path
    else:
        conn = init_db(db_path)
        try:
            yield conn
        finally:
            conn.close()


def record_run_start(
    db_path: Path | str | sqlite3.Connection,
    model_sha256: str,
    model_name: str,
    filament_name: str,
    settings: dict,
    overrides: dict | None = None,
    *,
    started_at: float | None = None,
    status: str = "started",
) -> int:
    """Record start of a print run into SQLite database. Returns inserted run_id."""
    settings_json = json.dumps(settings if settings is not None else {})
    overrides_json = json.dumps(overrides if overrides is not None else {})
    ts = time.time() if started_at is None else float(started_at)

    with get_db_connection(db_path) as conn:
        with conn:
            cursor = conn.execute(
                """
                INSERT INTO print_runs (
                    model_sha256,
                    model_name,
                    filament_name,
                    slice_settings_json,
                    overrides_json,
                    started_at,
                    status
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    str(model_sha256),
                    str(model_name),
                    str(filament_name),
                    settings_json,
                    overrides_json,
                    ts,
                    str(status),
                ),
            )
            return cursor.lastrowid


def record_run_finish(
    db_path: Path | str | sqlite3.Connection,
    run_id: int,
    status: str,
    vision_verdict: str | None = None,
    feedback: str | None = None,
    rating: int | None = None,
    photos: list[str] | None = None,
    *,
    user_rating: int | None = None,
    photo_paths: list[str] | None = None,
    finished_at: float | None = None,
) -> None:
    """Record completion/termination of a print run, updating status, rating, verdict, and feedback."""
    effective_rating = rating if rating is not None else user_rating
    if effective_rating is not None:
        if not isinstance(effective_rating, int) or not (1 <= effective_rating <= 5):
            raise ValueError(f"user_rating must be an integer between 1 and 5, got {effective_rating}")

    effective_photos = photos if photos is not None else photo_paths
    photos_json = json.dumps(list(effective_photos)) if effective_photos is not None else None
    ts = time.time() if finished_at is None else float(finished_at)

    with get_db_connection(db_path) as conn:
        with conn:
            cursor = conn.execute(
                """
                UPDATE print_runs
                SET finished_at = ?,
                    status = ?,
                    vision_verdict = ?,
                    feedback = ?,
                    user_rating = ?,
                    photo_paths_json = ?
                WHERE id = ?
                """,
                (
                    ts,
                    str(status),
                    str(vision_verdict) if vision_verdict is not None else None,
                    str(feedback) if feedback is not None else None,
                    effective_rating,
                    photos_json,
                    int(run_id),
                ),
            )
            if cursor.rowcount == 0:
                raise ValueError(f"Print run with id {run_id} not found")


def _row_to_dict(row: sqlite3.Row) -> ProfileResult:
    """Convert database row to ProfileResult dictionary with parsed JSON fields."""
    try:
        slice_settings = json.loads(row["slice_settings_json"]) if row["slice_settings_json"] else {}
    except (TypeError, ValueError):
        slice_settings = {}

    try:
        overrides = json.loads(row["overrides_json"]) if row["overrides_json"] else {}
    except (TypeError, ValueError):
        overrides = {}

    try:
        photos = json.loads(row["photo_paths_json"]) if row["photo_paths_json"] else None
    except (TypeError, ValueError):
        photos = None

    return ProfileResult({
        "id": row["id"],
        "run_id": row["id"],
        "model_sha256": row["model_sha256"],
        "model_name": row["model_name"],
        "filament_name": row["filament_name"],
        "settings": slice_settings,
        "slice_settings": slice_settings,
        "slice_settings_json": row["slice_settings_json"],
        "overrides": overrides,
        "process_overrides": overrides,
        "overrides_json": row["overrides_json"],
        "started_at": row["started_at"],
        "finished_at": row["finished_at"],
        "status": row["status"],
        "user_rating": row["user_rating"],
        "feedback": row["feedback"],
        "vision_verdict": row["vision_verdict"],
        "photos": photos,
        "photo_paths_json": row["photo_paths_json"],
    })


def get_history_for_model(
    db_path: Path | str | sqlite3.Connection,
    model_sha256: str,
) -> list[dict]:
    """Retrieve history of print runs for a given model hash, ordered newest first."""
    with get_db_connection(db_path) as conn:
        cursor = conn.execute(
            """
            SELECT * FROM print_runs
            WHERE model_sha256 = ?
            ORDER BY started_at DESC, id DESC
            """,
            (str(model_sha256),),
        )
        return [_row_to_dict(row) for row in cursor.fetchall()]


def get_best_profile_for_model(
    db_path: Path | str | sqlite3.Connection,
    model_sha256: str,
) -> dict | None:
    """Return the profile (overrides/settings) of the best successful print for a model.

    Prioritizes rated success (highest user_rating first) over unrated success,
    and more recent successful prints over older ones. Excludes non-successful prints.
    """
    with get_db_connection(db_path) as conn:
        cursor = conn.execute(
            """
            SELECT * FROM print_runs
            WHERE model_sha256 = ? AND LOWER(status) = 'success'
            ORDER BY
                CASE WHEN user_rating IS NOT NULL THEN 1 ELSE 0 END DESC,
                user_rating DESC,
                COALESCE(finished_at, started_at) DESC,
                id DESC
            LIMIT 1
            """,
            (str(model_sha256),),
        )
        row = cursor.fetchone()
        if not row:
            return None
        return _row_to_dict(row)


__all__ = [
    "ProfileResult",
    "init_db",
    "get_db_connection",
    "record_run_start",
    "record_run_finish",
    "get_history_for_model",
    "get_best_profile_for_model",
    "compute_file_sha256",
]
