"""Resolve Studio's bundled and user preset JSON without launching Studio."""

import json
import logging
from pathlib import Path

META = {"type", "name", "inherits", "from", "setting_id", "instantiation", "include", "includes", "description", "version", "url", "is_custom_defined"}
KINDS = ("machine", "process", "filament")
VARIANT_KEY = {"machine": "printer_extruder_variant", "process": "print_extruder_variant", "filament": "filament_extruder_variant"}
logger = logging.getLogger(__name__)


def merge_user(parent: dict, child: dict, variant_key: str) -> dict:
    """Apply a user preset's diff onto its resolved parent: "nil" keeps the parent element, variants map by name."""
    out = dict(parent)
    pv = parent.get(variant_key)
    cv = child.get(variant_key) or pv
    for key, value in child.items():
        old = parent.get(key)
        if key == variant_key and isinstance(pv, list):
            continue
        if not isinstance(value, list) or not isinstance(old, list):
            out[key] = value
        elif isinstance(pv, list) and isinstance(cv, list) and len(value) == len(cv) and len(old) == len(pv):
            out[key] = merged = list(old)
            for name, item in zip(cv, value):
                if item != "nil" and name in pv:
                    merged[pv.index(name)] = item
        elif len(value) == len(old):
            out[key] = [o if v == "nil" else v for o, v in zip(old, value)]
        else:
            out[key] = value
    return out


def export_presets(studio_bin: Path, user_datadir: Path, destination: Path) -> list[dict]:
    profiles = studio_bin.parent.parent / "Resources" / "profiles"
    index = json.loads((profiles / "BBL.json").read_text())
    # ponytail: static default snapshot from Studio 02.08.04.57; regenerate when a needed key is missing
    defaults = json.loads((Path(__file__).parent / "resources" / "preset_defaults.json").read_text())["defaults"]
    manifest = []
    for kind in KINDS:
        maps = {}
        fil_ids = {}
        (destination / kind).mkdir(parents=True, exist_ok=True)

        def emit(name, config, source, user_id=None):
            path = f"{kind}/{sum(row['type'] == kind for row in manifest)}.json"
            data = {**defaults[kind], **config, "type": kind, "name": name,
                    "inherits": "", "instantiation": "true", "from": source}
            (destination / path).write_text(json.dumps(data, indent=2))
            row = {"type": kind, "name": name, "file": path, "source": source}
            if user_id is not None:
                row["user_id"] = user_id
            manifest.append(row)

        for item in index[f"{kind}_list"]:
            src = json.loads((profiles / "BBL" / item["sub_path"]).read_text())
            name, inst = src.get("name", ""), src.get("instantiation", "")
            own = {k: v for k, v in src.items() if k not in META and k != "filament_id"}
            if inst in ("false", "") and (not name or "gcode" in name):
                maps[item["name"]] = own
                continue
            parent = src.get("inherits", "")
            if parent and parent not in maps:
                continue
            cfg = dict(maps.get(parent, {}))
            fid = src.get("filament_id", "") or fil_ids.get(parent, "")
            includes = src.get("include", [])
            for fragment in [includes] if isinstance(includes, str) else includes:
                cfg.update(maps.get(fragment, {}))
            cfg.update(own)
            if fid:
                fil_ids[name] = fid
                if kind == "filament":
                    cfg["filament_id"] = fid
            maps[name] = cfg
            if inst == "true":
                emit(name, cfg, "system")

        user_root = user_datadir / "user"
        if user_root.is_dir():
            for user in sorted(user_root.iterdir()):
                if not user.is_dir() or user.name == "default":
                    continue
                user_maps = dict(maps)
                pending = []
                for path in sorted((user / kind).rglob("*.json")):
                    src = json.loads(path.read_text())
                    pending.append((path, src))
                while pending:
                    remaining = []
                    for path, src in pending:
                        parent = src.get("inherits", "")
                        if parent and parent not in user_maps:
                            remaining.append((path, src))
                            continue
                        name = src.get("name") or path.stem
                        own = {k: v for k, v in src.items() if k not in META}
                        if "close_fan_the_first_x_layers" in own:  # legacy key, as Studio's Config.cpp migrates it
                            own.setdefault("close_additional_fan_first_x_layers", own["close_fan_the_first_x_layers"])
                        if parent:
                            base = user_maps[parent]
                        else:  # base preset: built-in defaults; its variant list is the child's own
                            base = {k: v for k, v in defaults[kind].items() if k != VARIANT_KEY[kind]}
                        cfg = merge_user(base, own, VARIANT_KEY[kind])
                        if kind == "filament":
                            cfg.setdefault("filament_id", "")  # fork always emits it
                        user_maps[name] = cfg
                        emit(name, cfg, "user", user.name)
                    if len(remaining) == len(pending):
                        for path, src in remaining:
                            logger.warning("Skipping user preset %s: unknown parent %s", path, src.get("inherits"))
                        break
                    pending = remaining
    (destination / "manifest.json").write_text(json.dumps({"version": 2, "vendor": "BBL", "profiles": manifest}, indent=2))
    return manifest
