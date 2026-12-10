"""Bambu MCP tools for slicing 3D models with Bambu Studio CLI.

Exposes thirty-two tools:
  list_presets               – browse exported machine/process/filament presets
  get_preset_settings        – read resolved settings of one preset
  check_model                – inspect model geometry and printable volume fit
  analyze_model              – pre-print printability analysis for Bambu Lab P2S
  recommend_settings         – recommend Bambu Studio process settings based on analysis
  slice_model                – slice model files into a .3mf (never prints)
  handoff_to_official_studio – open a sliced .3mf in the official Bambu Studio
  get_slice_result           – re-read result.json for a previous job
  get_plate_preview          – return embedded plate preview PNG from sliced .3mf
  get_gcode_preview          – render sliced toolpaths with highlighted supports from G-code
  preflight_check            – pre-print sanity checks on sliced G-code, support ratio, and slicer warnings
  cleanup_jobs               – remove old slice job directories to reclaim disk space
  get_ams_state              – read loaded AMS filament slots and external spool
  get_printer_status         – read printer status, temperatures, progress, and AMS trays
  get_ai_detectors           – read printer AI detectors configuration and sensitivity
  get_camera_frame           – capture live camera frame from chamber camera over RTSPS
  get_supervisor_events      – read recent events from supervisor journal
  catalog_add                – index model files or folders into local catalog
  catalog_search             – search local model catalog by query or tags
  catalog_get                – inspect catalog model and linked slice history
  catalog_update             – update catalog model metadata, tags, or notes
  catalog_remove             – remove a model entry from catalog (never deletes files)
  search_models              – search MakerWorld and Printables for ready-made models (metadata only)
  pause_print                – pause an active print (requires BAMBU_ALLOW_COMMANDS=1)
  resume_print               – resume a paused print (requires BAMBU_ALLOW_COMMANDS=1)
  stop_print                 – stop/cancel an active or paused print (requires BAMBU_ALLOW_COMMANDS=1)
  skip_objects               – skip failed objects during a print (requires BAMBU_ALLOW_COMMANDS=1)
  set_chamber_light          – turn printer chamber light on or off (requires BAMBU_ALLOW_COMMANDS=1)
  set_print_speed            – set print speed profile (requires BAMBU_ALLOW_COMMANDS=1)
  set_ai_detector            – configure printer AI detector module and sensitivity (requires BAMBU_ALLOW_COMMANDS=1)
  list_print_objects         – list printable object IDs and names from a sliced .3mf job
  start_print                – upload 3MF and start print (requires BAMBU_ALLOW_COMMANDS=1 and explicit confirmation)

Printer commands are opt-in and gated by the BAMBU_ALLOW_COMMANDS=1 environment switch.
Starting prints is the only tool that starts physical motion+heating and strictly requires human confirmation.
Manual axis moves, heating outside a print, arbitrary G-code, firmware updates,
and calibration are NOT available.
"""

from __future__ import annotations

import difflib
import hashlib
import json
import logging
import math
import os
import re
import shutil
import struct
import subprocess
import tempfile
import time
import uuid
import xml.etree.ElementTree as ET
import zipfile
from collections.abc import Iterable
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from bambu_mcp import registry as mcp
from bambu_mcp.registry import Image
from bambu_mcp import config as app_config
from bambu_mcp.presets import export_presets

from bambu_mcp.analysis import (
    _transform_vertex,
    analyze_mesh,
    compute_orientation_candidates,
    load_triangles,
    recommend,
)

from bambu_mcp.printer.discovery import find_ip_by_mac
from bambu_mcp.printer import (
    ALLOWED_STORAGE_MODES,
    ERROR_CODE_MEANINGS,
    MODULES_WITH_LEVELS,
    PrinterAuthError,
    PrinterConnectionError,
    PrinterUnreachableError,
    PrinterSettings,
    PrinterStatus,
    Tray,
    build_chamber_light,
    build_pause,
    build_print_speed,
    build_project_file,
    build_resume,
    build_skip_objects,
    build_stop,
    build_xcam_control_set,
    check_light_preconditions,
    check_pause_preconditions,
    check_resume_preconditions,
    check_skip_objects_preconditions,
    check_speed_preconditions,
    check_start_print_preconditions,
    check_stop_preconditions,
    commands_enabled,
    decode_xcam_cfg,
    grab_frame,
    map_bed_type,
    parse_ai_detectors,
    parse_chamber_light,
    parse_status,
    parse_trays,
    read_report,
    send_command,
    upload_file,
    upload_file_tunnel6000,
    validate_remote_name,
)
from bambu_mcp import catalog
from bambu_mcp.gcode_preview import generate_gcode_preview
from bambu_mcp.preflight import run_preflight_check
from bambu_mcp.search import (
    MAX_LIMIT,
    SITE_NAMES,
    SITES,
    SORT_KEYS,
    search,
)

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

CREDENTIAL_KEYS: frozenset[str] = frozenset(
    {
        "print_host",
        "print_host_webui",
        "printhost_apikey",
        "printhost_port",
        "printhost_cafile",
        "printhost_user",
        "printhost_password",
        "printhost_ssl_ignore_revoke",
        "printhost_authorization_type",
    }
)

# From BambuStudio/src/libslic3r/PrintConfig.cpp ~line 1372
VALID_BED_TYPES: frozenset[str] = frozenset(
    {
        "Cool Plate",
        "Engineering Plate",
        "High Temp Plate",
        "Textured PEI Plate",
        "Supertack Plate",
    }
)

# Matches the user's installed build plate (Textured PEI Plate on P2S)
DEFAULT_BED_TYPE: str = "Textured PEI Plate"

VALID_MODEL_EXTENSIONS: frozenset[str] = frozenset(
    {".stl", ".3mf", ".obj", ".step", ".stp"}
)

# Preset identity keys: overriding them would mislabel the preset.
IDENTITY_KEYS: frozenset[str] = frozenset(
    {"name", "inherits", "from", "type", "version", "setting_id", "instantiation"}
)

# ---------------------------------------------------------------------------
# Configuration (env vars with defaults)
# ---------------------------------------------------------------------------

DEFAULT_STUDIO_BIN = str(app_config.default_studio_bin())
DEFAULT_USER_DATADIR = str(app_config.default_user_datadir())
DEFAULT_OFFICIAL_APP = "/Applications/BambuStudio.app"
DEFAULT_WORKDIR = "~/BambuAI"


def get_studio_bin() -> Path:
    return app_config.path_setting("BAMBU_STUDIO_BIN", "studio_bin", app_config.default_studio_bin())


def get_user_datadir() -> Path:
    return app_config.path_setting("BAMBU_USER_DATADIR", "user_datadir", app_config.default_user_datadir())


def get_official_app() -> Path:
    return app_config.path_setting("BAMBU_OFFICIAL_APP", "official_app", DEFAULT_OFFICIAL_APP)


def get_workdir() -> Path:
    return app_config.workdir()


DEFAULT_BAMBU_STUDIO_AI_HOME = "~/.bambu-studio-ai"


def get_bambu_home_dir(home_dir: Path | str | None = None) -> Path:
    """Return user-level config/secrets directory ($BAMBU_STUDIO_AI_HOME or ~/.bambu-studio-ai)."""
    if home_dir is not None:
        return Path(home_dir).expanduser().resolve()
    base = os.environ.get("BAMBU_STUDIO_AI_HOME") or DEFAULT_BAMBU_STUDIO_AI_HOME
    return Path(base).expanduser().resolve()


def resolve_printer_settings(home_dir: Path | str | None = None) -> PrinterSettings:
    """Resolve printer connection settings in order: env vars win, fallback to user config.

    Order:
      1. Env vars: BAMBU_IP, BAMBU_MAC, BAMBU_SERIAL, BAMBU_ACCESS_CODE
      2. Config files in $BAMBU_STUDIO_AI_HOME or ~/.bambu-studio-ai:
         - config.json: printer_ip, printer_mac, serial
         - .secrets.json: access_code
    """
    config: dict[str, Any] = {}
    h_dir = get_bambu_home_dir(home_dir)

    for filename in ("config.json", ".secrets.json"):
        cfg_path = h_dir / filename
        if cfg_path.is_file():
            try:
                with cfg_path.open(encoding="utf-8") as f:
                    data = json.load(f)
                    if isinstance(data, dict):
                        config.update(data)
            except Exception:
                pass

    ip = (os.environ.get("BAMBU_IP") or str(config.get("printer_ip") or "")).strip()
    mac = (os.environ.get("BAMBU_MAC") or str(config.get("printer_mac") or "")).strip()
    if mac:
        found = find_ip_by_mac(mac)  # raises ValueError on a malformed MAC
        if found:
            ip = found
        elif not ip:
            raise PrinterUnreachableError(
                "no device with the configured MAC address answers on the local network "
                "— printer off or this computer is on another network"
            )
    serial = os.environ.get("BAMBU_SERIAL") or str(config.get("serial") or "")
    access_code = os.environ.get("BAMBU_ACCESS_CODE") or str(config.get("access_code") or "")

    return PrinterSettings(
        ip=ip,
        serial=serial.strip(),
        access_code=access_code.strip(),
    )


def mask_serial(serial: str) -> str:
    """Mask serial number like the skill does: e.g. 01P0…999."""
    if not serial:
        return ""
    if len(serial) > 7:
        return f"{serial[:4]}…{serial[-3:]}"
    return "…"


def _sanitize_text(text: str, settings: PrinterSettings | None = None) -> str:
    """Ensure credentials never appear in messages or logs; mask serial numbers."""
    if not text:
        return text
    if settings:
        if settings.access_code and settings.access_code in text:
            text = text.replace(settings.access_code, "***")
        if settings.serial and len(settings.serial) > 4 and settings.serial in text:
            text = text.replace(settings.serial, mask_serial(settings.serial))
    env_code = os.environ.get("BAMBU_ACCESS_CODE")
    if env_code and env_code in text:
        text = text.replace(env_code, "***")
    env_serial = os.environ.get("BAMBU_SERIAL")
    if env_serial and len(env_serial) > 4 and env_serial in text:
        text = text.replace(env_serial, mask_serial(env_serial))
    return text


def tray_label(tray: Tray) -> str:
    """Studio-style slot name: 'A1'..'A4' for unit 0, 'B1'.. for unit 1, 'Ext' for external spool."""
    if tray.unit is None:
        return "Ext"
    if tray.unit >= 128:
        return f"HT{tray.unit - 127}"
    return f"{chr(ord('A') + tray.unit)}{tray.slot + 1}"


# ---------------------------------------------------------------------------
# Preset cache
# ---------------------------------------------------------------------------

_preset_cache: dict[str, Any] | None = None  # {"profiles_dir": Path, "manifest": list, "key": tuple}


def _get_presets(refresh: bool = False) -> tuple[Path, list[dict]]:
    """Export presets once (cached). Returns (profiles_dir, manifest_profiles)."""
    global _preset_cache

    studio_bin = get_studio_bin()
    user_datadir = get_user_datadir()
    cache_key = (str(studio_bin), str(user_datadir))

    if (
        _preset_cache is not None
        and not refresh
        and _preset_cache.get("key") == cache_key
        and _preset_cache.get("profiles_dir")
        and _preset_cache["profiles_dir"].exists()
    ):
        return _preset_cache["profiles_dir"], _preset_cache["manifest"]

    if not studio_bin.exists():
        raise FileNotFoundError(f"Bambu Studio binary not found at: {studio_bin}")

    # Build a safe temp datadir (copy user/ from USER_DATADIR, never touch the real one)
    work_cache_dir = get_workdir() / ".preset-cache"
    if _preset_cache is None and work_cache_dir.is_dir():
        # First export in this process: remove only sibling pid-* dirs whose PID is dead,
        # and old-layout bambu-mcp-* leftovers. Never touch live processes' dirs.
        for entry in work_cache_dir.iterdir():
            if entry.name.startswith("pid-"):
                try:
                    pid = int(entry.name[4:])
                except ValueError:
                    continue
                if pid <= 0 or pid == os.getpid():
                    continue
                try:
                    os.kill(pid, 0)
                except ProcessLookupError:
                    if entry.is_dir() and not entry.is_symlink():
                        shutil.rmtree(entry, ignore_errors=True)
                    else:
                        entry.unlink(missing_ok=True)
                except (PermissionError, OSError):
                    pass
            elif entry.name.startswith("bambu-mcp-"):
                if entry.is_dir() and not entry.is_symlink():
                    shutil.rmtree(entry, ignore_errors=True)
                else:
                    entry.unlink(missing_ok=True)

    process_cache_dir = work_cache_dir / f"pid-{os.getpid()}"
    process_cache_dir.mkdir(parents=True, exist_ok=True)

    profiles_dir = Path(tempfile.mkdtemp(prefix="bambu-mcp-profiles-", dir=process_cache_dir))

    try:
        profiles = export_presets(studio_bin, user_datadir, profiles_dir)

        # Defensive: strip any credential keys from disk and verify none remain
        for row in profiles:
            preset_file = profiles_dir / row["file"]
            if preset_file.exists():
                preset_json = json.loads(preset_file.read_text())
                leaked = CREDENTIAL_KEYS & preset_json.keys()
                if leaked:
                    for key in leaked:
                        del preset_json[key]
                    preset_file.write_text(json.dumps(preset_json, indent=2))
                assert not (CREDENTIAL_KEYS & preset_json.keys()), (
                    f"Credential key leaked in {row['file']}"
                )

        # Clean up old profiles_dir if replacing cache
        if _preset_cache and _preset_cache.get("profiles_dir") != profiles_dir:
            shutil.rmtree(_preset_cache["profiles_dir"], ignore_errors=True)

        _preset_cache = {
            "profiles_dir": profiles_dir,
            "manifest": profiles,
            "key": cache_key,
        }
        return profiles_dir, profiles
    except BaseException:
        shutil.rmtree(profiles_dir, ignore_errors=True)
        raise


def _find_preset(manifest: list[dict], name: str, kind: str) -> dict | None:
    for row in manifest:
        if row.get("type") == kind and row.get("name") == name:
            return row
    return None


def _close_matches(manifest: list[dict], name: str, kind: str, n: int = 5) -> list[str]:
    candidates = [row["name"] for row in manifest if row.get("type") == kind and "name" in row]
    name_lower = name.lower()
    matches = [c for c in candidates if name_lower in c.lower()]
    if not matches:
        matches = difflib.get_close_matches(name, candidates, n=n)
    return matches[:n]


def _to_setting_value(value: Any) -> str:
    """Preset JSON stores every scalar as a string; bools as "0"/"1"."""
    if isinstance(value, bool):
        return "1" if value else "0"
    if isinstance(value, (int, float, str)):
        return str(value)
    raise ValueError(f"Override values must be str/int/float/bool, got {type(value).__name__}")


SETTING_ALIASES: dict[str, str] = {
    "max_detour_length": "max_travel_detour_distance",
}


def apply_overrides(preset: dict, overrides: dict[str, Any]) -> dict:
    """Return a copy of preset with overrides applied.

    Only keys already present in the resolved preset are accepted, so typos
    fail loudly instead of being silently ignored by the CLI. Range/enum
    validation is left to the slicer (errors surface in the slice log).
    """
    result = dict(preset)
    for raw_key, value in overrides.items():
        key = SETTING_ALIASES.get(raw_key, raw_key) if raw_key not in preset else raw_key
        if key in IDENTITY_KEYS or key in CREDENTIAL_KEYS:
            raise ValueError(f"Setting {key!r} cannot be overridden")
        if key not in preset:
            close = difflib.get_close_matches(key, [k for k in preset if k not in IDENTITY_KEYS], n=5)
            hint = f" Close matches: {close}" if close else ""
            raise ValueError(f"Unknown setting {key!r}.{hint}")
        current = preset[key]
        if isinstance(value, list):
            if not isinstance(current, list):
                raise ValueError(f"Setting {key!r} is a single value, not a list")
            result[key] = [_to_setting_value(v) for v in value]
        elif isinstance(current, list):
            # Per-extruder/per-filament list: apply the value to every slot.
            result[key] = [_to_setting_value(value)] * len(current)
        else:
            result[key] = _to_setting_value(value)
    return result


def _validate_hex_color(color: str) -> str:
    """Validate and normalize '#RRGGBB' hex color."""
    if not isinstance(color, str):
        raise ValueError(f"Color must be a string, got {type(color).__name__}")
    c = color.strip()
    if len(c) == 7 and c[0] == "#" and all(ch in "0123456789abcdefABCDEF" for ch in c[1:]):
        return "#" + c[1:].upper()
    raise ValueError(f"Invalid color {color!r}. Expected '#RRGGBB' hex format.")


ALLOWED_TRANSFORM_KEYS: set[str] = {
    "scale",
    "rotate_x",
    "rotate_y",
    "rotate_z",
    "orient",
    "arrange",
    "copies",
}


def _validate_transform(transform: dict[str, Any] | None) -> dict[str, Any]:
    """Validate transform dictionary keys, types, and ranges.

    Whitelisted keys:
      - scale: float/int > 0 and <= 10
      - rotate_x: float/int in [-360, 360] (degrees around X)
      - rotate_y: float/int in [-360, 360] (degrees around Y)
      - rotate_z: float/int in [-360, 360] (degrees around Z)
      - orient: bool (auto-orient model)
      - arrange: bool (auto-arrange on plate)
      - copies: int in 1..50 (number of duplicates placed on the plate)

    Raises:
        ValueError: if transform is invalid or contains unknown keys.
    """
    if transform is None:
        return {}
    if not isinstance(transform, dict):
        raise ValueError(f"transform must be a dict or None, got {type(transform).__name__}")

    unknown = set(transform.keys()) - ALLOWED_TRANSFORM_KEYS
    if unknown:
        allowed_list = sorted(ALLOWED_TRANSFORM_KEYS)
        raise ValueError(
            f"Unknown transform keys: {sorted(unknown)}. Allowed keys: {allowed_list}"
        )

    if "scale" in transform:
        val = transform["scale"]
        if not isinstance(val, (int, float)) or isinstance(val, bool):
            raise ValueError(f"'scale' must be a positive number, got {val!r}")
        if not (0 < val <= 10):
            raise ValueError(f"'scale' must be > 0 and <= 10, got {val}")

    for angle_key in ("rotate_x", "rotate_y", "rotate_z"):
        if angle_key in transform:
            val = transform[angle_key]
            if not isinstance(val, (int, float)) or isinstance(val, bool):
                raise ValueError(f"'{angle_key}' must be a number, got {val!r}")
            if not (-360 <= val <= 360):
                raise ValueError(
                    f"'{angle_key}' angle must be between -360 and 360 degrees, got {val}"
                )

    if "orient" in transform:
        val = transform["orient"]
        if not isinstance(val, bool):
            raise ValueError(f"'orient' must be a boolean, got {val!r}")

    if "arrange" in transform:
        val = transform["arrange"]
        if not isinstance(val, bool):
            raise ValueError(f"'arrange' must be a boolean, got {val!r}")

    if "copies" in transform:
        val = transform["copies"]
        if not isinstance(val, int) or isinstance(val, bool):
            raise ValueError(f"'copies' must be an integer, got {val!r}")
        if not (1 <= val <= 50):
            raise ValueError(f"'copies' must be between 1 and 50, got {val}")

    if transform.get("copies", 1) > 1 and transform.get("arrange") is False:
        raise ValueError(
            "Cannot disable arrangement ('arrange': False) when 'copies' > 1 because duplicated objects would collide on the bed"
        )

    return transform


def load_filament_preferences(workdir: Path | None = None) -> dict[str, str]:
    """Load filament preferences mapping filament_id to preset name."""
    target_dir = workdir if workdir is not None else get_workdir()
    pref_file = target_dir / "filament_preferences.json"
    if not pref_file.is_file():
        return {}
    try:
        data = json.loads(pref_file.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            return {str(k): str(v) for k, v in data.items()}
    except Exception as exc:
        log.warning("Failed to read filament preferences from %s: %s", pref_file, exc)
    return {}


def load_calibration_overrides(workdir: Path | None = None) -> dict[str, dict[str, Any]]:
    """Load filament calibration overrides mapping filament preset or material name to parameter overrides."""
    target_dir = workdir if workdir is not None else get_workdir()
    calib_file = target_dir / "calibration_overrides.json"
    if not calib_file.is_file():
        return {}
    try:
        data = json.loads(calib_file.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            return {str(k): v for k, v in data.items() if isinstance(v, dict)}
    except Exception as exc:
        log.warning("Failed to read calibration overrides from %s: %s", calib_file, exc)
    return {}


def save_calibration_overrides(
    material: str,
    overrides: dict[str, Any],
    workdir: Path | None = None,
) -> Path:
    """Save or update calibration overrides for a specific material/preset."""
    target_dir = workdir if workdir is not None else get_workdir()
    target_dir.mkdir(parents=True, exist_ok=True)
    calib_file = target_dir / "calibration_overrides.json"
    current = load_calibration_overrides(target_dir)
    current[material] = {**current.get(material, {}), **overrides}
    calib_file.write_text(json.dumps(current, indent=2, ensure_ascii=False), encoding="utf-8")
    return calib_file


def find_calibration_for_preset(
    preset_name: str,
    overrides_map: dict[str, dict[str, Any]],
) -> dict[str, Any] | None:
    """Find matching calibration overrides for a preset name or filament material."""
    if not overrides_map or not preset_name:
        return None
    # 1. Exact match
    if preset_name in overrides_map:
        return overrides_map[preset_name]
    # 2. Preset name without @... suffix (e.g. "Generic PETG @BBL P2S" -> "Generic PETG")
    base = preset_name.split("@")[0].strip()
    if base in overrides_map:
        return overrides_map[base]
    # 3. Case-insensitive exact / base match
    p_lower = preset_name.lower().strip()
    base_lower = base.lower().strip()
    for k, v in overrides_map.items():
        k_lower = k.lower().strip()
        if k_lower in (p_lower, base_lower):
            return v
    # 4. Partial / material family match
    for k, v in overrides_map.items():
        k_clean = k.lower().strip()
        k_base = k_clean.split("@")[0].strip()
        if k_clean and (k_clean in p_lower or p_lower in k_clean or k_base in base_lower or base_lower in k_base):
            return v
    return None



def _is_preset_compatible_with_machine(preset_data: dict[str, Any], machine: str) -> bool:
    compatible = preset_data.get("compatible_printers")
    if not compatible:
        return True
    if isinstance(compatible, list):
        return machine in compatible
    return False


def resolve_tray_preset(
    slot: str,
    tray: dict[str, Any],
    machine: str,
    manifest: list[dict[str, Any]],
    profiles_dir: Path,
    preferences: dict[str, str],
) -> str:
    filament_id = str(tray.get("filament_id") or "").strip()
    material = str(tray.get("material") or "").strip()

    # Rule a: preference file check
    if filament_id and filament_id in preferences:
        preferred_name = preferences[filament_id]
        pref_row = _find_preset(manifest, preferred_name, "filament")
        if pref_row is not None:
            pref_data = json.loads((profiles_dir / pref_row["file"]).read_text(encoding="utf-8"))
            if _is_preset_compatible_with_machine(pref_data, machine):
                return preferred_name
            log.info(
                "Preference %r for filament_id %r is incompatible with machine %r; ignoring",
                preferred_name,
                filament_id,
                machine,
            )
        else:
            log.info(
                "Preference %r for filament_id %r not found in presets; ignoring",
                preferred_name,
                filament_id,
            )

    # Rule b: candidates by filament_id
    id_candidates: list[str] = []
    if filament_id:
        for row in manifest:
            if row.get("type") == "filament":
                p_data = json.loads((profiles_dir / row["file"]).read_text(encoding="utf-8"))
                if p_data.get("filament_id") == filament_id:
                    if _is_preset_compatible_with_machine(p_data, machine):
                        id_candidates.append(row["name"])

    id_candidates = list(dict.fromkeys(id_candidates))
    if len(id_candidates) == 1:
        return id_candidates[0]
    elif len(id_candidates) > 1:
        cand_list = sorted(id_candidates)
        raise ValueError(
            f"Multiple candidate presets for slot {slot!r} with filament_id {filament_id!r} "
            f"compatible with machine {machine!r}: {cand_list}. "
            f"Pass 'filaments' explicitly or add a preference to $BAMBU_MCP_WORKDIR/filament_preferences.json."
        )

    # Rule b fallback: candidates by filament_type == tray material
    mat_candidates: list[str] = []
    if material:
        for row in manifest:
            if row.get("type") == "filament":
                p_data = json.loads((profiles_dir / row["file"]).read_text(encoding="utf-8"))
                ft = p_data.get("filament_type")
                matches = (material in ft) if isinstance(ft, list) else (material == ft)
                if matches and _is_preset_compatible_with_machine(p_data, machine):
                    mat_candidates.append(row["name"])

    mat_candidates = list(dict.fromkeys(mat_candidates))
    if len(mat_candidates) == 1:
        return mat_candidates[0]
    elif len(mat_candidates) > 1:
        cand_list = sorted(mat_candidates)
        raise ValueError(
            f"Multiple candidate presets for slot {slot!r} matching material {material!r} "
            f"compatible with machine {machine!r}: {cand_list}. "
            f"Pass 'filaments' explicitly or add a preference to $BAMBU_MCP_WORKDIR/filament_preferences.json."
        )

    raise ValueError(
        f"No filament preset found for slot {slot!r} "
        f"(filament_id={filament_id!r}, material={material!r}) "
        f"compatible with machine {machine!r}."
    )


# ---------------------------------------------------------------------------
# MCP server
# ---------------------------------------------------------------------------

log = logging.getLogger("bambu_mcp")


@mcp.tool()
def list_presets(
    type: str | None = None,
    source: str | None = None,
    query: str | None = None,
    limit: int = 50,
    refresh: bool = False,
) -> list[dict]:
    """List available Bambu Studio presets (machine, process, filament).

    Machine names look like "Bambu Lab P2S 0.4 nozzle".
    Process names look like "0.20mm Standard @BBL P2S".
    Filament names look like "Bambu PLA Basic @BBL P2S".

    Args:
        type: Filter by preset type: "machine", "process", or "filament". None = all.
        source: Filter by source: "system" or "user". None = all.
        query: Case-insensitive substring filter on name.
        limit: Maximum number of results to return (default 50).
        refresh: Force re-export of presets (clears in-process cache).

    Returns:
        List of {type, name, source} dicts.
    """
    if type is not None and type not in ("machine", "process", "filament"):
        raise ValueError(f"type must be 'machine', 'process', or 'filament', got {type!r}")
    if source is not None and source not in ("system", "user"):
        raise ValueError(f"source must be 'system' or 'user', got {source!r}")

    _, manifest = _get_presets(refresh=refresh)

    results = []
    query_lower = query.lower() if query else None
    for row in manifest:
        if type and row.get("type") != type:
            continue
        row_source = row.get("source", "system")
        if source and row_source != source:
            continue
        row_name = row.get("name", "")
        if query_lower and query_lower not in row_name.lower():
            continue
        results.append({"type": row["type"], "name": row_name, "source": row_source})
        if len(results) >= limit:
            break

    return results


@mcp.tool()
def get_preset_settings(
    type: str,
    name: str,
    keys: list[str] | None = None,
    query: str | None = None,
) -> dict:
    """Read resolved settings of one preset (inheritance already applied).

    Use it to discover setting keys and current values before passing
    process_overrides to slice_model.

    Args:
        type: "machine", "process", or "filament".
        name: Exact preset name.
        keys: Optional exact keys to return.
        query: Optional case-insensitive substring filter on keys
               (e.g. "infill", "support", "wall").

    Returns:
        {type, name, source, settings: {key: value}}
    """
    if type not in ("machine", "process", "filament"):
        raise ValueError(f"type must be 'machine', 'process', or 'filament', got {type!r}")

    profiles_dir, manifest = _get_presets()
    row = _find_preset(manifest, name, type)
    if row is None:
        close = _close_matches(manifest, name, type)
        hint = f" Close matches: {close}" if close else ""
        raise ValueError(f"No {type} preset named {name!r}.{hint}")

    preset = json.loads((profiles_dir / row["file"]).read_text())
    settings = {k: v for k, v in preset.items() if k not in CREDENTIAL_KEYS}
    if keys:
        unknown = [k for k in keys if k not in settings]
        if unknown:
            raise ValueError(f"Unknown setting keys: {unknown}")
        settings = {k: settings[k] for k in keys}
    if query:
        q = query.lower()
        settings = {k: v for k, v in settings.items() if q in k.lower()}

    return {"type": type, "name": name, "source": row.get("source", "system"), "settings": settings}


def _validate_model_paths(model_paths: list[str]) -> list[Path]:
    """Validate model paths: non-empty list, exists, is_file, allowed extension."""
    if not model_paths:
        raise ValueError("model_paths cannot be empty")

    resolved_model_paths: list[Path] = []
    for mp in model_paths:
        p = Path(mp).resolve()
        if not p.exists():
            raise FileNotFoundError(f"Model file not found: {mp}")
        if not p.is_file():
            raise ValueError(f"Model path is not a regular file: {mp}")
        if p.suffix.lower() not in VALID_MODEL_EXTENSIONS:
            raise ValueError(
                f"Unsupported extension {p.suffix!r} for {mp}. "
                f"Allowed: {sorted(VALID_MODEL_EXTENSIONS)}"
            )
        resolved_model_paths.append(p)
    return resolved_model_paths


def _update_min_max(
    x: float,
    y: float,
    z: float,
    min_x: float,
    max_x: float,
    min_y: float,
    max_y: float,
    min_z: float,
    max_z: float,
) -> tuple[float, float, float, float, float, float]:
    """Update 3D bounding box min/max coordinates."""
    if x < min_x:
        min_x = x
    if x > max_x:
        max_x = x
    if y < min_y:
        min_y = y
    if y > max_y:
        max_y = y
    if z < min_z:
        min_z = z
    if z > max_z:
        max_z = z
    return min_x, max_x, min_y, max_y, min_z, max_z


def _parse_model_geometry(
    path: Path,
    transform: dict[str, Any] | None = None,
) -> tuple[bool, dict[str, float] | None, int | None, str | None]:
    """Parse model file geometry without slicing.

    Returns:
        (supported, size_dict, triangle_count, note)
    """
    ext = path.suffix.lower()
    if ext in (".step", ".stp"):
        return (
            False,
            None,
            None,
            "CAD kernel required (.step and .stp files not supported without slicing engine)",
        )

    min_x = min_y = min_z = float("inf")
    max_x = max_y = max_z = float("-inf")
    tri_count = 0
    has_vertices = False
    note: str | None = None

    scale = float(transform.get("scale", 1.0)) if transform else 1.0
    rx = float(transform.get("rotate_x", 0.0)) if transform else 0.0
    ry = float(transform.get("rotate_y", 0.0)) if transform else 0.0
    rz = float(transform.get("rotate_z", 0.0)) if transform else 0.0
    apply_tf = bool(transform and (scale != 1.0 or rx != 0.0 or ry != 0.0 or rz != 0.0))

    def _add_point(x: float, y: float, z: float) -> None:
        nonlocal min_x, max_x, min_y, max_y, min_z, max_z, has_vertices
        if apply_tf:
            x, y, z = _transform_vertex(x, y, z, scale=scale, rx=rx, ry=ry, rz=rz)
        has_vertices = True
        min_x, max_x, min_y, max_y, min_z, max_z = _update_min_max(
            x, y, z, min_x, max_x, min_y, max_y, min_z, max_z
        )

    if ext == ".stl":
        file_size = path.stat().st_size
        is_binary = False
        if file_size >= 84:
            with path.open("rb") as f:
                f.seek(80)
                n_header = struct.unpack("<I", f.read(4))[0]
            if file_size == 84 + 50 * n_header:
                is_binary = True
                tri_count = n_header
                with path.open("rb") as f:
                    f.seek(84)
                    for _ in range(n_header):
                        data = f.read(50)
                        if len(data) < 50:
                            break
                        v = struct.unpack("<9f", data[12:48])
                        for i in (0, 3, 6):
                            _add_point(v[i], v[i + 1], v[i + 2])

        if not is_binary:
            ascii_tri_count = 0
            with path.open("r", encoding="utf-8", errors="replace") as f:
                for line in f:
                    line_str = line.strip()
                    if not line_str:
                        continue
                    lower_line = line_str.lower()
                    if lower_line.startswith("vertex"):
                        parts = line_str.split()
                        if len(parts) >= 4:
                            try:
                                _add_point(float(parts[1]), float(parts[2]), float(parts[3]))
                            except ValueError:
                                pass
                    elif lower_line.startswith("endfacet"):
                        ascii_tri_count += 1
            tri_count = ascii_tri_count

    elif ext == ".3mf":
        note = "Build transforms beyond simple vertex bounds are not applied; dimensions reflect raw mesh vertices."
        with zipfile.ZipFile(path, "r") as archive:
            model_entries = [
                name
                for name in archive.namelist()
                if (name.startswith("3D/") or name.startswith("/3D/")) and name.endswith(".model")
            ]
            for name in model_entries:
                xml_data = archive.read(name)
                root = ET.fromstring(xml_data)
                for elem in root.iter():
                    tag = elem.tag.split("}")[-1] if "}" in elem.tag else elem.tag
                    if tag == "vertex":
                        attrib = elem.attrib
                        if "x" in attrib and "y" in attrib and "z" in attrib:
                            try:
                                _add_point(float(attrib["x"]), float(attrib["y"]), float(attrib["z"]))
                            except ValueError:
                                pass
                    elif tag == "triangle":
                        tri_count += 1

    elif ext == ".obj":
        with path.open("r", encoding="utf-8", errors="replace") as f:
            for line in f:
                line_str = line.strip()
                if not line_str or line_str.startswith("#"):
                    continue
                parts = line_str.split()
                if parts[0] == "v" and len(parts) >= 4:
                    try:
                        _add_point(float(parts[1]), float(parts[2]), float(parts[3]))
                    except ValueError:
                        pass
                elif parts[0] == "f" and len(parts) >= 4:
                    face_verts = parts[1:]
                    tri_count += max(0, len(face_verts) - 2)

    if not has_vertices:
        size = {"x": 0.0, "y": 0.0, "z": 0.0}
    else:
        dx = max(0.0, max_x - min_x)
        dy = max(0.0, max_y - min_y)
        dz = max(0.0, max_z - min_z)
        size = {"x": round(dx, 4), "y": round(dy, 4), "z": round(dz, 4)}

    return True, size, tri_count, note


@mcp.tool()
def slice_model(
    model_paths: list[str],
    machine: str,
    process: str,
    filaments: list[str] | None = None,
    slots: list[str] | None = None,
    filament_colors: list[str] | None = None,
    bed_type: str | None = None,
    name: str | None = None,
    process_overrides: dict[str, Any] | None = None,
    transform: dict[str, Any] | None = None,
    object_filaments: list[int] | None = None,
    assemble: bool = False,
) -> dict:
    """Slice 3D model files using Bambu Studio CLI for the P2S printer.

    This tool NEVER starts a print. It produces a .3mf archive and G-code files
    in a job directory under BAMBU_MCP_WORKDIR/jobs/.

    Multi-colour printing:
      To slice a multi-colour model consisting of separate parts, provide multiple STL/OBJ
      files in 'model_paths' and specify 'object_filaments' as a 1-based index into 'filaments'
      or 'slots' for each model path (e.g. model_paths=["base.stl", "accent.stl"],
      object_filaments=[1, 2], slots=["A1", "A4"]).
      Set 'assemble=True' to merge the parts into a single object with multiple volumes; each
      part preserves its assigned filament ID.
      Note that the actual physical AMS slot mapping is confirmed by the human operator in
      the official Bambu Studio print dialog after handoff.
      Painted multi-colour 3MF models (using mmu_segmentation) preserve their facet colors
      automatically when sliced directly; the CLI forbids 'object_filaments' on .3mf files.

    Args:
        model_paths: List of model file paths (.stl, .3mf, .obj, .step, .stp).
        machine: Exact machine preset name (e.g. "Bambu Lab P2S 0.4 nozzle").
        process: Exact process preset name (e.g. "0.20mm Standard @BBL P2S").
        filaments: Optional list of filament preset names (one per AMS slot used).
                   Exactly one of 'filaments' or 'slots' must be provided.
        slots: Optional list of AMS slot labels (e.g. ["A1"] or ["A1", "A4"]).
               Automatically resolves presets and colors from AMS trays.
               Exactly one of 'filaments' or 'slots' must be provided.
        filament_colors: Optional list of hex colors ("#RRGGBB") parallel to filaments.
                         Cannot be used when 'slots' is specified.
        bed_type: Optional bed type (default: "Textured PEI Plate" to match user's installed plate).
                  Valid values: Cool Plate, Engineering Plate, High Temp Plate,
                  Textured PEI Plate, Supertack Plate.
        name: Optional base name for the output .3mf (default: "model").
        process_overrides: Optional process setting overrides, e.g.
                  {"sparse_infill_density": "25%", "wall_loops": 3,
                   "enable_support": true, "support_type": "tree(auto)"}.
                  Keys must exist in the process preset; read current values
                  with get_preset_settings. Stored preset is not modified.
        transform: Optional dictionary of model transformations:
                  {"scale": float/int > 0 and <= 10,
                   "rotate_x": degrees in [-360, 360],
                   "rotate_y": degrees in [-360, 360],
                   "rotate_z": degrees in [-360, 360],
                   "orient": bool,
                   "arrange": bool,
                   "copies": int 1..50}
        object_filaments: Optional list of 1-based filament indices parallel to model_paths.
                          Assigns each model file to the corresponding filament in 'filaments'
                          or 'slots'. Defaults to None (all models use filament 1).
                          Only supported for STL/OBJ files.
        assemble: Optional bool (default: False). When True, assembles the input models into
                  a single multi-part object (--assemble). Parts retain their per-file
                  object_filaments assignment. Cannot be combined with transform['copies'] > 1.

    Returns:
        {job_dir, three_mf, gcode_files, predicted_seconds, filament_grams, warnings,
         presets_used, process_overrides, slot_mapping, filament_colors, transform,
         object_filaments, assemble}
    """
    if (filaments is None and slots is None) or (filaments is not None and slots is not None):
        raise ValueError("Exactly one of 'filaments' or 'slots' must be provided")

    if not isinstance(assemble, bool):
        raise ValueError("assemble must be a boolean")

    val_transform = _validate_transform(transform)

    if assemble and val_transform.get("copies", 1) > 1:
        raise ValueError("Cannot combine 'assemble' with transform 'copies' > 1")

    # --- validate model files ---
    resolved_model_paths = _validate_model_paths(model_paths)

    if val_transform.get("copies", 1) > 1 and any(
        p.suffix.lower() == ".3mf" for p in resolved_model_paths
    ):
        raise ValueError(
            "Cannot duplicate .3mf models with 'copies': Bambu Studio CLI only supports cloning STL/OBJ models"
        )

    if object_filaments is not None:
        if not isinstance(object_filaments, list) or any(
            isinstance(x, bool) or not isinstance(x, int) for x in object_filaments
        ):
            raise ValueError("object_filaments must be a list of integers or None")
        if len(object_filaments) != len(resolved_model_paths):
            raise ValueError(
                f"object_filaments length ({len(object_filaments)}) must match model_paths length ({len(resolved_model_paths)})"
            )
        if any(p.suffix.lower() == ".3mf" for p in resolved_model_paths):
            raise ValueError(
                "Cannot specify 'object_filaments' with .3mf models: Bambu Studio CLI only supports per-object filament assignment on STL/OBJ models"
            )

    # --- validate bed type ---
    if bed_type is None:
        bed_type = DEFAULT_BED_TYPE
    elif bed_type not in VALID_BED_TYPES:
        raise ValueError(
            f"Invalid bed_type {bed_type!r}. Valid values: {sorted(VALID_BED_TYPES)}"
        )

    # --- load presets and validate names ---
    profiles_dir, manifest = _get_presets()

    slot_mapping: list[dict[str, Any]] = []
    final_filament_colors: list[str | None] = []
    resolved_filaments: list[str] = []

    if slots is not None:
        if not slots:
            raise ValueError("slots list cannot be empty")
        if filament_colors is not None:
            raise ValueError(
                "filament_colors cannot be used with slots (colors are determined from AMS trays)"
            )

        ams_state = get_ams_state()
        raw_trays = ams_state.get("trays", [])
        tray_by_label = {t["label"]: t for t in raw_trays if t.get("material")}
        available_labels = sorted(tray_by_label.keys())

        preferences = load_filament_preferences()

        for slot in slots:
            if slot not in tray_by_label:
                raise ValueError(
                    f"Slot {slot!r} is not available or empty. Available slots: {available_labels}"
                )
            tray = tray_by_label[slot]
            preset_name = resolve_tray_preset(
                slot=slot,
                tray=tray,
                machine=machine,
                manifest=manifest,
                profiles_dir=profiles_dir,
                preferences=preferences,
            )
            color_val = tray.get("color")
            if color_val:
                color = _validate_hex_color(color_val)
            else:
                color = None

            resolved_filaments.append(preset_name)
            final_filament_colors.append(color)
            slot_mapping.append(
                {
                    "slot": slot,
                    "filament_id": tray.get("filament_id", ""),
                    "preset": preset_name,
                    "color": color,
                }
            )
    else:
        assert filaments is not None
        if not filaments:
            raise ValueError("filaments list cannot be empty")
        resolved_filaments = list(filaments)
        if filament_colors is not None:
            if len(filament_colors) != len(filaments):
                raise ValueError(
                    f"filament_colors length ({len(filament_colors)}) must match filaments length ({len(filaments)})"
                )
            final_filament_colors = [_validate_hex_color(c) for c in filament_colors]
        else:
            final_filament_colors = []

    def resolve_preset(kind: str, preset_name: str) -> Path:
        row = _find_preset(manifest, preset_name, kind)
        if row is None:
            close = _close_matches(manifest, preset_name, kind)
            hint = f" Close matches: {close}" if close else ""
            raise ValueError(f"No {kind} preset named {preset_name!r}.{hint}")
        path = (profiles_dir / row["file"]).resolve()
        if profiles_dir.resolve() not in path.parents:
            raise ValueError(f"Preset path escapes profiles directory: {path}")
        return path

    machine_path = resolve_preset("machine", machine)
    process_path = resolve_preset("process", process)
    filament_paths = [resolve_preset("filament", f) for f in resolved_filaments]

    if object_filaments is not None:
        num_filaments = len(resolved_filaments)
        for fid in object_filaments:
            if fid < 1 or fid > num_filaments:
                raise ValueError(
                    f"object_filaments index {fid} out of range [1, {num_filaments}]"
                )

    # Validate overrides before creating any job files.
    process_json: dict | None = None
    if process_overrides:
        process_json = apply_overrides(json.loads(process_path.read_text()), process_overrides)

    # --- set up job directory ---
    workdir = get_workdir()
    workdir.mkdir(parents=True, exist_ok=True)
    jobs_dir = workdir / "jobs"
    jobs_dir.mkdir(exist_ok=True)
    timestamp = time.strftime("%Y%m%d-%H%M%S")
    short_id = uuid.uuid4().hex[:8]
    job_dir = jobs_dir / f"{timestamp}-{short_id}"
    job_dir.mkdir(parents=True, exist_ok=False)

    if process_json is not None:
        process_path = job_dir / "process.json"
        process_path.write_text(json.dumps(process_json, indent=2))

    raw_name = Path(name or "model").name
    if not raw_name.endswith(".3mf"):
        raw_name += ".3mf"
    three_mf_name = raw_name

    # We need a fresh throwaway datadir for slice (same precaution as export)
    slice_datadir = job_dir / "data"
    slice_datadir.mkdir()
    user_src = get_user_datadir() / "user"
    if user_src.is_dir():
        shutil.copytree(user_src, slice_datadir / "user")

    job_filament_paths: list[Path] = []
    calib_overrides = load_calibration_overrides(workdir)
    applied_calibration: dict[str, Any] = {}
    for i, orig_p in enumerate(filament_paths):
        color = final_filament_colors[i] if i < len(final_filament_colors) else None
        preset_name = resolved_filaments[i]
        calib = find_calibration_for_preset(preset_name, calib_overrides)
        if color or calib:
            job_fil_p = job_dir / f"filament_{i}_{orig_p.name}"
            f_data = json.loads(orig_p.read_text(encoding="utf-8"))
            if color:
                f_data["default_filament_colour"] = [color]
                f_data["filament_colour"] = [color]
            if calib:
                applied_calibration[preset_name] = calib
                for k, v in calib.items():
                    if k in ("filament_flow_ratio", "flow_ratio"):
                        f_data["filament_flow_ratio"] = [str(v)]
                    elif k in ("k_value", "k_factor", "pressure_advance"):
                        f_data["pressure_advance"] = [str(v)]
                        f_data["enable_pressure_advance"] = ["1"]
                    elif k in ("hot_plate_temp", "bed_temperature"):
                        f_data["hot_plate_temp"] = [str(v)]
                        f_data["hot_plate_temp_initial_layer"] = [str(v)]
                        f_data["textured_plate_temp"] = [str(v)]
                        f_data["textured_plate_temp_initial_layer"] = [str(v)]
                    elif k == "nozzle_temperature":
                        f_data["nozzle_temperature"] = [str(v)]
                        f_data["nozzle_temperature_initial_layer"] = [str(v)]
                    elif k == "filament_bridge_speed":
                        f_data["filament_bridge_speed"] = [str(v)]
                        f_data["override_process_overhang_speed"] = ["1"]
                    elif k == "overhang_fan_speed":
                        f_data["overhang_fan_speed"] = [str(int(v))]
                        f_data["enable_overhang_bridge_fan"] = ["1"]
                    else:
                        f_data[k] = [str(v)] if not isinstance(v, list) else [str(x) for x in v]
            job_fil_p.write_text(json.dumps(f_data, indent=2), encoding="utf-8")
            job_filament_paths.append(job_fil_p)
        else:
            job_filament_paths.append(orig_p)

    filaments_arg = ";".join(str(p) for p in job_filament_paths)
    argv = build_slice_argv(
        studio_bin=get_studio_bin(),
        datadir=slice_datadir,
        machine_path=machine_path,
        process_path=process_path,
        filaments_arg=filaments_arg,
        bed_type=bed_type,
        three_mf_name=three_mf_name,
        output_dir=job_dir,
        model_paths=resolved_model_paths,
        transform=val_transform,
        object_filaments=object_filaments,
        assemble=assemble,
    )

    log_file = job_dir / "slice.log"
    with log_file.open("wb") as lf:
        proc = subprocess.run(
            argv,
            stdout=lf,
            stderr=subprocess.STDOUT,
            timeout=600,
            check=False,
        )

    # Clean up the slice datadir (don't leave user data lying around)
    shutil.rmtree(slice_datadir, ignore_errors=True)

    result_path = job_dir / "result.json"
    result_json: dict = {}
    if result_path.exists():
        try:
            result_json = json.loads(result_path.read_text())
        except Exception:
            pass

    slicer_rc = result_json.get("return_code", -1) if result_json else -1
    if proc.returncode != 0 or not result_path.exists() or slicer_rc != 0:
        error_str = result_json.get("error_string", "")
        log_tail = _tail(log_file, 30)
        msg = f"Slice failed (exit {proc.returncode}"
        if slicer_rc != -1:
            msg += f", slicer return_code {slicer_rc}"
        msg += f"): {error_str}\nLog tail:\n{log_tail}\nFull log: {log_file}"
        raise RuntimeError(msg)

    # Persist job metadata for get_slice_result
    models_info = []
    total_bottom_gap_area = 0.0
    gap_min_dz = float("inf")
    gap_max_dz = float("-inf")
    for mp in resolved_model_paths:
        h = hashlib.sha256()
        with mp.open("rb") as f:
            while chunk := f.read(65536):
                h.update(chunk)
        models_info.append({"path": str(mp), "sha256": h.hexdigest()})
        try:
            tris = load_triangles(mp, transform=val_transform)
            an = analyze_mesh(tris)
            bg_area = float(an.get("bottom_gap_area_mm2", 0.0))
            if bg_area > 0:
                total_bottom_gap_area += bg_area
                rng = an.get("bottom_gap_range")
                if rng and len(rng) == 2:
                    gap_min_dz = min(gap_min_dz, rng[0])
                    gap_max_dz = max(gap_max_dz, rng[1])
        except Exception:
            pass

    job_info = {
        "machine": machine,
        "process": process,
        "filaments": resolved_filaments,
        "bed_type": bed_type,
        "three_mf_name": three_mf_name,
        "process_overrides": process_overrides or {},
        "slot_mapping": slot_mapping,
        "filament_colors": final_filament_colors,
        "transform": val_transform,
        "object_filaments": object_filaments,
        "assemble": assemble,
        "models": models_info,
        "calibration_overrides": applied_calibration,
        "bottom_gap_area_mm2": round(total_bottom_gap_area, 2),
        "bottom_gap_range": (
            (round(gap_min_dz, 2), round(gap_max_dz, 2))
            if total_bottom_gap_area > 30.0 and gap_min_dz <= gap_max_dz
            else None
        ),
    }
    (job_dir / "job_info.json").write_text(json.dumps(job_info, indent=2))

    result = _parse_result(
        job_dir,
        result_json,
        three_mf_name,
        machine,
        process,
        resolved_filaments,
        slot_mapping=slot_mapping,
        filament_colors=final_filament_colors,
    )
    result["process_overrides"] = process_overrides or {}
    result["calibration_overrides"] = applied_calibration
    result["transform"] = val_transform
    result["object_filaments"] = object_filaments
    result["assemble"] = assemble
    return result


@mcp.tool()
def check_model(
    model_paths: list[str],
    machine: str = "Bambu Lab P2S 0.4 nozzle",
    transform: dict[str, Any] | None = None,
) -> list[dict]:
    """Inspect 3D model geometry without slicing.

    For each model, extracts bounding-box dimensions (x, y, z in mm), triangle count,
    and checks if it fits within the target machine's printable volume.

    Supported formats:
      - .stl (ASCII and binary)
      - .obj (Wavefront OBJ vertices and faces)
      - .3mf (mesh vertices extracted from 3D/*.model XML; complex build transforms not applied)
      - .step, .stp (reported as supported: false, requires CAD kernel)

    Args:
        model_paths: List of file paths to inspect (.stl, .3mf, .obj, .step, .stp).
        machine: Exact machine preset name (default: "Bambu Lab P2S 0.4 nozzle").
        transform: Optional dictionary of model transformations:
                   {"scale": float/int > 0 and <= 10,
                    "rotate_x": degrees in [-360, 360],
                    "rotate_y": degrees in [-360, 360],
                    "rotate_z": degrees in [-360, 360],
                    "orient": bool,
                    "arrange": bool,
                    "copies": int 1..50}.
                   'scale' and rotation angles transform geometry and update the bounding box.
                   'copies', 'arrange', and 'orient' are plate-level options and do not change
                   per-object size.

    Returns:
        List of dicts per model containing:
          - path: str
          - supported: bool
          - size: {x, y, z} in mm (or None if unsupported)
          - bounding_box: {x, y, z} in mm (or None if unsupported)
          - triangle_count: int (or None if unsupported)
          - fits: bool (or None if unsupported)
          - note: optional explanatory note (e.g. for .step or .3mf limitations)
    """
    val_transform = _validate_transform(transform)
    resolved_paths = _validate_model_paths(model_paths)

    profiles_dir, manifest = _get_presets()
    row = _find_preset(manifest, machine, "machine")
    if row is None:
        close = _close_matches(manifest, machine, "machine")
        hint = f" Close matches: {close}" if close else ""
        raise ValueError(f"No machine preset named {machine!r}.{hint}")

    preset_path = (profiles_dir / row["file"]).resolve()
    preset_data = json.loads(preset_path.read_text(encoding="utf-8"))

    raw_points = preset_data.get("printable_area", [])
    xs: list[float] = []
    ys: list[float] = []
    for pt in raw_points:
        if isinstance(pt, str) and "x" in pt:
            parts = pt.split("x")
            try:
                xs.append(float(parts[0]))
                ys.append(float(parts[1]))
            except ValueError:
                pass

    bed_x = max(xs) - min(xs) if xs else 0.0
    bed_y = max(ys) - min(ys) if ys else 0.0
    try:
        bed_z = float(preset_data.get("printable_height", 0))
    except (ValueError, TypeError):
        bed_z = 0.0

    results: list[dict] = []
    for p in resolved_paths:
        supported, size, tri_count, note = _parse_model_geometry(p, transform=val_transform)
        fits: bool | None = None
        if supported and size is not None:
            dx = size["x"]
            dy = size["y"]
            dz = size["z"]
            if bed_x > 0 and bed_y > 0 and bed_z > 0:
                fits = (
                    (dx <= bed_x and dy <= bed_y) or (dx <= bed_y and dy <= bed_x)
                ) and (dz <= bed_z)
            else:
                fits = False

        results.append(
            {
                "path": str(p),
                "supported": supported,
                "size": size,
                "bounding_box": size,
                "triangle_count": tri_count,
                "fits": fits,
                "note": note,
            }
        )

    return results


@mcp.tool()
def analyze_model(
    model_path: str,
    transform: dict[str, Any] | None = None,
    overhang_angle: float = 45.0,
) -> dict:
    """Perform pre-print printability analysis on a 3D model for Bambu Lab P2S (bed 256x256x256 mm).

    Extracts bounding-box dimensions, triangle count, volume, surface area,
    bed contact area, footprint area, contact ratio, overhang area, overhang ratio,
    aspect ratio, and whether the model fits the bed without slicing.

    Supported formats:
      - .stl (ASCII and binary)
      - .obj (Wavefront OBJ vertices and faces)
      - .3mf (mesh vertices and triangles from 3D/*.model XML)
      - .step, .stp (reported as supported: false, requires CAD kernel)

    Args:
        model_path: Path to the 3D model file (.stl, .3mf, .obj).
        transform: Optional transform dict (scale, rotate_x, rotate_y, rotate_z).
        overhang_angle: Overhang threshold angle from vertical in degrees (default: 45.0).

    Returns:
        Printability analysis dict containing size, triangle_count, volume_mm3,
        surface_area_mm2, bed_contact_area_mm2, footprint_area_mm2, contact_ratio,
        overhang_area_mm2, overhang_ratio, aspect_ratio, fits_bed,
        orientation_candidates (6 axis-aligned orientations sorted by overhang area),
        and best_orientation.
        On unsupported format or parse failure, returns {"supported": False, "error": ...}.
    """
    val_transform = _validate_transform(transform)
    resolved_paths = _validate_model_paths([model_path])
    path = resolved_paths[0]

    try:
        triangles = load_triangles(path, transform=val_transform)
    except ValueError as exc:
        return {"supported": False, "error": str(exc)}

    analysis = analyze_mesh(triangles, overhang_angle=overhang_angle)

    if not val_transform:
        candidates, best = compute_orientation_candidates(
            triangles, overhang_angle=overhang_angle, as_is_analysis=analysis
        )
    else:
        try:
            base_triangles = load_triangles(path)
            candidates, best = compute_orientation_candidates(
                base_triangles, overhang_angle=overhang_angle
            )
        except Exception:
            candidates, best = [], {}

    return {
        "supported": True,
        **analysis,
        "orientation_candidates": candidates,
        "best_orientation": best,
    }


@mcp.tool()
def recommend_settings(
    model_path: str,
    transform: dict[str, Any] | None = None,
    filament_type: str | None = None,
    printer_model: str | None = None,
    bed_temperature: float | int | None = None,
) -> dict:
    """Recommend print process settings for a 3D model on Bambu Lab P2S.

    Analyzes model geometry and recommends Bambu Studio process settings such as
    supports (tree/normal), brim (outer_only/auto_brim), wall loops, and thermal safety.

    Caller instructions:
      - Pass the returned 'process_overrides' dict directly into `slice_model`.
      - When 'ask_human' is True, STOP and ask the user before slicing, presenting
        the reasons listed in 'ask_reasons'.

    Args:
        model_path: Path to the 3D model file (.stl, .3mf, .obj).
        transform: Optional transform dict (scale, rotate_x, rotate_y, rotate_z).
        filament_type: Optional filament type (e.g. 'PLA', 'PETG', 'ABS', 'ASA', 'PC').
        printer_model: Optional printer model (e.g. 'Bambu Lab P2S', 'X1C', 'A1').
        bed_temperature: Optional bed temperature in °C.

    Returns:
        Dict containing 'analysis', 'process_overrides', 'explanations',
        'ask_human', 'ask_reasons', and 'confidence'.
        On unsupported format or parse failure, returns {"supported": False, "error": ...}.
    """
    analysis = analyze_model(model_path, transform=transform)
    if not analysis.get("supported", True) or "error" in analysis:
        return analysis

    rec = recommend(
        analysis,
        filament_type=filament_type,
        printer_model=printer_model,
        bed_temperature=bed_temperature,
    )
    return {"supported": True, "analysis": analysis, **rec}


def _launch_studio(app_path: Path, file_path: Path) -> None:
    """Helper to launch official Bambu Studio via macOS 'open'. Monkeypatchable in tests."""
    subprocess.run(["open", "-a", str(app_path), str(file_path)], check=True, timeout=30)


@mcp.tool()
def handoff_to_official_studio(three_mf_path: str) -> str:
    """Open a sliced .3mf file in the official Bambu Studio app for human review and printing.

    This tool does NOT start a print. The human must check the plate/AMS mapping
    and press Print themselves in the official app.

    Only .3mf files that exist under BAMBU_MCP_WORKDIR are accepted.

    Note: when the 3MF uses user (non-system) presets, Bambu Studio shows a
    "customized parameters" safety prompt listing them; the human confirms with
    OK. A "newer 3mf version" notice appears only if the official app is older
    than the slicer CLI build (02.08.04.57).

    Args:
        three_mf_path: Absolute path to the .3mf file to open.

    Returns:
        Confirmation message reminding the human to press Print themselves.
    """
    path = Path(three_mf_path).resolve()

    if path.suffix.lower() != ".3mf":
        raise ValueError(f"Only .3mf files are accepted, got {path.suffix!r}")
    if not path.exists():
        raise FileNotFoundError(f"File not found: {path}")
    if not path.is_file():
        raise ValueError(f"Not a regular file: {path}")

    workdir_resolved = get_workdir().resolve()
    if workdir_resolved not in path.parents:
        raise ValueError(
            f"File {path} is not under BAMBU_MCP_WORKDIR ({workdir_resolved}). "
            "Only files produced by slice_model may be handed off."
        )

    official_app = get_official_app()
    _launch_studio(official_app, path)

    return (
        f"Opened {path.name} in Bambu Studio ({official_app.name}).\n\n"
        "⚠️  IMPORTANT — the agent does not print for you:\n"
        "  1. Check the plate and AMS filament mapping in Bambu Studio.\n"
        "  2. Press the Print button yourself when ready.\n\n"
        "Note: if the file uses your own (user) presets, Bambu Studio asks to confirm "
        "'customized parameters' — press OK if you recognise them. "
        "Verify the presets before printing."
    )


def _validate_job_dir(job_dir: str | Path) -> Path:
    """Validate that job_dir is an existing directory under BAMBU_MCP_WORKDIR/jobs.

    Returns:
        Resolved Path to the job directory.

    Raises:
        ValueError: if job_dir is not under jobs/.
        FileNotFoundError: if job_dir does not exist or is not a directory.
    """
    path = Path(job_dir).resolve()
    jobs_dir = (get_workdir() / "jobs").resolve()

    if jobs_dir not in path.parents:
        raise ValueError(
            f"job_dir {path} is not under {jobs_dir}. "
            "Only job directories created by slice_model are accepted."
        )

    if not path.is_dir():
        raise FileNotFoundError(f"job_dir not found: {path}")

    return path


@mcp.tool()
def get_slice_result(job_dir: str) -> dict:
    """Re-read the result.json summary for a previous slice job.

    Args:
        job_dir: Path to a job directory previously returned by slice_model.
                 Must be under BAMBU_MCP_WORKDIR/jobs/.

    Returns:
        Parsed slice result summary.
    """
    path = _validate_job_dir(job_dir)

    result_path = path / "result.json"
    if not result_path.exists():
        raise FileNotFoundError(f"result.json not found in {path}")

    result_json = json.loads(result_path.read_text())

    job_info_path = path / "job_info.json"
    machine, process, filaments = None, None, None
    overrides: dict = {}
    three_mf_name = "unknown.3mf"
    slot_mapping: list[dict] = []
    filament_colors: list[str] = []
    transform: dict = {}
    object_filaments: list[int] | None = None
    assemble: bool = False
    if job_info_path.exists():
        try:
            info = json.loads(job_info_path.read_text())
            machine = info.get("machine")
            process = info.get("process")
            filaments = info.get("filaments")
            overrides = info.get("process_overrides", {})
            three_mf_name = info.get("three_mf_name", three_mf_name)
            slot_mapping = info.get("slot_mapping", [])
            filament_colors = info.get("filament_colors", [])
            transform = info.get("transform", {})
            object_filaments = info.get("object_filaments")
            assemble = info.get("assemble", False)
        except Exception:
            pass

    if three_mf_name == "unknown.3mf":
        three_mf_files = list(path.glob("*.3mf"))
        if three_mf_files:
            three_mf_name = three_mf_files[0].name

    result = _parse_result(
        path,
        result_json,
        three_mf_name,
        machine,
        process,
        filaments,
        slot_mapping=slot_mapping,
        filament_colors=filament_colors,
    )
    result["process_overrides"] = overrides or {}
    result["transform"] = transform or {}
    result["object_filaments"] = object_filaments
    result["assemble"] = assemble
    return result


PREVIEW_ENTRY_PATTERN = re.compile(
    r"^Metadata/(?:plate_\d+\.png|top_\d+\.png|plate_\d+_small\.png)$"
)

PREVIEW_VIEW_TEMPLATES: dict[str, str] = {
    "plate": "Metadata/plate_{plate}.png",
    "top": "Metadata/top_{plate}.png",
    "small": "Metadata/plate_{plate}_small.png",
}


def validate_preview_entry_name(entry_name: str) -> None:
    """Validate that entry_name matches allowed preview image patterns."""
    if not isinstance(entry_name, str) or not PREVIEW_ENTRY_PATTERN.match(entry_name):
        raise ValueError(
            f"Invalid preview entry name: {entry_name!r}. "
            "Only Metadata/plate_{n}.png, Metadata/top_{n}.png, and "
            "Metadata/plate_{n}_small.png entries are accepted."
        )


@mcp.tool()
def get_plate_preview(job_dir: str, plate: int = 1, view: str = "plate") -> Image:
    """Return a plate preview PNG image embedded in a slice job's .3mf archive.

    Args:
        job_dir: Path to a job directory previously returned by slice_model.
                 Must be under BAMBU_MCP_WORKDIR/jobs/.
        plate: 1-based plate index (default: 1).
        view: Preview perspective: "plate" (full preview), "top" (top-down view),
              or "small" (thumbnail). Default: "plate".

    Returns:
        Image content with PNG image data.
    """
    path = _validate_job_dir(job_dir)

    if not isinstance(plate, int) or plate < 1:
        raise ValueError(f"Plate must be a positive integer >= 1, got {plate!r}")

    if view not in PREVIEW_VIEW_TEMPLATES:
        raise ValueError(
            f"Invalid view {view!r}. Valid views: {sorted(PREVIEW_VIEW_TEMPLATES.keys())}"
        )

    expected_entry = PREVIEW_VIEW_TEMPLATES[view].format(plate=plate)
    validate_preview_entry_name(expected_entry)

    # Locate .3mf file via job_info.json or single *.3mf fallback
    job_info_path = path / "job_info.json"
    three_mf_name: str | None = None
    if job_info_path.is_file():
        try:
            info = json.loads(job_info_path.read_text(encoding="utf-8"))
            three_mf_name = info.get("three_mf_name")
        except Exception:
            pass

    three_mf_path: Path | None = None
    if three_mf_name and (path / three_mf_name).is_file():
        three_mf_path = path / three_mf_name
    else:
        three_mfs = list(path.glob("*.3mf"))
        if len(three_mfs) == 1:
            three_mf_path = three_mfs[0]
        elif len(three_mfs) == 0:
            raise FileNotFoundError(f"No .3mf file found in {path}")
        else:
            raise ValueError(
                f"Multiple .3mf files found in {path} and none matched job_info.json: "
                f"{[f.name for f in three_mfs]}"
            )

    try:
        with zipfile.ZipFile(three_mf_path, "r") as archive:
            namelist = set(archive.namelist())
            if expected_entry not in namelist:
                raise FileNotFoundError(
                    f"Preview image {expected_entry!r} not found in {three_mf_path.name} "
                    f"(plate={plate}, view={view!r})"
                )
            png_bytes = archive.read(expected_entry)
    except zipfile.BadZipFile as exc:
        raise ValueError(f"Corrupted or invalid .3mf archive: {three_mf_path}") from exc

    if not png_bytes.startswith(b"\x89PNG\r\n\x1a\n"):
        raise ValueError(
            f"Preview entry {expected_entry!r} in {three_mf_path.name} is not a valid PNG image"
        )

    return Image(data=png_bytes, format="png")


@mcp.tool()
def get_gcode_preview(job_dir: str, plate: int = 1) -> list:
    """Render sliced toolpaths with highlighted supports from job's G-code.

    Use this before start_print to check where supports go; red = support,
    blue = brim, grey = model. The sixth panel displays a top-down view of
    supports coloured by height with a first-layer model outline in grey.

    Args:
        job_dir: Path to a job directory previously returned by slice_model.
                 Must be under BAMBU_MCP_WORKDIR/jobs/.
        plate: 1-based plate index (default: 1).

    Returns:
        A list containing an Image (PNG preview) and a dictionary of preview
        statistics: segments count, support ratio, max Z, and support max Z.
    """
    path = _validate_job_dir(job_dir)

    if not isinstance(plate, int) or plate < 1:
        raise ValueError(f"Plate must be a positive integer >= 1, got {plate!r}")

    gcode_path = path / f"plate_{plate}.gcode"
    if not gcode_path.is_file():
        raise FileNotFoundError(f"G-code file not found: {gcode_path}")

    png_bytes, stats = generate_gcode_preview(gcode_path)
    return [Image(data=png_bytes, format="png"), stats]


@mcp.tool()
def preflight_check(job_dir: str, plate: int = 1) -> dict:
    """Run pre-print sanity checks on a sliced job.

    Performs automated preflight verification:
      - support_ratio: WARN if support mass exceeds 50% of model mass.
      - slicer_warnings: WARN if result.json or slice.log mentions unsupported overhangs or warnings.
      - supports_on_model: WARN if supports rest on top of model surfaces (causing surface marks).
      - non_flat_bottom: WARN if significant bottom surface gap is detected (> 30 mm² hanging 0.05–1.0 mm above bed).
      - settings_summary: INFO summary of slice parameters (bed type, temps, support settings).
      - manual_checklist: operator reminders (dry filament, clean bed, cool plate before removal).

    Args:
        job_dir: Path to a job directory previously returned by slice_model (must be under BAMBU_MCP_WORKDIR/jobs/).
        plate: 1-based plate number (default: 1).

    Returns:
        Dict with status ("PASS" or "WARN"), list of checks [{id, status, detail}],
        and manual_checklist.
    """
    path = _validate_job_dir(job_dir)
    if not isinstance(plate, int) or plate < 1:
        raise ValueError(f"Plate must be a positive integer >= 1, got {plate!r}")
    return run_preflight_check(path, plate=plate)


JOB_DIR_PATTERN = re.compile(r"^(\d{8})-(\d{6})-([0-9a-fA-F]{8})$")


def _parse_job_dir_datetime(name: str, fallback_mtime: float) -> tuple[bool, datetime | None]:
    match = JOB_DIR_PATTERN.match(name)
    if not match:
        return False, None
    date_str, time_str, _ = match.groups()
    try:
        dt = datetime.strptime(f"{date_str}-{time_str}", "%Y%m%d-%H%M%S")
    except ValueError:
        try:
            dt = datetime.fromtimestamp(fallback_mtime)
        except (OSError, OverflowError, ValueError):
            return False, None
    return True, dt


def _calculate_dir_size(path: Path) -> int:
    """Calculate total size of regular files under directory in bytes."""
    total = 0
    try:
        for root, _, files in os.walk(path):
            for f in files:
                fp = Path(root) / f
                try:
                    if not fp.is_symlink():
                        total += fp.stat().st_size
                except OSError:
                    pass
    except OSError:
        pass
    return total


@mcp.tool()
def cleanup_jobs(
    older_than_days: int = 30,
    keep_last: int = 20,
    dry_run: bool = True,
) -> dict[str, Any]:
    """Delete old slice job directories under BAMBU_MCP_WORKDIR/jobs/ to reclaim disk space.

    Args:
        older_than_days: Minimum age in days for a job directory to be considered for deletion.
                         Age is determined from the dir-name timestamp (fallback mtime).
        keep_last: Number of most recent matching jobs to always preserve, regardless of age.
        dry_run: If True (default), returns what would be deleted without deleting anything.
                 If False, permanently deletes matching job directories.

    Rules:
        - Never deletes the `keep_last` most recent jobs.
        - Only deletes directories under BAMBU_MCP_WORKDIR/jobs/ whose names match
          the job directory pattern (YYYYMMDD-HHMMSS-<8 hex>) and that resolve inside the jobs dir.
        - Symlinks and non-matching entries are skipped.

    Note that catalog slice history for deleted jobs disappears.

    Returns:
        {
            "would_delete" | "deleted": list of job directory names,
            "kept": total count of preserved matching jobs,
            "freed_bytes": total bytes deleted or that would be freed,
        }
    """
    if older_than_days < 0:
        raise ValueError(f"older_than_days must be non-negative, got {older_than_days}")
    if keep_last < 0:
        raise ValueError(f"keep_last must be non-negative, got {keep_last}")

    workdir = get_workdir()
    jobs_dir = (workdir / "jobs").resolve()
    result_key = "would_delete" if dry_run else "deleted"

    if not jobs_dir.is_dir():
        return {result_key: [], "kept": 0, "freed_bytes": 0}

    candidates: list[tuple[datetime, str, Path]] = []
    for entry in jobs_dir.iterdir():
        if entry.is_symlink():
            continue
        if not entry.is_dir():
            continue
        try:
            resolved = entry.resolve()
        except OSError:
            continue
        if resolved.parent != jobs_dir or jobs_dir not in resolved.parents:
            continue

        try:
            fallback_mtime = entry.stat().st_mtime
        except OSError:
            fallback_mtime = 0.0

        is_match, dt = _parse_job_dir_datetime(entry.name, fallback_mtime)
        if not is_match or dt is None:
            continue

        candidates.append((dt, entry.name, entry))

    # Sort descending: newest jobs first
    candidates.sort(key=lambda item: (item[0], item[1]), reverse=True)

    # Protect keep_last most recent jobs
    protected_count = min(keep_last, len(candidates))
    eligible_for_deletion = candidates[protected_count:]

    now = datetime.now()
    to_delete: list[Path] = []
    for dt, _, job_path in eligible_for_deletion:
        age_seconds = (now - dt).total_seconds()
        if age_seconds >= older_than_days * 86400.0:
            to_delete.append(job_path)

    deleted_names = sorted(p.name for p in to_delete)
    freed_bytes = sum(_calculate_dir_size(p) for p in to_delete)

    if not dry_run:
        for p in to_delete:
            shutil.rmtree(p, ignore_errors=True)

    kept_count = len(candidates) - len(to_delete)

    return {
        result_key: deleted_names,
        "kept": kept_count,
        "freed_bytes": freed_bytes,
    }


class PrinterNotConfiguredError(ValueError):
    """Required printer settings are missing."""


def _require_printer_settings(home_dir: Path | str | None = None) -> PrinterSettings:
    """Resolve printer connection settings, raising ValueError if required fields are missing."""
    settings = resolve_printer_settings(home_dir=home_dir)
    missing = settings.missing()
    if missing:
        missing_items = []
        if not settings.ip:
            missing_items.append("ip (set BAMBU_IP env var or 'printer_ip' in config.json, or BAMBU_MAC env var or 'printer_mac')")
        if not settings.serial:
            missing_items.append("serial (set BAMBU_SERIAL env var or 'serial' in config.json)")
        if not settings.access_code:
            missing_items.append("access_code (set BAMBU_ACCESS_CODE env var or 'access_code' in .secrets.json)")
        raise PrinterNotConfiguredError(
            f"Printer not configured: missing {', '.join(missing_items)}. "
            "Set the missing connection settings via environment variables (BAMBU_IP or BAMBU_MAC, BAMBU_SERIAL, BAMBU_ACCESS_CODE) "
            "or in config.json / .secrets.json under $BAMBU_STUDIO_AI_HOME or ~/.bambu-studio-ai."
        )
    return settings


def _fetch_printer_report(timeout: float = 20) -> dict[str, Any]:
    """Connect to the printer, wait for one full MQTT report, and return its print section.

    Handles settings resolution, missing-setting validation, timeout clamping (1-60s),
    and sanitizes secrets in exceptions.
    """
    try:
        timeout_val = float(timeout)
    except (ValueError, TypeError):
        timeout_val = 20.0
    clamped_timeout = max(1.0, min(60.0, timeout_val))

    settings = _require_printer_settings()

    try:
        report = read_report(settings, timeout=clamped_timeout)
    except PrinterAuthError as exc:
        masked_s = mask_serial(settings.serial)
        msg = (
            f"Printer authentication failed for {masked_s} at {settings.ip}: "
            "access code or serial rejected. Check the access code on the printer screen (Settings → Network)."
        )
        raise PrinterAuthError(_sanitize_text(msg, settings)) from None
    except PrinterConnectionError as exc:
        masked_s = mask_serial(settings.serial)
        cleaned_exc = _sanitize_text(str(exc), settings)
        msg = f"Printer at {settings.ip} ({masked_s}) is unreachable within {clamped_timeout:.0f}s: {cleaned_exc}"
        if isinstance(exc, PrinterUnreachableError):  # the probe has its own, shorter timeout
            msg = f"Printer at {settings.ip} ({masked_s}) is unreachable: {cleaned_exc}"
        raise type(exc)(_sanitize_text(msg, settings)) from None
    except Exception as exc:
        cleaned_exc = _sanitize_text(str(exc), settings)
        raise RuntimeError(f"Failed to read printer report: {cleaned_exc}") from None

    if isinstance(report, dict) and isinstance(report.get("print"), dict):
        return report["print"]
    return report if isinstance(report, dict) else {}


def _format_trays_data(trays: Iterable[Tray]) -> list[dict[str, Any]]:
    return [
        {
            "label": tray_label(t),
            "unit": t.unit,
            "slot": t.slot,
            "material": t.material,
            "name": t.name,
            "color": t.color,
            "remaining_pct": t.remaining_pct,
            "active": t.active,
            "filament_id": t.filament_id,
            "k": t.k,
            "n": t.n,
            "cali_idx": t.cali_idx,
        }
        for t in trays
    ]


@mcp.tool()
def get_ams_state(timeout: float = 20) -> dict:
    """Read loaded AMS filament slots and external spool from the printer over local MQTT.

    Args:
        timeout: Maximum seconds to wait for status report (clamped to 1-60s, default 20).

    Returns:
        dict with:
          - observed_at: UTC ISO timestamp
          - trays: list of dicts with label, unit, slot, material, name, color, remaining_pct, active, filament_id, k, n, cali_idx
    """
    print_section = _fetch_printer_report(timeout=timeout)
    return {
        "observed_at": datetime.now(timezone.utc).isoformat(),
        "trays": _format_trays_data(parse_trays(print_section)),
    }


@mcp.tool()
def get_printer_status(timeout: float = 20) -> dict:
    """Read current printer status, temperatures, progress, and AMS trays over local MQTT.

    Args:
        timeout: Maximum seconds to wait for status report (clamped to 1-60s, default 20).

    Returns:
        dict with:
          - observed_at: UTC ISO timestamp
          - state: gcode_state string (e.g. IDLE, RUNNING, PAUSE) or null
          - progress_pct: progress percentage (0-100) or null
          - layer: dict with current and total layer counts or nulls
          - remaining_minutes: estimated remaining time in minutes or null
          - job_name: print subtask_name / gcode_file or null
          - temperatures: dict with nozzle, nozzle_target, bed, bed_target, chamber temps or nulls
          - chamber_light: chamber light mode ('on', 'off', 'flashing') or null
          - errors: list of print error code and HMS codes formatted as strings
          - ams_trays: list of loaded AMS trays and external spool (same structure as get_ams_state)
    """
    print_section = _fetch_printer_report(timeout=timeout)
    status = parse_status(print_section)

    def _render_error_code(code: str) -> str:
        meaning = ERROR_CODE_MEANINGS.get(code)
        if meaning:
            return f"{code} ({meaning})"
        return code

    errors: list[str] = []
    if status.print_error:
        errors.append(_render_error_code(status.print_error))
    for hms_code in status.hms:
        errors.append(_render_error_code(hms_code))

    return {
        "observed_at": datetime.now(timezone.utc).isoformat(),
        "state": status.state,
        "progress_pct": status.progress_pct,
        "layer": {
            "current": status.layer,
            "total": status.total_layers,
        },
        "remaining_minutes": status.remaining_min,
        "job_name": status.file,
        "temperatures": {
            "nozzle": status.nozzle_temp,
            "nozzle_target": status.nozzle_target,
            "bed": status.bed_temp,
            "bed_target": status.bed_target,
            "chamber": status.chamber_temp,
        },
        "chamber_light": status.light,
        "errors": errors,
        "ams_trays": _format_trays_data(status.trays),
    }


def _cleanup_camera_frames(camera_dir: Path, keep_last: int = 20) -> None:
    """Keep only the latest keep_last files in camera_dir, deleting older ones."""
    if not camera_dir.is_dir():
        return
    try:
        files = [f for f in camera_dir.iterdir() if f.is_file() and not f.is_symlink()]
        files.sort(key=lambda p: (p.stat().st_mtime, p.name), reverse=True)
        for old_file in files[keep_last:]:
            try:
                old_file.unlink()
            except OSError:
                pass
    except OSError:
        pass


@mcp.tool()
def get_ai_detectors(timeout: float = 20) -> dict:
    """Read current configuration of printer AI detectors (xcam).

    Read-only, operates without the command safety switch. Returns each detector
    {enabled, sensitivity?} decoded from xcam and cfg bitfield, plus raw xcam.

    Args:
        timeout: Timeout in seconds for reading printer report (1-60s).
    """
    print_section = _fetch_printer_report(timeout=timeout)
    xcam = print_section.get("xcam")
    if not isinstance(xcam, dict) and isinstance(print_section.get("print"), dict):
        xcam = print_section["print"].get("xcam")
    return parse_ai_detectors(xcam)


@mcp.tool()
def get_camera_frame(width: int | None = 960, timeout: float = 20) -> Image:
    """Capture a live camera frame from the Bambu Lab P2S chamber camera.

    Read-only, sends nothing to the printer.
    Requires 'LAN Only Liveview' to be enabled on the printer screen.
    Note: The chamber camera sees the whole bed well but sees the nozzle tip
    only when the toolhead is in the front half of the build chamber.

    Args:
        width: Optional output image width in pixels (160..1920, default: 960).
               Height scales proportionally preserving aspect ratio.
        timeout: Maximum seconds to wait for frame capture (clamped to 1-60s, default: 20).

    Returns:
        Image content pointing to the captured JPEG frame.
    """
    try:
        timeout_val = float(timeout)
    except (ValueError, TypeError):
        timeout_val = 20.0
    clamped_timeout = max(1.0, min(60.0, timeout_val))

    settings = _require_printer_settings()

    camera_dir = get_workdir() / "camera"
    camera_dir.mkdir(parents=True, exist_ok=True)

    ts = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S_%f")
    frame_path = camera_dir / f"frame_{ts}_{uuid.uuid4().hex[:8]}.jpg"

    grab_frame(settings, frame_path, timeout=clamped_timeout, width=width)
    _cleanup_camera_frames(camera_dir, keep_last=20)

    return Image(path=frame_path)


@mcp.tool()
def get_print_feedback(limit: int = 20) -> list[dict]:
    """Read recent post-print feedback, most recent last."""
    from .supervisor.journal import Journal

    entries = [e for e in Journal(get_workdir() / "supervisor").read_events(limit=0)
               if e.get("kind") == "print_feedback"]
    return entries[-limit:] if limit > 0 else []


def _journal_own_command(command: str, data: dict | None = None) -> None:
    from .supervisor.journal import Journal

    Journal(get_workdir() / "supervisor").record_event(
        kind="own_command", data={**(data or {}), "command": command, "source": "mcp"}
    )


@mcp.tool()
def supervisor_status() -> dict:
    """Describe the local supervisor journal and its freshness."""
    from .supervisor.journal import Journal

    journal = Journal(get_workdir() / "supervisor")
    events = journal.read_events(limit=0)
    last = events[-1] if events else {}
    ts = last.get("ts")
    age = None
    if ts:
        try:
            parsed = datetime.fromisoformat(ts)
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=timezone.utc)
            age = max(0.0, (datetime.now(timezone.utc) - parsed).total_seconds())
        except (ValueError, TypeError):
            pass
    result = {"journal_path": str(journal.events_path.resolve()), "journal_exists": journal.events_path.is_file(),
              "events_total": len(events), "last_event_ts": ts, "last_event_age_seconds": age,
              "last_event_kind": last.get("kind"), "daemon_running": None}
    if age is not None and age > 86400:
        result["note"] = "journal is stale; the daemon may run on another machine"
    return result


@mcp.tool()
def get_supervisor_events(limit: int = 50, min_severity: str = "info") -> list[dict]:
    """Read recent events from the supervisor journal.

    Args:
        limit: Maximum number of events to return (default 50).
        min_severity: Minimum severity filter: "info", "warn", or "alarm" (default "info").

    Returns:
        List of event dictionaries matching the severity threshold, most recent last.
    """
    from .supervisor.journal import Journal  # noqa: PLC0415

    journal = Journal(get_workdir() / "supervisor")
    return journal.read_events(limit=limit, min_severity=min_severity)


# ---------------------------------------------------------------------------
# Helper utilities (importable for unit tests)
# ---------------------------------------------------------------------------


def build_slice_argv(
    *,
    studio_bin: Path,
    datadir: Path | None,
    machine_path: Path,
    process_path: Path,
    filaments_arg: str,
    bed_type: str | None,
    three_mf_name: str,
    output_dir: Path,
    model_paths: list[Path],
    transform: dict[str, Any] | None = None,
    object_filaments: list[int] | None = None,
    assemble: bool = False,
) -> list[str]:
    """Build the argv list for a slice subprocess call.

    Never uses shell=True; no arbitrary extra args accepted.
    """
    argv: list[str] = [
        str(studio_bin),
        "--datadir",
        str(datadir) if datadir else "__DATADIR__",
        "--load-settings",
        f"{machine_path};{process_path}",
        "--load-filaments",
        filaments_arg,
    ]
    if bed_type:
        argv += ["--curr-bed-type", bed_type]
    valid_transform = _validate_transform(transform) if transform else {}
    if any(k in valid_transform for k in ("scale", "rotate_x", "rotate_y")):
        argv += ["--ensure-on-bed"]
    argv += [
        "--slice", "0",
        "--export-3mf", three_mf_name,
        "--outputdir", str(output_dir),
    ]
    if valid_transform:
        if "scale" in valid_transform:
            argv += ["--scale", str(valid_transform["scale"])]
        if "rotate_x" in valid_transform:
            argv += ["--rotate-x", str(valid_transform["rotate_x"])]
        if "rotate_y" in valid_transform:
            argv += ["--rotate-y", str(valid_transform["rotate_y"])]
        if "rotate_z" in valid_transform:
            argv += ["--rotate", str(valid_transform["rotate_z"])]
        if "orient" in valid_transform:
            argv += ["--orient", "1" if valid_transform["orient"] else "0"]
        if "arrange" in valid_transform:
            argv += ["--arrange", "1" if valid_transform["arrange"] else "0"]
        if "copies" in valid_transform:
            copies_val = valid_transform["copies"]
            count = len(model_paths) if model_paths else 1
            argv += ["--clone-objects", ",".join([str(copies_val)] * count)]
            if valid_transform.get("arrange") is None and copies_val > 1:
                argv += ["--arrange", "1"]
    if assemble:
        argv += ["--assemble"]
    if object_filaments:
        argv += ["--load-filament-ids", ",".join(str(i) for i in object_filaments)]
    argv += [str(mp) for mp in model_paths]
    return argv


def _parse_result(
    job_dir: Path,
    result_json: dict,
    three_mf_name: str,
    machine: str | None,
    process: str | None,
    filaments: list[str] | None,
    slot_mapping: list[dict[str, Any]] | None = None,
    filament_colors: list[str | None] | None = None,
) -> dict:
    plates = result_json.get("sliced_plates", [])
    predicted_seconds = sum(p.get("total_predication", 0) for p in plates)
    filament_grams = sum(
        item.get("total_used_g", 0)
        for p in plates
        for item in p.get("filaments", [])
    )
    warnings: list[str] = []
    for p in plates:
        if "warnings" in p and isinstance(p["warnings"], list):
            warnings.extend(p["warnings"])
        if p.get("warning_message"):
            warnings.append(p["warning_message"])

    gcode_files = sorted(str(f) for f in job_dir.glob("plate_*.gcode"))
    three_mf_path = job_dir / three_mf_name

    return {
        "job_dir": str(job_dir),
        "three_mf": str(three_mf_path) if three_mf_path.exists() else None,
        "gcode_files": gcode_files,
        "predicted_seconds": predicted_seconds,
        "filament_grams": filament_grams,
        "warnings": warnings,
        "presets_used": {
            "machine": machine,
            "process": process,
            "filaments": filaments,
        },
        "slot_mapping": slot_mapping if slot_mapping is not None else [],
        "filament_colors": filament_colors if filament_colors is not None else [],
    }


@mcp.tool()
def catalog_add(
    paths: list[str] | None = None,
    folder: str | None = None,
    recursive: bool = True,
    tags: list[str] | None = None,
    source: str | None = None,
    license: str | None = None,
) -> dict:
    """Index supported 3D model files into the local catalog.

    Exactly one of paths or folder must be provided.
    Models with matching file content hash are deduplicated by merging paths and unioning tags.
    Caps files at 2000 per call. Hidden directories and BAMBU_MCP_WORKDIR are skipped.

    Args:
        paths: Explicit list of file paths to index.
        folder: Root directory to scan for model files.
        recursive: Whether to scan subdirectories when folder is specified (default: True).
        tags: Optional tags to assign to added/updated models.
        source: Optional source identifier (e.g. MakerWorld URL, Printables URL, designer name).
        license: Optional license designation.

    Returns:
        Dict with 'added' (list of IDs), 'updated' (list of IDs), and 'skipped' (list of {path, reason}).
    """
    return catalog.catalog_add(
        paths=paths,
        folder=folder,
        recursive=recursive,
        tags=tags,
        source=source,
        license=license,
    )


@mcp.tool()
def catalog_search(
    query: str | None = None,
    tags: list[str] | None = None,
    limit: int = 20,
) -> list[dict]:
    """Search local model catalog by substring query and required tags.

    Args:
        query: Case-insensitive substring search matching name, notes, source, or file paths.
        tags: List of tags where all specified tags must be present on the model.
        limit: Maximum number of search results to return (default: 20).

    Returns:
        List of matching model entries, each including available_paths and missing flag.
    """
    return catalog.catalog_search(query=query, tags=tags, limit=limit)


@mcp.tool()
def catalog_get(id: str) -> dict:
    """Retrieve full catalog model entry and its slice history.

    Args:
        id: First 12 hex characters of the model content SHA256.

    Returns:
        Catalog entry dict including available_paths, missing flag, and slice_history.
    """
    return catalog.catalog_get(id=id)


@mcp.tool()
def catalog_update(
    id: str,
    name: str | None = None,
    tags: list[str] | None = None,
    add_tags: list[str] | None = None,
    remove_tags: list[str] | None = None,
    notes: str | None = None,
    source: str | None = None,
    license: str | None = None,
) -> dict:
    """Update metadata for an existing catalog model.

    Args:
        id: Model ID in the catalog.
        name: New human-readable name for the model.
        tags: Replace all tags with this list.
        add_tags: Add tags to existing tags.
        remove_tags: Remove tags from existing tags.
        notes: Update freeform notes.
        source: Update source reference / URL.
        license: Update license string.

    Returns:
        Updated catalog entry dict.
    """
    return catalog.catalog_update(
        id=id,
        name=name,
        tags=tags,
        add_tags=add_tags,
        remove_tags=remove_tags,
        notes=notes,
        source=source,
        license=license,
    )


@mcp.tool()
def catalog_remove(id: str) -> dict:
    """Remove a model entry from the catalog.

    Removes only the catalog entry, never files on disk.

    Args:
        id: Model ID in the catalog.

    Returns:
        Dict indicating removal confirmation.
    """
    return catalog.catalog_remove(id=id)


@mcp.tool()
def search_models(
    query: str,
    source: str | None = None,
    limit: int = 10,
    sort: str | None = None,
) -> dict:
    """Search MakerWorld and Printables for ready-made 3D models (metadata only).

    Nothing is downloaded: searches public APIs for matching models and returns
    metadata so an agent can show options to the user with licence and link.
    After the user downloads a file, they can use `catalog_add` to index it with
    `source=<url>` and `license=<licence>`.

    Args:
        query: Search keywords (e.g. "cable clip", "phone stand").
        source: Site to search ('makerworld', 'printables') or None to search all sites.
        limit: Maximum number of models to return (default 10, clamped to MAX_LIMIT).
        sort: Ranking criteria: 'downloads', 'likes', 'newest', or 'relevance' (default: 'downloads').

    Returns:
        Dict with keys:
          - query: The search query string.
          - results: List of model metadata dicts (site, id, title, url, author, license,
            likes, downloads, prints, published, thumbnail).
          - errors: List of site failure dicts ({site, message}) if any site failed.

    Raises:
        ValueError: Invalid search parameters (empty query, invalid source, or invalid sort).
        RuntimeError: If all searched sites failed to answer.
    """
    if source is not None:
        source_key = source.lower() if isinstance(source, str) else source
        if source_key not in SITE_NAMES:
            raise ValueError(
                f"Invalid source {source!r}. Must be one of {list(SITE_NAMES.keys())} or None"
            )
        sites = (source_key,)
    else:
        sites = SITES

    if sort is None:
        resolved_sort = "downloads"
    else:
        sort_key = sort.lower() if isinstance(sort, str) else sort
        if sort_key not in SORT_KEYS:
            raise ValueError(
                f"Invalid sort {sort!r}. Must be one of {list(SORT_KEYS)}"
            )
        resolved_sort = sort_key

    clamped_limit = max(1, min(limit, MAX_LIMIT))

    report = search(
        query=query,
        sites=sites,
        limit=clamped_limit,
        sort=resolved_sort,
    )

    if report.all_failed:
        reasons = "; ".join(f"{f.site}: {f.reason}" for f in report.failed_sites)
        raise RuntimeError(f"Search failed on every site: {reasons}")

    return {
        "query": " ".join(query.split()),
        "results": [result.to_dict() for result in report.results],
        "errors": [{"site": f.site, "message": f.reason} for f in report.failed_sites],
    }


@mcp.tool()
def list_print_objects(job_dir: str) -> dict:
    """Read the job's 3MF and return list of printable objects with IDs, names, and plates.

    Reads Metadata/slice_info.config from the job's .3mf archive and extracts
    identify_id, name, and plate number for each object.

    Args:
        job_dir: Path to a job directory previously returned by slice_model.
                 Must be under BAMBU_MCP_WORKDIR/jobs/.

    Returns:
        {"objects": [...]} where each item has:
          - id: integer object identify_id (used by skip_objects)
          - name: object/file name
          - plate: integer 1-based plate index
    """
    path = _validate_job_dir(job_dir)

    job_info_path = path / "job_info.json"
    three_mf_name: str | None = None
    if job_info_path.is_file():
        try:
            info = json.loads(job_info_path.read_text(encoding="utf-8"))
            three_mf_name = info.get("three_mf_name")
        except Exception:
            pass

    three_mf_path: Path | None = None
    if three_mf_name and (path / three_mf_name).is_file():
        three_mf_path = path / three_mf_name
    else:
        three_mfs = list(path.glob("*.3mf"))
        if len(three_mfs) == 1:
            three_mf_path = three_mfs[0]
        elif len(three_mfs) == 0:
            raise FileNotFoundError(f"No .3mf file found in {path}")
        else:
            raise ValueError(
                f"Multiple .3mf files found in {path} and none matched job_info.json: "
                f"{[p.name for p in three_mfs]}"
            )

    try:
        with zipfile.ZipFile(three_mf_path, "r") as archive:
            if "Metadata/slice_info.config" not in archive.namelist():
                raise FileNotFoundError(
                    f"Metadata/slice_info.config not found in {three_mf_path.name}"
                )
            content = archive.read("Metadata/slice_info.config")
            root = ET.fromstring(content)
    except zipfile.BadZipFile as exc:
        raise ValueError(f"Corrupted or invalid .3mf archive: {three_mf_path}") from exc

    objects: list[dict[str, Any]] = []
    plates = root.findall(".//plate")
    if not plates:
        plates = [root]

    for default_idx, plate_elem in enumerate(plates, start=1):
        plate_idx = None
        for meta in plate_elem.findall("metadata"):
            if meta.attrib.get("key") == "index":
                try:
                    plate_idx = int(meta.attrib.get("value", ""))
                except (ValueError, TypeError):
                    pass
        if plate_idx is None:
            try:
                plate_idx = int(plate_elem.attrib.get("index", default_idx))
            except (ValueError, TypeError):
                plate_idx = default_idx

        for obj in plate_elem.findall(".//object"):
            identify_id = obj.attrib.get("identify_id")
            if identify_id is not None:
                try:
                    oid = int(identify_id)
                except (ValueError, TypeError):
                    continue
                name = obj.attrib.get("name", "")
                objects.append(
                    {
                        "id": oid,
                        "name": name,
                        "plate": plate_idx,
                    }
                )

    return {"objects": objects}


def _execute_command_tool(
    command_name: str,
    builder_fn: Any,
    builder_args: tuple[Any, ...],
    precondition_fn: Any,
) -> dict[str, Any]:
    if not commands_enabled():
        return {
            "sent": False,
            "error": "commands disabled: set BAMBU_ALLOW_COMMANDS=1 in the environment",
        }

    settings = resolve_printer_settings()
    missing = settings.missing()
    if missing:
        return {
            "sent": False,
            "command": command_name,
            "state_before": None,
            "note": f"Printer settings incomplete. Missing: {', '.join(missing)}",
        }

    try:
        report_before = read_report(settings, timeout=20.0)
    except Exception as exc:
        return {
            "sent": False,
            "command": command_name,
            "state_before": None,
            "note": f"Could not connect to printer: {_sanitize_text(str(exc), settings)}",
        }

    state_before = report_before.get("gcode_state")
    extra_note = ""
    payload_args = builder_args

    try:
        if command_name == "skip_objects":
            obj_ids = builder_args[0]
            report_before, to_skip, already_skipped = precondition_fn(report_before, obj_ids)
            if not to_skip:
                return {
                    "sent": False,
                    "command": command_name,
                    "state_before": state_before,
                    "note": f"All requested object IDs are already in s_obj: {already_skipped}",
                }
            payload_args = (to_skip,)
            if already_skipped:
                extra_note = f"Skipping objects {to_skip}. Already skipped IDs ignored: {already_skipped}."
            else:
                extra_note = f"Skipping objects {to_skip}."
        else:
            precondition_fn(report_before)
    except Exception as exc:
        return {
            "sent": False,
            "command": command_name,
            "state_before": state_before,
            "note": _sanitize_text(str(exc), settings),
        }

    try:
        payload = builder_fn(*payload_args)
    except Exception as exc:
        return {
            "sent": False,
            "command": command_name,
            "state_before": state_before,
            "note": f"Invalid payload: {exc}",
        }

    cmd_result = None
    try:
        cmd_result = send_command(settings, payload, timeout=10.0)
    except Exception as exc:
        return {
            "sent": False,
            "command": command_name,
            "state_before": state_before,
            "note": f"Failed to send command: {_sanitize_text(str(exc), settings)}",
        }

    _journal_own_command(command_name)
    ack = None
    merged_push: dict[str, Any] = {}
    state_after = None

    if isinstance(cmd_result, dict):
        ack = cmd_result.get("ack")
        merged_push = cmd_result.get("push_data") or {}
        state_after = cmd_result.get("state_after") or merged_push.get("gcode_state")
    else:
        # Fallback for mocks returning None
        try:
            report_after = read_report(settings, timeout=20.0)
            state_after = report_after.get("gcode_state")
        except Exception:
            pass

    if ack is None:
        if extra_note:
            note = f"{extra_note} (no ack received from printer)"
        else:
            note = f"Command '{command_name}' sent (no ack received from printer)."
    else:
        note = extra_note or f"Command '{command_name}' sent successfully."

    cmd_note = cmd_result.get("note") if isinstance(cmd_result, dict) else None
    if cmd_note:
        sep = " " if note.endswith(".") else ". "
        note = f"{note}{sep}{cmd_note}"

    if command_name == "stop":
        sep = " " if note.endswith(".") else ". "
        note = f"{note}{sep}FAILED with 0300400C is the expected result of a user/agent stop, not a fault"

    ret: dict[str, Any] = {
        "sent": True,
        "command": command_name,
        "state_before": state_before,
        "state_after": state_after,
        "ack": ack,
        "note": note,
    }

    if command_name in ("print_speed", "set_print_speed"):
        ret["spd_lvl"] = merged_push.get("spd_lvl")
        ret["spd_mag"] = merged_push.get("spd_mag")
    elif command_name == "skip_objects":
        ret["s_obj"] = merged_push.get("s_obj")
    elif command_name in ("chamber_light", "set_chamber_light"):
        light_mode = parse_chamber_light(merged_push.get("lights_report"))
        if light_mode is None and "chamber_light" in merged_push:
            light_mode = str(merged_push["chamber_light"])
        ret["chamber_light"] = light_mode
        ret["lights_report"] = light_mode

    return ret


@mcp.tool()
def pause_print() -> dict:
    """Pause the currently running print.

    Precondition: printer must be in RUNNING state.

    Command levels:
    - Allowed automatically: pause, light, skip, stop, resume-after-own-pause.
    - Conditional: resume after a pause the PRINTER made (spaghetti, filament runout, HMS) only if the camera shows a clean nozzle and the trigger is false or resolved, otherwise leave paused and ask the human.
    - Not available: starting prints, axis moves, heating outside a print, arbitrary G-code, firmware, calibration.

    Returns:
        dict with sent (bool), command (str), state_before (str | None), state_after (str | None), note (str).
        When commands are disabled, returns sent=False with an error message without connecting.
    """
    return _execute_command_tool("pause", build_pause, (), check_pause_preconditions)


@mcp.tool()
def resume_print() -> dict:
    """Resume a paused print.

    Precondition: printer must be in PAUSE state.

    Command levels:
    - Allowed automatically: pause, light, skip, stop, resume-after-own-pause.
    - Conditional: resume after a pause the PRINTER made (spaghetti, filament runout, HMS) only if the camera shows a clean nozzle and the trigger is false or resolved, otherwise leave paused and ask the human.
    - Not available: starting prints, axis moves, heating outside a print, arbitrary G-code, firmware, calibration.

    Returns:
        dict with sent (bool), command (str), state_before (str | None), state_after (str | None), note (str).
        When commands are disabled, returns sent=False with an error message without connecting.
    """
    return _execute_command_tool("resume", build_resume, (), check_resume_preconditions)


@mcp.tool()
def stop_print() -> dict:
    """Stop/cancel an active or paused print.

    Precondition: printer must be in RUNNING or PAUSE state.

    Command levels:
    - Allowed automatically: pause, light, skip, stop, resume-after-own-pause.
    - Conditional: resume after a pause the PRINTER made (spaghetti, filament runout, HMS) only if the camera shows a clean nozzle and the trigger is false or resolved, otherwise leave paused and ask the human.
    - Not available: starting prints, axis moves, heating outside a print, arbitrary G-code, firmware, calibration.

    Returns:
        dict with sent (bool), command (str), state_before (str | None), state_after (str | None), note (str).
        When commands are disabled, returns sent=False with an error message without connecting.
    """
    return _execute_command_tool("stop", build_stop, (), check_stop_preconditions)


@mcp.tool()
def skip_objects(obj_ids: list[int]) -> dict:
    """Skip specified object IDs during printing to omit failed parts.

    Precondition: printer must be in RUNNING or PAUSE state. IDs already in print.s_obj are ignored and reported.

    Command levels:
    - Allowed automatically: pause, light, skip, stop, resume-after-own-pause.
    - Conditional: resume after a pause the PRINTER made (spaghetti, filament runout, HMS) only if the camera shows a clean nozzle and the trigger is false or resolved, otherwise leave paused and ask the human.
    - Not available: starting prints, axis moves, heating outside a print, arbitrary G-code, firmware, calibration.

    Args:
        obj_ids: Non-empty list of non-negative integer object identify_ids (from list_print_objects). Maximum 64.

    Returns:
        dict with sent (bool), command (str), state_before (str | None), state_after (str | None), note (str).
        When commands are disabled, returns sent=False with an error message without connecting.
    """
    return _execute_command_tool("skip_objects", build_skip_objects, (obj_ids,), check_skip_objects_preconditions)


@mcp.tool()
def set_chamber_light(on: bool) -> dict:
    """Turn the printer chamber light on or off.

    Precondition: allowed in any printer state.

    Command levels:
    - Allowed automatically: pause, light, skip, stop, resume-after-own-pause.
    - Conditional: resume after a pause the PRINTER made (spaghetti, filament runout, HMS) only if the camera shows a clean nozzle and the trigger is false or resolved, otherwise leave paused and ask the human.
    - Not available: starting prints, axis moves, heating outside a print, arbitrary G-code, firmware, calibration.

    Args:
        on: True to turn chamber light on, False to turn it off.

    Returns:
        dict with sent (bool), command (str), state_before (str | None), state_after (str | None), note (str).
        When commands are disabled, returns sent=False with an error message without connecting.
    """
    return _execute_command_tool("chamber_light", build_chamber_light, (on,), check_light_preconditions)


@mcp.tool()
def set_print_speed(level: str) -> dict:
    """Set print speed profile.

    Precondition: printer must be in RUNNING or PAUSE state.

    Command levels:
    - Allowed automatically: pause, light, skip, stop, resume-after-own-pause.
    - Conditional: resume after a pause the PRINTER made (spaghetti, filament runout, HMS) only if the camera shows a clean nozzle and the trigger is false or resolved, otherwise leave paused and ask the human.
    - Not available: starting prints, axis moves, heating outside a print, arbitrary G-code, firmware, calibration.

    Args:
        level: Speed level in {"silent", "standard", "sport"} (ludicrous is NOT allowed).

    Returns:
        dict with sent (bool), command (str), state_before (str | None), state_after (str | None), note (str).
        When commands are disabled, returns sent=False with an error message without connecting.
    """
    return _execute_command_tool("print_speed", build_print_speed, (level,), check_speed_preconditions)


@mcp.tool()
def set_ai_detector(
    module: str,
    enabled: bool,
    sensitivity: str | None = None,
    collect_timeout: float = 5.0,
) -> dict:
    """Configure a printer AI detector module and sensitivity.

    Live printer measurements show the printer sends no ack for xcam commands;
    confirmation is achieved by watching post-publish push_status messages for reported cfg changes.

    This is a printer configuration change; per project rules its first real execution happens with the human present; do not turn detectors OFF autonomously — only the human decides that.

    Protected by the BAMBU_ALLOW_COMMANDS safety switch.

    Args:
        module: Name of the detector module. Valid values:
            'spaghetti_detector', 'pileup_detector', 'clump_detector', 'airprint_detector',
            'printing_monitor', 'first_layer_inspector', 'buildplate_marker_detector',
            'plate_offset_switch'.
        enabled: True to enable, False to disable.
        sensitivity: Sensitivity level ('low', 'medium', 'high') for modules with levels
            (spaghetti_detector, pileup_detector, clump_detector, airprint_detector).
            Must be None for modules without levels. If omitted for modules with levels,
            the current detector sensitivity is preserved.
        collect_timeout: Timeout in seconds to watch post-publish push_status for confirmation (default 5.0).

    Returns:
        dict with sent (bool), command (str), confirmed (bool | None), note (optional str),
        and detectors (dict of decoded detector states).
        When commands are disabled or input is invalid, returns sent=False with an error message without connecting.
    """
    if not commands_enabled():
        return {
            "sent": False,
            "error": "commands disabled: set BAMBU_ALLOW_COMMANDS=1 in the environment",
        }

    try:
        if module in MODULES_WITH_LEVELS and sensitivity is None:
            try:
                current_state = get_ai_detectors()
                sens = (
                    current_state.get("detectors", {}).get(module, {}).get("sensitivity")
                    if isinstance(current_state, dict)
                    else None
                )
            except Exception:
                sens = None
            if not sens:
                raise ValueError(
                    f"Current sensitivity for {module!r} is unknown; an explicit sensitivity must be provided ('low', 'medium', 'high')"
                )
            sensitivity = sens

        # Validate module and sensitivity and build payload
        payload = build_xcam_control_set(module, enabled, sensitivity)
    except (ValueError, TypeError) as exc:
        return {
            "sent": False,
            "error": str(exc),
        }

    settings = resolve_printer_settings()
    missing = settings.missing()
    if missing:
        return {
            "sent": False,
            "command": "set_ai_detector",
            "note": f"Printer settings incomplete. Missing: {', '.join(missing)}",
        }

    try:
        cmd_result = send_command(settings, payload, timeout=10.0, collect_timeout=collect_timeout)
    except Exception as exc:
        return {
            "sent": False,
            "command": "set_ai_detector",
            "note": f"Failed to send command: {_sanitize_text(str(exc), settings)}",
        }

    _journal_own_command("set_ai_detector", {"module": module, "enabled": enabled})
    confirmed = cmd_result.get("confirmed") if isinstance(cmd_result, dict) else None
    note = cmd_result.get("note") if isinstance(cmd_result, dict) else None

    # Decoded post-command state
    push_xcam = (
        cmd_result.get("push_data", {}).get("xcam")
        if isinstance(cmd_result, dict)
        else None
    )
    current_detectors = parse_ai_detectors(push_xcam).get("detectors", {})

    ret: dict[str, Any] = {
        "sent": True,
        "command": "set_ai_detector",
        "confirmed": confirmed,
        "detectors": current_detectors,
    }
    if note:
        ret["note"] = note
    return ret


def _parse_slot_to_tray_index(slot_label: str | int) -> int:
    """Convert slot label (e.g. 'A1', 'A4', 'B1') to Bambu tray index (0, 3, 4)."""
    if isinstance(slot_label, int):
        return slot_label
    s = str(slot_label).strip().upper()
    if not s:
        raise ValueError("Empty slot label")
    if s[0].isalpha() and len(s) > 1 and s[1:].isdigit():
        unit = ord(s[0]) - ord("A")
        slot_num = int(s[1:]) - 1
        return unit * 4 + slot_num
    return int(s)


def parse_fun2(fun2_val: Any) -> int:
    """Parse fun2 capability field as integer bitmask."""
    if fun2_val is None:
        return 0
    if isinstance(fun2_val, int):
        return fun2_val
    if isinstance(fun2_val, str):
        s = fun2_val.strip()
        if not s:
            return 0
        try:
            return int(s, 16)
        except ValueError:
            try:
                return int(s, 10)
            except ValueError:
                return 0
    return 0


def determine_transport(
    report: dict[str, Any] | None, storage_override: str | None = None
) -> tuple[str | None, str | None]:
    """Determine transport mode ('sdcard' for FTPS or 'emmc' for port 6000).

    Returns (transport, error_message).
    """
    if storage_override is not None:
        mode = storage_override.lower()
        if mode in ("emmc", "sdcard"):
            return mode, None
        return None, f"Invalid storage {storage_override!r}. Allowed values are 'emmc' or 'sdcard'"

    if not report:
        return None, "Printer report is unavailable to determine storage transport"

    if bool(report.get("sdcard")):
        return "sdcard", None

    fun2_int = parse_fun2(report.get("fun2"))
    if bool(fun2_int & 1):
        return "emmc", None

    return None, "Printer has no SD card (print.sdcard=false) and does not support eMMC upload (fun2 bit 0 not set)"


def _resolve_job_bed_type(three_mf_path: Path, slice_data: dict[str, Any]) -> str:
    """Resolve bed type for MQTT project_file command from 3MF archive or slice result."""
    try:
        if three_mf_path.is_file():
            with zipfile.ZipFile(three_mf_path, "r") as archive:
                if "Metadata/project_settings.config" in archive.namelist():
                    content = archive.read("Metadata/project_settings.config").decode(
                        "utf-8", errors="replace"
                    )
                    cfg = json.loads(content)
                    if isinstance(cfg, dict):
                        raw_bed = cfg.get("curr_bed_type")
                        if raw_bed:
                            return map_bed_type(str(raw_bed))
    except Exception:
        pass

    slice_bed = slice_data.get("bed_type")
    if slice_bed:
        return map_bed_type(str(slice_bed))

    return "auto"


def _sanitize_job_name(name: str) -> str:
    """Sanitize job name for remote .gcode.3mf filename (basename, [A-Za-z0-9._-], <= 64 chars)."""
    base = Path(name).name
    if base.endswith(".gcode.3mf"):
        stem = base[:-10]
    elif base.endswith(".3mf"):
        stem = base[:-4]
    else:
        stem = base
    sanitized = re.sub(r"[^A-Za-z0-9._-]", "_", stem)
    if not sanitized:
        sanitized = "job"
    sanitized = sanitized[:50]
    return f"{sanitized}.gcode.3mf"


@mcp.tool()
def start_print(
    job_dir: str,
    confirmed_by_user: bool = False,
    plate: int = 1,
    storage: str | None = None,
    bed_levelling: bool = True,
) -> dict:
    """Upload a sliced 3MF model to the printer and start the print.

    This is the only tool that starts physical motion+heating; never call with confirmed_by_user=true without the user's explicit yes in the current conversation.
    Before asking the user for confirmation, the agent must call get_gcode_preview and preflight_check, and show the user the render, WARN items, and manual_checklist.

    Args:
        job_dir: Path to a job directory previously returned by slice_model (must be under jobs/).
        confirmed_by_user: Must be True to proceed with upload and print start. Default is False.
        plate: 1-based plate number to print (default: 1).
        storage: Storage location on printer, 'emmc' or 'sdcard' (default: None, auto-detected from printer report).
        bed_levelling: Whether bed levelling is enabled before print (default: True).

    Returns:
        Dict indicating status and summary or print initiation results.
    """
    if not commands_enabled():
        return {
            "sent": False,
            "error": "commands disabled: set BAMBU_ALLOW_COMMANDS=1 in the environment",
        }

    if storage is not None and storage.lower() not in ("emmc", "sdcard"):
        raise ValueError(
            f"Invalid storage {storage!r}. Allowed values are 'emmc' or 'sdcard'"
        )

    # Validate and inspect job
    slice_data = get_slice_result(job_dir)
    job_path = Path(job_dir).resolve()
    raw_result = json.loads((job_path / "result.json").read_text())

    three_mf_str = slice_data.get("three_mf")
    if three_mf_str and Path(three_mf_str).is_file():
        local_three_mf_path = Path(three_mf_str)
    else:
        three_mfs = list(job_path.glob("*.3mf"))
        if len(three_mfs) == 1:
            local_three_mf_path = three_mfs[0]
        elif len(three_mfs) == 0:
            raise FileNotFoundError(f"No .3mf file found in {job_path}")
        else:
            raise ValueError(f"Multiple .3mf files found in {job_path}: {[p.name for p in three_mfs]}")

    raw_slot_mapping = slice_data.get("slot_mapping") or []
    ams_mapping: list[int] = []
    for item in raw_slot_mapping:
        slot_lbl = item.get("slot") if isinstance(item, dict) else item
        if slot_lbl is not None:
            ams_mapping.append(_parse_slot_to_tray_index(slot_lbl))

    use_ams = bool(ams_mapping)

    settings = resolve_printer_settings()
    missing = settings.missing()
    if missing:
        return {
            "sent": False,
            "error": f"Printer settings incomplete. Missing: {', '.join(missing)}",
        }

    # If user confirmation has not been provided, do NOT upload or send command.
    if not confirmed_by_user:
        current_state = None
        report = None
        try:
            report = read_report(settings, timeout=20.0)
            current_state = report.get("gcode_state")
        except Exception as exc:
            current_state = f"unavailable: {_sanitize_text(str(exc), settings)}"

        chosen_transport, _ = determine_transport(report, storage_override=storage)
        bed_type = _resolve_job_bed_type(local_three_mf_path, slice_data)

        instruction = (
            "Ask the user: is the bed empty and clean? Show this summary and a "
            "camera frame; call again with confirmed_by_user=true only after an explicit yes in this conversation."
        )
        return {
            "sent": False,
            "needs_confirmation": True,
            "summary": {
                "job_3mf_name": local_three_mf_path.name,
                "plate": plate,
                "slot_mapping": raw_slot_mapping,
                "ams_mapping": ams_mapping,
                "use_ams": use_ams,
                "estimated_time_seconds": slice_data.get("predicted_seconds"),
                "filament_grams": slice_data.get("filament_grams"),
                "current_printer_state": current_state,
                "transport": chosen_transport,
                "bed_type": bed_type,
                "instruction": instruction,
            },
        }

    # confirmed_by_user is True
    # 1. Precondition check
    try:
        report_before = read_report(settings, timeout=20.0)
    except Exception as exc:
        return {
            "sent": False,
            "command": "project_file",
            "state_before": None,
            "error": f"Could not connect to printer: {_sanitize_text(str(exc), settings)}",
        }

    state_before = report_before.get("gcode_state")
    try:
        check_start_print_preconditions(report_before)
    except Exception as exc:
        return {
            "sent": False,
            "command": "project_file",
            "state_before": state_before,
            "error": _sanitize_text(str(exc), settings),
        }

    chosen_transport, transport_err = determine_transport(
        report_before, storage_override=storage
    )
    if chosen_transport is None:
        return {
            "sent": False,
            "command": "project_file",
            "state_before": state_before,
            "error": transport_err or "Could not determine upload transport",
        }

    # 2. Upload gcode 3MF to printer as <sanitized job name>.gcode.3mf
    remote_name = _sanitize_job_name(local_three_mf_path.name)
    try:
        if chosen_transport == "emmc":
            upload_file_tunnel6000(
                settings, local_three_mf_path, remote_name, storage="emmc", timeout=60.0
            )
        else:
            upload_file(settings, local_three_mf_path, remote_name, timeout=60.0)
    except Exception as exc:
        return {
            "sent": False,
            "command": "project_file",
            "state_before": state_before,
            "error": f"Upload failed: {_sanitize_text(str(exc), settings)}",
        }

    # Upload may take a minute; another operator can start a job in that window.
    # Refuse to publish project_file unless the printer is still available now.
    try:
        report_after_upload = read_report(settings, timeout=20.0)
        check_start_print_preconditions(report_after_upload)
        fresh_trays = {tray_label(tray): tray for tray in parse_trays(report_after_upload)}
        for item in raw_slot_mapping:
            if not isinstance(item, dict) or not (item.get("filament_id") or item.get("color")):
                continue  # Legacy jobs may contain slot labels without material identity.
            tray = fresh_trays.get(str(item.get("slot", "")).upper())
            if not tray or not tray.material:
                raise ValueError("Selected AMS slot is unavailable or empty")
            if (item.get("filament_id") and str(item["filament_id"]).upper() != tray.filament_id.upper()
                    or item.get("color") and str(item["color"]).upper() != tray.color.upper()):
                raise ValueError("Selected AMS material or color changed")
        if not commands_enabled():
            raise ValueError("commands disabled during upload")
    except Exception as exc:
        return {
            "sent": False,
            "command": "project_file",
            "state_before": state_before,
            "error": f"Start refused after upload: {_sanitize_text(str(exc), settings)}",
        }

    # 3. Send project_file command
    bed_type = _resolve_job_bed_type(local_three_mf_path, slice_data)
    payload = build_project_file(
        remote_name=remote_name,
        plate=plate,
        ams_mapping=ams_mapping,
        use_ams=use_ams,
        bed_leveling=bed_levelling,
        storage=chosen_transport,
        bed_type=bed_type,
    )
    cmd_result = None
    try:
        cmd_result = send_command(settings, payload, timeout=10.0)
    except Exception as exc:
        return {
            "sent": False,
            "command": "project_file",
            "state_before": state_before,
            "error": f"Failed to send command: {_sanitize_text(str(exc), settings)}",
        }

    metadata = {k: v for k, v in slice_data.items()
                if k in ("presets_used", "process_overrides", "bed_type", "slot_mapping")
                or "filament" in k}
    metadata.update({k: v for k, v in raw_result.items()
                     if k in ("presets_used", "process_overrides", "bed_type") or "filament" in k})
    _journal_own_command("start_print", {
        **metadata, "job_dir": str(job_path), "file": remote_name,
        "bed_type": bed_type, "subtask_name": payload["print"]["subtask_name"],
    })
    ack = None
    state_after = None
    note_extra = ""
    if isinstance(cmd_result, dict):
        ack = cmd_result.get("ack")
        state_after = cmd_result.get("state_after")

    # 4. If state_after wasn't captured from MQTT push_status, poll after short sleep
    if state_after is None:
        time.sleep(5.0)
        try:
            report_after = read_report(settings, timeout=20.0)
            state_after = report_after.get("gcode_state")
        except Exception as exc:
            note_extra = f" (could not read state_after: {_sanitize_text(str(exc), settings)})"

    ams_status_text = (
        f"using AMS mapping {ams_mapping}"
        if use_ams
        else "no slot mapping found in slice job; use_ams is false and ams_mapping is []"
    )

    return {
        "sent": True,
        "command": "project_file",
        "file": remote_name,
        "plate": plate,
        "state_before": state_before,
        "state_after": state_after,
        "ack": ack,
        "use_ams": use_ams,
        "ams_mapping": ams_mapping,
        "transport": chosen_transport,
        "bed_type": bed_type,
        "note": f"Print job '{remote_name}' started successfully ({ams_status_text}).{note_extra}",
    }


def _tail(path: Path, lines: int = 30) -> str:
    try:
        text = path.read_text(errors="replace")
        return "\n".join(text.splitlines()[-lines:])
    except Exception:
        return "<unreadable>"


