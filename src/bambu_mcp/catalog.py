"""Local 3D model catalog for Bambu MCP.

Maintains a local catalog of 3D models at $BAMBU_MCP_WORKDIR/catalog.json.
Uses stdlib only (json, hashlib, fcntl, os.replace).
Provides atomic writes under fcntl.flock on a sibling lock file (catalog.json.lock)
to support concurrent MCP server processes without data loss.
"""

from __future__ import annotations

import contextlib
import fcntl
import hashlib
import json
import os
import tempfile
from collections.abc import Generator
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

# Default allowed extensions if not imported from server
DEFAULT_VALID_MODEL_EXTENSIONS: frozenset[str] = frozenset(
    {".stl", ".3mf", ".obj", ".step", ".stp"}
)

MAX_CATALOG_MODELS = 2000
MAX_SCANNED_ENTRIES = 50000


class ModelNotFoundError(KeyError, ValueError):
    """Raised when a model ID is not found in the catalog."""

    pass


def _get_valid_extensions() -> frozenset[str]:
    """Retrieve VALID_MODEL_EXTENSIONS from server or fallback to default."""
    try:
        from bambu_mcp.server import VALID_MODEL_EXTENSIONS

        return VALID_MODEL_EXTENSIONS
    except (ImportError, AttributeError):
        return DEFAULT_VALID_MODEL_EXTENSIONS


def _get_workdir(workdir: Path | str | None = None) -> Path:
    """Resolve workdir from argument or BAMBU_MCP_WORKDIR env var."""
    if workdir is not None:
        return Path(workdir).expanduser().resolve()
    from bambu_mcp.server import get_workdir

    return get_workdir().resolve()


def get_catalog_path(workdir: Path | str | None = None) -> Path:
    """Return the absolute path to catalog.json."""
    return _get_workdir(workdir) / "catalog.json"


@contextlib.contextmanager
def _catalog_lock(catalog_path: Path, exclusive: bool = True) -> Generator[None, None, None]:
    """Context manager acquiring flock on sibling lock file."""
    catalog_path.parent.mkdir(parents=True, exist_ok=True)
    lock_path = catalog_path.with_name(catalog_path.name + ".lock")
    flags = fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH
    with lock_path.open("a", encoding="utf-8") as f:
        fcntl.flock(f.fileno(), flags)
        try:
            yield
        finally:
            try:
                fcntl.flock(f.fileno(), fcntl.LOCK_UN)
            except OSError:
                pass


def _load_catalog_unlocked(catalog_path: Path) -> dict[str, Any]:
    """Load catalog dict from catalog.json without locking."""
    if not catalog_path.exists():
        return {"version": 1, "models": {}}
    # Corrupt file raises (never silently reset: the next write would destroy entries).
    with catalog_path.open("r", encoding="utf-8") as f:
        data = json.load(f)
    if not isinstance(data, dict) or not isinstance(data.get("models"), dict):
        raise ValueError(f"Corrupt catalog file: {catalog_path}")
    return data


def _save_catalog_unlocked(catalog_path: Path, data: dict[str, Any]) -> None:
    """Save catalog dict atomically using temp file and os.replace."""
    catalog_path.parent.mkdir(parents=True, exist_ok=True)
    temp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            dir=catalog_path.parent,
            prefix="catalog_",
            suffix=".tmp",
            delete=False,
            mode="w",
            encoding="utf-8",
        ) as tf:
            temp_path = Path(tf.name)
            json.dump(data, tf, indent=2)
            tf.flush()
            os.fsync(tf.fileno())
        os.replace(temp_path, catalog_path)
        temp_path = None
    finally:
        if temp_path and temp_path.exists():
            try:
                temp_path.unlink()
            except OSError:
                pass


def _compute_sha256(path: Path) -> str:
    """Compute sha256 hex digest of file contents."""
    h = hashlib.sha256()
    with path.open("rb") as f:
        while chunk := f.read(65536):
            h.update(chunk)
    return h.hexdigest()


def _get_geometry(path: Path) -> tuple[dict[str, float] | None, int | None]:
    """Extract model dimensions and triangle count reusing server geometry parser.

    Returns (dimensions, triangle_count); both null for STEP files or on parse error.
    """
    ext = path.suffix.lower()
    if ext in (".step", ".stp"):
        return None, None
    try:
        from bambu_mcp.server import _parse_model_geometry

        supported, size, tri_count, _ = _parse_model_geometry(path)
        if not supported or size is None:
            return None, None
        return size, tri_count
    except Exception:
        return None, None


def _check_available_paths(entry: dict[str, Any]) -> tuple[list[str], bool]:
    """Determine which paths currently exist with matching file size."""
    expected_size = entry.get("size_bytes")
    available: list[str] = []
    for p_str in entry.get("paths", []):
        p = Path(p_str)
        if p.exists() and p.is_file():
            try:
                if expected_size is None or p.stat().st_size == expected_size:
                    available.append(str(p))
            except OSError:
                pass
    missing = len(available) == 0
    return available, missing


def catalog_add(
    paths: list[str] | None = None,
    folder: str | None = None,
    recursive: bool = True,
    tags: list[str] | None = None,
    source: str | None = None,
    license: str | None = None,
    workdir: Path | str | None = None,
) -> dict[str, Any]:
    """Index supported 3D model files into the local catalog.

    Exactly one of paths or folder must be provided.
    Deduplicates models by file content SHA256 (merging new paths and unioning tags).
    Caps operations at 2000 supported model files per call (safety cap of 50000 scanned entries).
    Skips hidden directories and BAMBU_MCP_WORKDIR itself.

    Returns:
        {"added": [...ids], "updated": [...ids], "skipped": [{"path": str, "reason": str}]}
    """
    if (paths is None and folder is None) or (paths is not None and folder is not None):
        raise ValueError("Exactly one of 'paths' or 'folder' must be provided.")

    resolved_workdir = _get_workdir(workdir)
    catalog_path = get_catalog_path(resolved_workdir)
    valid_exts = _get_valid_extensions()

    raw_candidates: list[Path] = []
    skipped: list[dict[str, str]] = []

    if paths is not None:
        if not isinstance(paths, list) or len(paths) == 0:
            raise ValueError("paths must be a non-empty list of file paths.")
        if len(paths) > MAX_SCANNED_ENTRIES:
            raise ValueError(
                f"Too many entries: {len(paths)} exceeds limit of {MAX_SCANNED_ENTRIES} entries per call."
            )
        supported_model_paths = [
            p_str for p_str in paths if Path(p_str).suffix.lower() in valid_exts
        ]
        if len(supported_model_paths) > MAX_CATALOG_MODELS:
            raise ValueError(
                f"Too many model files: {len(supported_model_paths)} exceeds limit of {MAX_CATALOG_MODELS} supported model files per call."
            )

        for p_str in paths:
            p = Path(p_str).expanduser().resolve()
            if p == resolved_workdir or resolved_workdir in p.parents:
                skipped.append({"path": str(p), "reason": "Inside BAMBU_MCP_WORKDIR"})
                continue
            if not p.exists():
                skipped.append({"path": str(p), "reason": f"File not found: {p_str}"})
                continue
            if not p.is_file():
                skipped.append({"path": str(p), "reason": f"Not a regular file: {p_str}"})
                continue
            if p.suffix.lower() not in valid_exts:
                skipped.append(
                    {
                        "path": str(p),
                        "reason": f"Unsupported extension {p.suffix!r}. Allowed: {sorted(valid_exts)}",
                    }
                )
                continue
            raw_candidates.append(p)

    else:
        assert folder is not None
        folder_path = Path(folder).expanduser().resolve()
        if not folder_path.exists():
            raise FileNotFoundError(f"Folder not found: {folder}")
        if not folder_path.is_dir():
            raise ValueError(f"Folder path is not a directory: {folder}")
        if folder_path == resolved_workdir or resolved_workdir in folder_path.parents:
            return {
                "added": [],
                "updated": [],
                "skipped": [{"path": str(folder_path), "reason": "Inside BAMBU_MCP_WORKDIR"}],
            }

        total_scanned = 0
        if recursive:
            for root, dirs, files in os.walk(folder_path):
                root_p = Path(root).resolve()
                if root_p == resolved_workdir or resolved_workdir in root_p.parents:
                    dirs.clear()
                    continue
                # Skip hidden directories
                dirs[:] = [d for d in dirs if not d.startswith(".")]
                # Skip workdir
                dirs[:] = [
                    d
                    for d in dirs
                    if (root_p / d).resolve() != resolved_workdir
                    and resolved_workdir not in (root_p / d).resolve().parents
                ]

                for d in dirs:
                    total_scanned += 1
                    if total_scanned > MAX_SCANNED_ENTRIES:
                        raise ValueError(
                            f"Too many scanned entries: folder contains more than {MAX_SCANNED_ENTRIES} entries ({total_scanned}+)"
                        )

                for f in files:
                    if f.startswith("."):
                        continue
                    total_scanned += 1
                    if total_scanned > MAX_SCANNED_ENTRIES:
                        raise ValueError(
                            f"Too many scanned entries: folder contains more than {MAX_SCANNED_ENTRIES} entries ({total_scanned}+)"
                        )
                    fp = (root_p / f).resolve()
                    if fp.suffix.lower() not in valid_exts:
                        skipped.append(
                            {
                                "path": str(fp),
                                "reason": f"Unsupported extension {fp.suffix!r}. Allowed: {sorted(valid_exts)}",
                            }
                        )
                        continue
                    raw_candidates.append(fp)
                    if len(raw_candidates) > MAX_CATALOG_MODELS:
                        raise ValueError(
                            f"Too many model files: folder contains more than {MAX_CATALOG_MODELS} supported model files ({len(raw_candidates)}+)"
                        )
        else:
            for item in folder_path.iterdir():
                if item.name.startswith("."):
                    continue
                total_scanned += 1
                if total_scanned > MAX_SCANNED_ENTRIES:
                    raise ValueError(
                        f"Too many scanned entries: folder contains more than {MAX_SCANNED_ENTRIES} entries ({total_scanned}+)"
                    )
                if item.is_file():
                    fp = item.resolve()
                    if fp.suffix.lower() not in valid_exts:
                        skipped.append(
                            {
                                "path": str(fp),
                                "reason": f"Unsupported extension {fp.suffix!r}. Allowed: {sorted(valid_exts)}",
                            }
                        )
                        continue
                    raw_candidates.append(fp)
                    if len(raw_candidates) > MAX_CATALOG_MODELS:
                        raise ValueError(
                            f"Too many model files: folder contains more than {MAX_CATALOG_MODELS} supported model files ({len(raw_candidates)}+)"
                        )

    norm_tags = sorted(list({t.strip().lower() for t in (tags or []) if t and t.strip()}))

    added_ids: list[str] = []
    updated_ids: list[str] = []

    with _catalog_lock(catalog_path, exclusive=True):
        catalog_data = _load_catalog_unlocked(catalog_path)
        models: dict[str, Any] = catalog_data.setdefault("models", {})

        for p in raw_candidates:
            sha256 = _compute_sha256(p)
            model_id = sha256[:12]
            abs_path_str = str(p.resolve())
            now_iso = datetime.now(timezone.utc).isoformat()

            if model_id in models:
                entry = models[model_id]
                existing_paths = entry.setdefault("paths", [])
                if abs_path_str not in existing_paths:
                    existing_paths.append(abs_path_str)
                existing_tags = set(entry.get("tags") or [])
                entry["tags"] = sorted(list(existing_tags.union(norm_tags)))
                entry["updated_at"] = now_iso
                if model_id not in added_ids and model_id not in updated_ids:
                    updated_ids.append(model_id)
            else:
                dimensions, triangle_count = _get_geometry(p)
                entry = {
                    "id": model_id,
                    "sha256": sha256,
                    "name": p.stem,
                    "paths": [abs_path_str],
                    "ext": p.suffix.lower(),
                    "size_bytes": p.stat().st_size,
                    "dimensions": dimensions,
                    "triangle_count": triangle_count,
                    "tags": list(norm_tags),
                    "source": source,
                    "license": license,
                    "notes": None,
                    "added_at": now_iso,
                    "updated_at": now_iso,
                }
                models[model_id] = entry
                if model_id not in added_ids:
                    added_ids.append(model_id)

        _save_catalog_unlocked(catalog_path, catalog_data)

    return {"added": added_ids, "updated": updated_ids, "skipped": skipped}


def catalog_search(
    query: str | None = None,
    tags: list[str] | None = None,
    limit: int = 20,
    workdir: Path | str | None = None,
) -> list[dict[str, Any]]:
    """Search catalog entries by substring query and required tags.

    Query matches case-insensitively across name, notes, source, or any known path.
    All given tags must match.
    Each result includes available_paths (paths that currently exist with matching size)
    and missing: bool.
    """
    resolved_workdir = _get_workdir(workdir)
    catalog_path = get_catalog_path(resolved_workdir)

    filter_tags = [t.strip().lower() for t in tags if t and t.strip()] if tags else []
    q = query.strip().lower() if query else None

    results: list[dict[str, Any]] = []

    with _catalog_lock(catalog_path, exclusive=False):
        catalog_data = _load_catalog_unlocked(catalog_path)
        models = catalog_data.get("models", {})

        for entry in models.values():
            entry_tags = set(entry.get("tags") or [])
            if filter_tags and not all(t in entry_tags for t in filter_tags):
                continue

            if q:
                name = (entry.get("name") or "").lower()
                notes = (entry.get("notes") or "").lower()
                source = (entry.get("source") or "").lower()
                paths = [p.lower() for p in (entry.get("paths") or [])]
                match = (
                    q in name
                    or q in notes
                    or q in source
                    or any(q in p for p in paths)
                )
                if not match:
                    continue

            available_paths, missing = _check_available_paths(entry)
            res = dict(entry)
            res["available_paths"] = available_paths
            res["missing"] = missing
            results.append(res)

            if limit > 0 and len(results) >= limit:
                break

    return results


def catalog_get(
    id: str,
    workdir: Path | str | None = None,
) -> dict[str, Any]:
    """Retrieve full catalog entry by ID with linked slice history.

    Slice history matches jobs under $BAMBU_MCP_WORKDIR/jobs/*/job_info.json
    whose recorded models sha256 matches this model.
    """
    resolved_workdir = _get_workdir(workdir)
    catalog_path = get_catalog_path(resolved_workdir)

    with _catalog_lock(catalog_path, exclusive=False):
        catalog_data = _load_catalog_unlocked(catalog_path)
        models = catalog_data.get("models", {})
        if id not in models:
            raise ModelNotFoundError(f"Model ID {id!r} not found in catalog.")
        entry = dict(models[id])

    available_paths, missing = _check_available_paths(entry)
    entry["available_paths"] = available_paths
    entry["missing"] = missing

    # Link slice history from $BAMBU_MCP_WORKDIR/jobs/*/job_info.json
    jobs_dir = resolved_workdir / "jobs"
    slice_history: list[dict[str, Any]] = []
    if jobs_dir.is_dir():
        for job_dir in sorted(jobs_dir.iterdir(), key=lambda p: p.name, reverse=True):
            if not job_dir.is_dir():
                continue
            info_file = job_dir / "job_info.json"
            if not info_file.is_file():
                continue
            try:
                job_data = json.loads(info_file.read_text(encoding="utf-8"))
            except Exception:
                continue
            job_models = job_data.get("models")
            if not isinstance(job_models, list):
                continue
            matched = False
            for m in job_models:
                if isinstance(m, dict) and m.get("sha256") == entry["sha256"]:
                    matched = True
                    break
            if matched:
                item = dict(job_data)
                item["job_id"] = job_dir.name
                item["job_dir"] = str(job_dir)
                slice_history.append(item)

    entry["slice_history"] = slice_history
    return entry


def catalog_update(
    id: str,
    name: str | None = None,
    tags: list[str] | None = None,
    add_tags: list[str] | None = None,
    remove_tags: list[str] | None = None,
    notes: str | None = None,
    source: str | None = None,
    license: str | None = None,
    workdir: Path | str | None = None,
) -> dict[str, Any]:
    """Update metadata for an existing catalog model."""
    resolved_workdir = _get_workdir(workdir)
    catalog_path = get_catalog_path(resolved_workdir)

    with _catalog_lock(catalog_path, exclusive=True):
        catalog_data = _load_catalog_unlocked(catalog_path)
        models = catalog_data.setdefault("models", {})
        if id not in models:
            raise ModelNotFoundError(f"Model ID {id!r} not found in catalog.")
        entry = models[id]

        if name is not None:
            entry["name"] = name.strip()
        if tags is not None:
            entry["tags"] = sorted(list({t.strip().lower() for t in tags if t and t.strip()}))
        if add_tags is not None:
            cur = set(entry.get("tags") or [])
            cur.update(t.strip().lower() for t in add_tags if t and t.strip())
            entry["tags"] = sorted(list(cur))
        if remove_tags is not None:
            rem = {t.strip().lower() for t in remove_tags if t and t.strip()}
            entry["tags"] = [t for t in (entry.get("tags") or []) if t not in rem]
        if notes is not None:
            entry["notes"] = notes
        if source is not None:
            entry["source"] = source
        if license is not None:
            entry["license"] = license

        entry["updated_at"] = datetime.now(timezone.utc).isoformat()
        _save_catalog_unlocked(catalog_path, catalog_data)
        updated_entry = dict(entry)

    available_paths, missing = _check_available_paths(updated_entry)
    updated_entry["available_paths"] = available_paths
    updated_entry["missing"] = missing
    return updated_entry


def catalog_remove(
    id: str,
    workdir: Path | str | None = None,
) -> dict[str, Any]:
    """Remove a model entry from the catalog.

    Removes only the catalog entry, never files on disk.
    """
    resolved_workdir = _get_workdir(workdir)
    catalog_path = get_catalog_path(resolved_workdir)

    with _catalog_lock(catalog_path, exclusive=True):
        catalog_data = _load_catalog_unlocked(catalog_path)
        models = catalog_data.setdefault("models", {})
        if id not in models:
            raise ModelNotFoundError(f"Model ID {id!r} not found in catalog.")
        del models[id]
        _save_catalog_unlocked(catalog_path, catalog_data)

    return {"removed": id}
