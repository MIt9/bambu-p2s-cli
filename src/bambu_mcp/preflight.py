"""Pre-print preflight verification checks for sliced Bambu Studio jobs."""

from __future__ import annotations

import json
import math
from pathlib import Path
from typing import Any

from bambu_mcp.gcode_preview import compute_stats, parse_gcode

MANUAL_CHECKLIST: list[str] = [
    "PETG сухий (65 °C, 6+ год)",
    "Стіл чистий: гаряча вода + мило без кремів, без жиру від пальців",
    "Знімати деталь після охолодження столу",
]


def parse_gcode_header_config(gcode_path: Path) -> tuple[dict[str, Any], float]:
    """Parse key settings and first layer height from G-code header and config block."""
    config: dict[str, str] = {}
    if not gcode_path.is_file():
        return {}, 0.2

    with open(gcode_path, "r", encoding="utf-8", errors="replace") as f:
        for i, line in enumerate(f):
            if i > 2500:
                break
            stripped = line.strip()
            if not stripped:
                continue
            if stripped.startswith(";"):
                content = stripped[1:].strip()
                if "=" in content:
                    k, v = content.split("=", 1)
                    config[k.strip().lower()] = v.strip()
                elif ":" in content and not content.lower().startswith("feature:"):
                    k, v = content.split(":", 1)
                    config[k.strip().lower()] = v.strip()
            elif stripped.upper().startswith("M190 "):
                for p in stripped.split():
                    if p.upper().startswith("S"):
                        config.setdefault("m190_bed_temp", p[1:])
            elif stripped.upper().startswith("M104 ") or stripped.upper().startswith("M109 "):
                for p in stripped.split():
                    if p.upper().startswith("S"):
                        config.setdefault("m109_nozzle_temp", p[1:])

    bed_type = config.get("curr_bed_type")
    bed_temp = config.get("bed_temperature") or config.get("bed_temp")
    if not bed_temp and bed_type:
        bt_lower = bed_type.lower()
        if "textured" in bt_lower:
            bed_temp = config.get("textured_plate_temp") or config.get("textured_plate_temp_initial_layer")
        elif "cool" in bt_lower:
            bed_temp = config.get("cool_plate_temp")
        elif "hot" in bt_lower:
            bed_temp = config.get("hot_plate_temp")
        elif "engineering" in bt_lower:
            bed_temp = config.get("engineering_plate_temp")
    if not bed_temp:
        bed_temp = (
            config.get("m190_bed_temp")
            or config.get("textured_plate_temp")
            or config.get("bed_temperature_initial_layer_single")
        )

    nozzle_temp = (
        config.get("nozzle_temperature")
        or config.get("nozzle_temp")
        or config.get("nozzle_temperature_initial_layer")
        or config.get("m109_nozzle_temp")
    )
    supp_type = config.get("support_type")
    supp_plate_only = config.get("support_on_build_plate_only")
    supp_angle = config.get("support_threshold_angle")

    def _to_int_or_val(val: Any) -> Any:
        if val is None:
            return None
        s = str(val).strip()
        if s.isdigit() or (s.startswith("-") and s[1:].isdigit()):
            return int(s)
        try:
            f = float(s)
            return int(f) if f.is_integer() else f
        except ValueError:
            return val

    first_layer_h = 0.2
    if "initial_layer_print_height" in config:
        try:
            first_layer_h = float(config["initial_layer_print_height"])
        except ValueError:
            pass

    supp_enable = config.get("enable_support")
    if supp_enable is not None:
        if supp_enable.lower() in ("1", "true", "yes"):
            enable_supp_val = True
        elif supp_enable.lower() in ("0", "false", "no"):
            enable_supp_val = False
        else:
            enable_supp_val = _to_int_or_val(supp_enable)
    else:
        enable_supp_val = None

    settings = {
        "curr_bed_type": bed_type,
        "bed_temp": _to_int_or_val(bed_temp),
        "nozzle_temp": _to_int_or_val(nozzle_temp),
        "support_type": supp_type,
        "support_on_build_plate_only": _to_int_or_val(supp_plate_only),
        "support_threshold_angle": _to_int_or_val(supp_angle),
        "enable_support": enable_supp_val,
        "brim_type": config.get("brim_type"),
        "filament_type": config.get("filament_type") or config.get("material"),
        "printer_model": config.get("printer_model") or config.get("model") or config.get("machine_model"),
    }
    return settings, first_layer_h


def find_slicer_warnings(job_dir: Path, plate: int = 1) -> str | None:
    """Find slicer warnings in result.json or slice.log."""
    warnings: list[str] = []

    res_file = job_dir / "result.json"
    if res_file.is_file():
        try:
            data = json.loads(res_file.read_text(encoding="utf-8", errors="replace"))
            sliced_plates = data.get("sliced_plates", [])
            plate_target = None
            if isinstance(sliced_plates, list):
                if 1 <= plate <= len(sliced_plates):
                    plate_target = sliced_plates[plate - 1]
                elif sliced_plates:
                    plate_target = sliced_plates[0]

            if plate_target and isinstance(plate_target, dict):
                for k in ("warning_message", "warnings", "warning"):
                    val = plate_target.get(k)
                    if val:
                        if isinstance(val, list):
                            warnings.extend([str(item).strip() for item in val if item])
                        elif isinstance(val, str) and val.strip():
                            warnings.append(val.strip())

            if not warnings:
                for k in ("warning_message", "warnings", "warning"):
                    val = data.get(k)
                    if val:
                        if isinstance(val, list):
                            warnings.extend([str(item).strip() for item in val if item])
                        elif isinstance(val, str) and val.strip():
                            warnings.append(val.strip())
        except Exception:
            pass

    log_file = job_dir / "slice.log"
    if log_file.is_file() and not warnings:
        try:
            with open(log_file, "r", encoding="utf-8", errors="replace") as f:
                for line in f:
                    lower = line.lower()
                    if "warning" in lower or "unsupported overhang" in lower:
                        warnings.append(line.strip())
        except Exception:
            pass

    if warnings:
        return "\n".join(dict.fromkeys(warnings))
    return None


def calculate_supports_on_model(
    segs: dict[str, list[tuple[tuple[float, float, float], tuple[float, float, float]]]],
    first_layer_height: float = 0.2,
    cell_size: float = 2.0,
) -> float:
    """Calculate area in mm² where support structures rest on top of model surfaces.

    Algorithm:
      1. Discretize XY into a 2 mm grid.
      2. For each cell with support extrusion, find the lowest support Z.
      3. If lowest support Z > first_layer_height + 0.1, check if there is any
         model extrusion in the same cell at a lower Z.
      4. If so, the cell counts. Total area = cell_count * (cell_size^2).
    """
    lowest_supp: dict[tuple[int, int], float] = {}
    model_cells: dict[tuple[int, int], list[float]] = {}

    for seg in segs.get("support", []):
        (x0, y0, z0), (x1, y1, z1) = seg
        dx, dy, dz = x1 - x0, y1 - y0, z1 - z0
        length = math.hypot(dx, dy)
        n = max(2, int(math.ceil(length / 1.0)) + 1)
        for i in range(n):
            t = i / (n - 1)
            px = x0 + t * dx
            py = y0 + t * dy
            pz = z0 + t * dz
            c = (math.floor(px / cell_size), math.floor(py / cell_size))
            if c not in lowest_supp or pz < lowest_supp[c]:
                lowest_supp[c] = pz

    for seg in segs.get("model", []):
        (x0, y0, z0), (x1, y1, z1) = seg
        dx, dy, dz = x1 - x0, y1 - y0, z1 - z0
        length = math.hypot(dx, dy)
        n = max(2, int(math.ceil(length / 1.0)) + 1)
        for i in range(n):
            t = i / (n - 1)
            px = x0 + t * dx
            py = y0 + t * dy
            pz = z0 + t * dz
            c = (math.floor(px / cell_size), math.floor(py / cell_size))
            if c not in model_cells:
                model_cells[c] = []
            model_cells[c].append(pz)

    resting_cell_count = 0
    z_cutoff = first_layer_height + 0.1

    for c, sz in lowest_supp.items():
        if sz > z_cutoff:
            m_zs = model_cells.get(c)
            if m_zs and any(mz < sz - 0.05 for mz in m_zs):
                resting_cell_count += 1

    return float(round(resting_cell_count * (cell_size * cell_size), 2))


def check_overhangs(
    overhang_area_60_mm2: float | dict[str, Any],
    profile: dict[str, Any] | bool | None = None,
    enable_support: bool | Any | None = None,
) -> dict[str, Any]:
    """Check steep overhangs (>60°) to ensure supports are enabled if area > 50 mm².

    Args:
        overhang_area_60_mm2: Area in mm² or analysis dict containing 'overhang_area_60_mm2'.
        profile: Optional process overrides / profile dict, or bool.
        enable_support: Explicit boolean flag for whether supports are enabled.

    Returns:
        Check result dict with id 'check_overhangs', status 'WARN' or 'PASS', and detail message.
    """
    if isinstance(overhang_area_60_mm2, dict):
        area = float(overhang_area_60_mm2.get("overhang_area_60_mm2", 0.0))
        if enable_support is None and profile is None:
            enable_support = overhang_area_60_mm2.get("enable_support")
    else:
        area = float(overhang_area_60_mm2)

    if enable_support is None:
        if isinstance(profile, dict):
            enable_support = profile.get("enable_support")
        elif isinstance(profile, bool):
            enable_support = profile

    is_support_enabled = enable_support is True or str(enable_support).lower() in ("1", "true")

    if area > 50.0 and not is_support_enabled:
        return {
            "id": "check_overhangs",
            "status": "WARN",
            "detail": (
                f"Steep overhang area is {area:.1f} mm² (> 50 mm²) but supports are disabled; "
                "steep overhangs (>60°) require tree supports to prevent drooping/failure."
            ),
            "overhang_area_60_mm2": area,
        }
    return {
        "id": "check_overhangs",
        "status": "PASS",
        "detail": f"Overhangs within safe limits ({area:.1f} mm²) or supports enabled.",
        "overhang_area_60_mm2": area,
    }


def check_slender_stability(
    aspect_ratio_z: float | dict[str, Any],
    profile: dict[str, Any] | str | None = None,
    brim_type: str | None = None,
) -> dict[str, Any]:
    """Check stability of tall slender parts (aspect_ratio_z > 5.0) against bed detachment.

    Args:
        aspect_ratio_z: Height to minimum base dimension ratio, or analysis dict.
        profile: Optional process overrides / profile dict, or brim_type string.
        brim_type: Explicit brim type setting (e.g. 'no_brim', 'outer_only').

    Returns:
        Check result dict with id 'check_slender_stability', status 'WARN' or 'PASS', and detail message.
    """
    if isinstance(aspect_ratio_z, dict):
        ratio_z = float(
            aspect_ratio_z.get(
                "aspect_ratio_z",
                aspect_ratio_z.get("aspect_ratio", 0.0),
            )
        )
        if brim_type is None and profile is None:
            brim_type = aspect_ratio_z.get("brim_type")
    else:
        ratio_z = float(aspect_ratio_z)

    if brim_type is None:
        if isinstance(profile, dict):
            brim_type = profile.get("brim_type", "no_brim")
        elif isinstance(profile, str):
            brim_type = profile
        else:
            brim_type = "no_brim"

    is_no_brim = str(brim_type).lower() in ("no_brim", "none", "false", "")

    if ratio_z > 5.0 and is_no_brim:
        return {
            "id": "check_slender_stability",
            "status": "WARN",
            "detail": (
                f"Tall slender part detected (aspect_ratio_z = {ratio_z:.2f} > 5.0) with brim_type '{brim_type}'; "
                "tall slender parts may detach from bed vibrations, recommend outer brim."
            ),
            "aspect_ratio_z": ratio_z,
            "brim_type": brim_type,
        }
    return {
        "id": "check_slender_stability",
        "status": "PASS",
        "detail": f"Slender stability check passed (aspect_ratio_z = {ratio_z:.2f}, brim_type = '{brim_type}').",
        "aspect_ratio_z": ratio_z,
        "brim_type": brim_type,
    }


def check_heat_creep(
    material: str | dict[str, Any] | None = None,
    printer_model: str | None = None,
    bed_temp: float | int | None = None,
    chamber_temp: float | int | None = None,
    is_chamber_hot: bool | None = None,
) -> dict[str, Any]:
    """Check PLA thermal environment on enclosed printers to prevent heat creep.

    If material is 'PLA' and printer is enclosed (P2S/X1C) and bed target >= 55°C:
      Status: INFO or WARN (if chamber hot), advising door/lid ajar.

    Args:
        material: Filament type string ('PLA', 'PETG') or settings dict.
        printer_model: Printer model string ('Bambu Lab P2S', 'X1C', 'A1').
        bed_temp: Target bed temperature in °C.
        chamber_temp: Measured or target chamber temperature in °C.
        is_chamber_hot: Optional boolean flag indicating hot chamber.

    Returns:
        Check result dict with id 'check_heat_creep', status 'INFO', 'WARN', or 'PASS'.
    """
    if isinstance(material, dict):
        settings_dict = material
        mat = str(
            settings_dict.get("filament_type")
            or settings_dict.get("material")
            or ""
        )
        if printer_model is None:
            printer_model = settings_dict.get("printer_model") or settings_dict.get("printer")
        if bed_temp is None:
            bed_temp = settings_dict.get("bed_temp") or settings_dict.get("bed_temperature")
        if chamber_temp is None:
            chamber_temp = settings_dict.get("chamber_temp") or settings_dict.get("chamber_temperature")
        if is_chamber_hot is None:
            is_chamber_hot = settings_dict.get("is_chamber_hot")
    else:
        mat = str(material or "")

    mat_upper = mat.upper()
    is_pla = "PLA" in mat_upper

    pm_upper = str(printer_model or "P2S").upper()
    is_enclosed = not any(o in pm_upper for o in ("A1", "OPEN"))

    try:
        bed_t = float(bed_temp) if bed_temp is not None else 0.0
    except (ValueError, TypeError):
        bed_t = 0.0

    try:
        ch_t = float(chamber_temp) if chamber_temp is not None else None
    except (ValueError, TypeError):
        ch_t = None

    hot_chamber = (
        is_chamber_hot is True
        or (ch_t is not None and ch_t >= 35.0)
    )

    if is_pla and is_enclosed and bed_t >= 55.0:
        if hot_chamber:
            temp_info = f"{ch_t:.1f}°C" if ch_t is not None else "hot"
            return {
                "id": "check_heat_creep",
                "status": "WARN",
                "detail": (
                    f"PLA print on enclosed printer ({printer_model or 'P2S'}) with hot chamber ({temp_info}) "
                    f"and bed target {bed_t:.0f}°C (>= 55°C); high risk of heat creep and extruder clogging! "
                    "Open front door or keep top glass lid ajar."
                ),
                "material": mat,
                "bed_temp": bed_t,
                "chamber_temp": ch_t,
            }
        return {
            "id": "check_heat_creep",
            "status": "INFO",
            "detail": (
                f"PLA print on enclosed printer ({printer_model or 'P2S'}) with bed target {bed_t:.0f}°C (>= 55°C); "
                "advise keeping front door or top glass lid ajar to prevent heat creep in extruder cold zone."
            ),
            "material": mat,
            "bed_temp": bed_t,
            "chamber_temp": ch_t,
        }

    return {
        "id": "check_heat_creep",
        "status": "PASS",
        "detail": (
            f"Heat creep check passed (material: '{mat or 'unknown'}', bed: {bed_t:.0f}°C, enclosed: {is_enclosed})."
        ),
        "material": mat,
        "bed_temp": bed_t,
        "chamber_temp": ch_t,
    }


def run_preflight_check(job_dir: Path, plate: int = 1) -> dict[str, Any]:
    """Execute preflight checks on sliced plate."""
    gcode_path = job_dir / f"plate_{plate}.gcode"
    if not gcode_path.is_file():
        raise FileNotFoundError(f"G-code file not found: {gcode_path}")

    segs, ext = parse_gcode(gcode_path)
    stats = compute_stats(segs, extrusion_mm=ext)
    settings, first_layer_h = parse_gcode_header_config(gcode_path)

    checks: list[dict[str, Any]] = []

    # 1. support_ratio: WARN if support_mass_ratio > 0.5
    support_mass_ratio = stats.get("support_mass_ratio", 0.0)
    if support_mass_ratio > 0.5:
        checks.append({
            "id": "support_ratio",
            "status": "WARN",
            "detail": f"High support ratio: support mass is {support_mass_ratio:.2%} of model (threshold 50%)",
        })
    else:
        checks.append({
            "id": "support_ratio",
            "status": "PASS",
            "detail": f"Support mass ratio is {support_mass_ratio:.2%} (<= 50%)",
        })

    # 2. slicer_warnings: WARN if result.json / slice.log has warnings
    warn_text = find_slicer_warnings(job_dir, plate=plate)
    if warn_text:
        checks.append({
            "id": "slicer_warnings",
            "status": "WARN",
            "detail": warn_text,
        })
    else:
        checks.append({
            "id": "slicer_warnings",
            "status": "PASS",
            "detail": "No slicer warnings",
        })

    # 3. supports_on_model: XY grid 2 mm; WARN if > 0
    rest_area = calculate_supports_on_model(
        segs, first_layer_height=first_layer_h, cell_size=2.0
    )
    if rest_area > 0:
        checks.append({
            "id": "supports_on_model",
            "status": "WARN",
            "detail": f"Supports rest on model surfaces ({rest_area:.1f} mm²)",
        })
    else:
        checks.append({
            "id": "supports_on_model",
            "status": "PASS",
            "detail": "No supports resting on model surfaces",
        })

    # 4. non_flat_bottom: WARN if bottom gap > 30 mm² hanging 0.05–1.0 mm above bed
    bottom_gap_area = 0.0
    bottom_gap_range = None
    overhang_area_60 = 0.0
    aspect_ratio_z = 0.0

    job_info: dict[str, Any] = {}
    job_info_file = job_dir / "job_info.json"
    if job_info_file.is_file():
        try:
            job_info = json.loads(job_info_file.read_text(encoding="utf-8"))
            if "bottom_gap_area_mm2" in job_info:
                bottom_gap_area = float(job_info["bottom_gap_area_mm2"])
                bottom_gap_range = job_info.get("bottom_gap_range")
            if "overhang_area_60_mm2" in job_info:
                overhang_area_60 = float(job_info["overhang_area_60_mm2"])
            if "aspect_ratio_z" in job_info:
                aspect_ratio_z = float(job_info["aspect_ratio_z"])
            elif "aspect_ratio" in job_info:
                aspect_ratio_z = float(job_info["aspect_ratio"])

            an = job_info.get("analysis")
            if isinstance(an, dict):
                if not overhang_area_60 and "overhang_area_60_mm2" in an:
                    overhang_area_60 = float(an["overhang_area_60_mm2"])
                if not aspect_ratio_z and "aspect_ratio_z" in an:
                    aspect_ratio_z = float(an["aspect_ratio_z"])
                elif not aspect_ratio_z and "aspect_ratio" in an:
                    aspect_ratio_z = float(an["aspect_ratio"])
                if not bottom_gap_area and "bottom_gap_area_mm2" in an:
                    bottom_gap_area = float(an["bottom_gap_area_mm2"])
                    bottom_gap_range = an.get("bottom_gap_range")

            if "models" in job_info and (bottom_gap_area == 0.0 or overhang_area_60 == 0.0 or aspect_ratio_z == 0.0):
                from bambu_mcp.analysis import analyze_mesh, load_triangles

                tf = job_info.get("transform")
                for m in job_info.get("models", []):
                    m_path = m.get("path") if isinstance(m, dict) else str(m)
                    if m_path and Path(m_path).is_file():
                        tris = load_triangles(m_path, transform=tf)
                        mesh_an = analyze_mesh(tris)
                        area = float(mesh_an.get("bottom_gap_area_mm2", 0.0))
                        if area > bottom_gap_area:
                            bottom_gap_area = area
                            bottom_gap_range = mesh_an.get("bottom_gap_range")
                        area60 = float(mesh_an.get("overhang_area_60_mm2", 0.0))
                        if area60 > overhang_area_60:
                            overhang_area_60 = area60
                        arz = float(mesh_an.get("aspect_ratio_z", mesh_an.get("aspect_ratio", 0.0)))
                        if arz > aspect_ratio_z:
                            aspect_ratio_z = arz
        except Exception:
            pass

    if bottom_gap_area == 0.0 or overhang_area_60 == 0.0 or aspect_ratio_z == 0.0:
        for three_mf in list(job_dir.glob("*.3mf")) + list(job_dir.glob("*.stl")):
            try:
                from bambu_mcp.analysis import analyze_mesh, load_triangles

                tris = load_triangles(three_mf)
                mesh_an = analyze_mesh(tris)
                area = float(mesh_an.get("bottom_gap_area_mm2", 0.0))
                if area > bottom_gap_area:
                    bottom_gap_area = area
                    bottom_gap_range = mesh_an.get("bottom_gap_range")
                area60 = float(mesh_an.get("overhang_area_60_mm2", 0.0))
                if area60 > overhang_area_60:
                    overhang_area_60 = area60
                arz = float(mesh_an.get("aspect_ratio_z", mesh_an.get("aspect_ratio", 0.0)))
                if arz > aspect_ratio_z:
                    aspect_ratio_z = arz
            except Exception:
                pass

    if bottom_gap_area > 30.0:
        min_dz, max_dz = bottom_gap_range if bottom_gap_range else (0.05, 1.0)
        checks.append({
            "id": "non_flat_bottom",
            "status": "WARN",
            "detail": f"Non-flat bottom: {bottom_gap_area:.1f} mm² hangs {min_dz:.2f}–{max_dz:.2f} mm above bed",
        })
    else:
        checks.append({
            "id": "non_flat_bottom",
            "status": "PASS",
            "detail": "Bottom surface is flat",
        })

    # Profile & settings resolution
    profile = (
        job_info.get("profile")
        or job_info.get("process_overrides")
        or job_info.get("settings")
        or {}
    )

    enable_support = profile.get("enable_support")
    if enable_support is None:
        enable_support = settings.get("enable_support")

    brim_type = profile.get("brim_type") or settings.get("brim_type") or "no_brim"

    filament_type = (
        job_info.get("filament_type")
        or job_info.get("material")
        or profile.get("filament_type")
        or settings.get("filament_type")
        or ""
    )

    printer_model = (
        job_info.get("printer_model")
        or job_info.get("printer")
        or settings.get("printer_model")
        or "P2S"
    )

    bed_target = settings.get("bed_temp") or job_info.get("bed_temp")
    chamber_temp = job_info.get("chamber_temp") or job_info.get("chamber_temperature")
    is_chamber_hot = job_info.get("is_chamber_hot")

    # 5. check_overhangs: WARN if overhang_area_60_mm2 > 50.0 and enable_support is not True
    checks.append(check_overhangs(overhang_area_60, enable_support=enable_support))

    # 6. check_slender_stability: WARN if aspect_ratio_z > 5.0 and brim_type is 'no_brim'
    checks.append(check_slender_stability(aspect_ratio_z, brim_type=brim_type))

    # 7. check_heat_creep: INFO or WARN (if chamber hot) for PLA on enclosed printers with bed target >= 55°C
    checks.append(check_heat_creep(
        material=filament_type,
        printer_model=printer_model,
        bed_temp=bed_target,
        chamber_temp=chamber_temp,
        is_chamber_hot=is_chamber_hot,
    ))

    # 8. settings_summary: status INFO, never fails
    checks.append({
        "id": "settings_summary",
        "status": "INFO",
        "detail": settings,
        "settings": settings,
    })

    overall_status = "WARN" if any(c["status"] == "WARN" for c in checks) else "PASS"

    return {
        "status": overall_status,
        "checks": checks,
        "manual_checklist": list(MANUAL_CHECKLIST),
    }
