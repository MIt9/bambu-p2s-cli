"""G-code toolpath parser and matplotlib preview renderer for Bambu / Orca G-code."""

from __future__ import annotations

import io
import re
from pathlib import Path
from typing import Any

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt
from matplotlib.collections import LineCollection
from matplotlib.colors import Normalize
from mpl_toolkits.mplot3d.art3d import Line3DCollection

NUM_PATTERN = re.compile(r"([XYZE])(-?[\d.]+)")


def parse_gcode(
    gcode_path: str | Path,
) -> tuple[
    dict[str, list[tuple[tuple[float, float, float], tuple[float, float, float]]]],
    dict[str, float],
]:
    """Parse extruding segments and positive filament extrusion by feature from Bambu/Orca G-code.

    Features containing "support" -> "support"
    "brim" -> "brim"
    "custom" -> ignored (None)
    everything else -> "model"

    Returns:
        (segs, extrusion_mm)
        segs: dict with keys "model", "support", "brim" mapping to segment lines.
        extrusion_mm: dict with keys "model", "support", "brim" mapping to summed positive E (mm).
    """
    segs: dict[str, list[tuple[tuple[float, float, float], tuple[float, float, float]]]] = {
        "model": [],
        "support": [],
        "brim": [],
    }
    extrusion_mm: dict[str, float] = {
        "model": 0.0,
        "support": 0.0,
        "brim": 0.0,
    }
    x = y = z = 0.0
    feat: str | None = None
    relative_e = True
    last_e = 0.0

    with open(gcode_path, "r", encoding="utf-8", errors="replace") as f:
        for line in f:
            stripped = line.strip()
            if not stripped:
                continue

            if stripped.lower().startswith("; feature:"):
                f_name = stripped.split(":", 1)[1].strip().lower()
                if "support" in f_name:
                    feat = "support"
                elif "brim" in f_name:
                    feat = "brim"
                elif "custom" in f_name:
                    feat = None
                else:
                    feat = "model"
                continue

            clean_cmd = line.split(";", 1)[0].strip()
            if not clean_cmd:
                continue

            cmd_upper = clean_cmd.upper()
            if cmd_upper == "M82" or cmd_upper.startswith(("M82 ", "M82\t")):
                relative_e = False
                continue
            if cmd_upper == "M83" or cmd_upper.startswith(("M83 ", "M83\t")):
                relative_e = True
                continue
            if cmd_upper.startswith(("G92 ", "G92\t")) or cmd_upper == "G92":
                p = {k: float(v) for k, v in NUM_PATTERN.findall(clean_cmd)}
                if "E" in p:
                    last_e = p["E"]
                continue

            is_g1 = cmd_upper.startswith(("G1 ", "G1\t")) or cmd_upper == "G1"
            is_g0 = cmd_upper.startswith(("G0 ", "G0\t")) or cmd_upper == "G0"
            if not (is_g1 or is_g0):
                continue

            p = {k: float(v) for k, v in NUM_PATTERN.findall(clean_cmd)}
            nx = p.get("X", x)
            ny = p.get("Y", y)
            nz = p.get("Z", z)

            delta_e = 0.0
            if "E" in p:
                e_val = p["E"]
                if relative_e:
                    delta_e = e_val
                else:
                    delta_e = e_val - last_e
                    last_e = e_val

            # An extruding move = G1 with positive delta_e
            if is_g1 and feat is not None and delta_e > 0.0:
                extrusion_mm[feat] += delta_e
                if (nx, ny) != (x, y):
                    segs[feat].append(((x, y, z), (nx, ny, nz)))

            x, y, z = nx, ny, nz

    return segs, extrusion_mm


def compute_stats(
    segs: dict[str, list[tuple[tuple[float, float, float], tuple[float, float, float]]]]
    | tuple[dict[str, list], dict[str, float]],
    extrusion_mm: dict[str, float] | None = None,
) -> dict[str, Any]:
    """Compute summary statistics for parsed G-code segments and extrusion."""
    if isinstance(segs, tuple) and len(segs) == 2:
        segs_dict, ext = segs
        segs = segs_dict
        if extrusion_mm is None:
            extrusion_mm = ext

    segments = {k: len(segs.get(k, [])) for k in ("model", "support", "brim")}
    total_segments = sum(segments.values())
    support_ratio = float(segments["support"] / total_segments) if total_segments > 0 else 0.0

    all_zs = [pt[2] for k in segs for sg in segs[k] for pt in sg]
    supp_zs = [pt[2] for sg in segs.get("support", []) for pt in sg]

    max_z = float(max(all_zs)) if all_zs else 0.0
    support_max_z = float(max(supp_zs)) if supp_zs else 0.0

    ext_rounded = {
        k: round(float(extrusion_mm.get(k, 0.0)), 2) if extrusion_mm else 0.0
        for k in ("model", "support", "brim")
    }
    e_model = ext_rounded["model"]
    e_support = ext_rounded["support"]
    support_mass_ratio = round(e_support / e_model, 4) if e_model > 0 else 0.0

    return {
        "segments": segments,
        "support_ratio": support_ratio,
        "max_z": max_z,
        "support_max_z": support_max_z,
        "extrusion_mm": ext_rounded,
        "support_mass_ratio": support_mass_ratio,
    }


def render_gcode_preview(
    segs: dict[str, list[tuple[tuple[float, float, float], tuple[float, float, float]]]]
    | tuple[dict[str, list], dict[str, float]],
    dpi: int = 100,
) -> bytes:
    """Render 5 3D views + 1 2D support panel of toolpaths to PNG bytes.

    Views:
      1. 3D front-left (el 30, az -60)
      2. 3D back-right (el 30, az 120)
      3. front XZ (el 0, az -90)
      4. side YZ (el 0, az 0)
      5. top XY (el 90, az -90)
      6. 2D top view of supports coloured by height (viridis) + 1st layer model in grey
    """
    if isinstance(segs, tuple) and len(segs) == 2:
        segs = segs[0]
    colors = {
        "model": (0.6, 0.6, 0.6, 0.15),
        "support": (0.9, 0.1, 0.1, 0.5),
        "brim": (0.2, 0.4, 0.9, 0.3),
    }

    fig = plt.figure(figsize=(20, 14))
    views = [
        (30, -60, "3D front-left"),
        (30, 120, "3D back-right"),
        (0, -90, "front (XZ)"),
        (0, 0, "side (YZ)"),
        (90, -90, "top (XY)"),
    ]

    allp = [pt for k in segs for sg in segs[k] for pt in sg]
    if allp:
        xs = [pt[0] for pt in allp]
        ys = [pt[1] for pt in allp]
        zs = [pt[2] for pt in allp]
        min_x, max_x = min(xs), max(xs)
        min_y, max_y = min(ys), max(ys)
        min_z, max_z = 0.0, max(zs)
    else:
        min_x, max_x = 0.0, 1.0
        min_y, max_y = 0.0, 1.0
        min_z, max_z = 0.0, 1.0

    dx = max_x - min_x
    dy = max_y - min_y
    dz = max_z - min_z
    if dx <= 0:
        dx = 1.0
    if dy <= 0:
        dy = 1.0
    if dz <= 0:
        dz = 1.0

    # Decimate model segments if needed for speed (keep supports complete)
    disp_segs = {
        "model": segs.get("model", [])[::2],
        "brim": segs.get("brim", []),
        "support": segs.get("support", []),
    }

    try:
        for i, (el, az, title) in enumerate(views):
            ax = fig.add_subplot(2, 3, i + 1, projection="3d")
            for k in ("model", "brim", "support"):
                s = disp_segs[k]
                if s:
                    ax.add_collection3d(Line3DCollection(s, colors=[colors[k]], linewidths=0.3))
            ax.set_xlim(min_x, max_x)
            ax.set_ylim(min_y, max_y)
            ax.set_zlim(min_z, max_z)
            ax.set_box_aspect((dx, dy, dz))
            ax.view_init(el, az)
            ax.set_title(title)

        ax2d = fig.add_subplot(2, 3, 6)
        has_supports = bool(segs.get("support"))
        if has_supports:
            supp_lines = [((a[0], a[1]), (b[0], b[1])) for a, b in segs["support"]]
            supp_z = [a[2] for a, b in segs["support"]]
            norm = Normalize(vmin=0, vmax=max_z if max_z > 0 else 1.0)
            cmap = plt.cm.viridis
            colors_supp = cmap(norm(supp_z))
            lc_supp = LineCollection(supp_lines, colors=colors_supp, linewidths=0.3)
            ax2d.add_collection(lc_supp)

        first_layer_model = [
            ((a[0], a[1]), (b[0], b[1]))
            for a, b in segs.get("model", [])[::4]
            if a[2] < 0.25
        ]
        if first_layer_model:
            lc_model = LineCollection(first_layer_model, colors="grey", linewidths=0.2)
            ax2d.add_collection(lc_model)

        if allp:
            ax2d.set_xlim(min_x, max_x)
            ax2d.set_ylim(min_y, max_y)
        else:
            ax2d.set_xlim(0, 1)
            ax2d.set_ylim(0, 1)

        ax2d.set_aspect("equal")
        if has_supports:
            ax2d.set_title("supports top view (colour = height), grey = 1st layer")
        else:
            ax2d.set_title("no supports")

        plt.tight_layout()
        buf = io.BytesIO()
        plt.savefig(buf, format="png", dpi=dpi)
        return buf.getvalue()
    finally:
        plt.close(fig)


def generate_gcode_preview(gcode_path: str | Path, dpi: int = 100) -> tuple[bytes, dict[str, Any]]:
    """Parse G-code file, compute statistics, and render preview PNG."""
    segs, extrusion_mm = parse_gcode(gcode_path)
    stats = compute_stats(segs, extrusion_mm=extrusion_mm)
    png_bytes = render_gcode_preview(segs, dpi=dpi)
    return png_bytes, stats
