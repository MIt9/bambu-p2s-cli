"""Pre-print printability analysis and settings recommendation for Bambu Lab P2S.

Pure standard-library module: parses .stl, .3mf, and .obj meshes,
evaluates build volume, bed adhesion contact, overhangs, and provides
process override recommendations for Bambu Studio.
"""

from __future__ import annotations

import math
from pathlib import Path
import struct
from typing import Any
import xml.etree.ElementTree as ET
import zipfile

# ponytail: first guesses to be tuned by the learning loop
OVERHANG_RATIO_SUPPORT_THRESHOLD = 0.02
OVERHANG_AREA_SUPPORT_THRESHOLD_MM2 = 25.0
OVERHANG_RATIO_HEAVY_THRESHOLD = 0.25
OVERHANG_RATIO_MEDIUM_CONFIDENCE = 0.10
BED_CONTACT_MIN_AREA_MM2 = 1.0
BED_CONTACT_MIN_RATIO = 0.05
CONTACT_RATIO_BRIM_THRESHOLD = 0.3
CONTACT_RATIO_WARPING_FILAMENT_THRESHOLD = 0.5
ASPECT_RATIO_BRIM_THRESHOLD = 3.0
ASPECT_RATIO_TALL_THRESHOLD = 5.0
BRIM_WIDTH_DEFAULT = 5.0
BRIM_WIDTH_TALL = 8.0
WALL_LOOPS_TALL = 3
ORIENTATION_MIN_CONTACT_FRACTION = 0.1
WARPING_FILAMENT_TYPES = ("PETG", "ABS", "ASA", "PC")


def _transform_vertex(
    x: float,
    y: float,
    z: float,
    scale: float = 1.0,
    rx: float = 0.0,
    ry: float = 0.0,
    rz: float = 0.0,
) -> tuple[float, float, float]:
    """Apply uniform scaling and rotations around X, Y, Z to a 3D vertex."""
    if scale != 1.0:
        x *= scale
        y *= scale
        z *= scale
    if rx:
        rad = math.radians(rx)
        c, s = math.cos(rad), math.sin(rad)
        y, z = y * c - z * s, y * s + z * c
    if ry:
        rad = math.radians(ry)
        c, s = math.cos(rad), math.sin(rad)
        x, z = x * c + z * s, -x * s + z * c
    if rz:
        rad = math.radians(rz)
        c, s = math.cos(rad), math.sin(rad)
        x, y = x * c - y * s, x * s + y * c
    return x, y, z


def load_triangles(
    path: str | Path,
    transform: dict[str, Any] | None = None,
) -> list[tuple[tuple[float, float, float], tuple[float, float, float], tuple[float, float, float]]]:
    """Load mesh triangles from .stl (binary or ASCII), .3mf, or .obj file.

    Applies any optional uniform scale or rotations (rotate_x, rotate_y, rotate_z).
    Raises ValueError for unsupported formats (.step/.stp) or invalid geometry.
    Note for .3mf: raw mesh coordinates are extracted from 3D/*.model; complex
    build-item transforms are not applied.
    """
    p = Path(path).resolve()
    ext = p.suffix.lower()

    if ext in (".step", ".stp"):
        raise ValueError(
            "CAD kernel required (.step and .stp files not supported without slicing engine)"
        )

    triangles: list[
        tuple[
            tuple[float, float, float],
            tuple[float, float, float],
            tuple[float, float, float],
        ]
    ] = []

    if ext == ".stl":
        file_size = p.stat().st_size
        is_binary = False
        if file_size >= 84:
            with p.open("rb") as f:
                f.seek(80)
                n_header = struct.unpack("<I", f.read(4))[0]
            if file_size == 84 + 50 * n_header:
                is_binary = True
                with p.open("rb") as f:
                    f.seek(84)
                    for _ in range(n_header):
                        data = f.read(50)
                        if len(data) < 50:
                            break
                        v = struct.unpack("<9f", data[12:48])
                        triangles.append(
                            (
                                (v[0], v[1], v[2]),
                                (v[3], v[4], v[5]),
                                (v[6], v[7], v[8]),
                            )
                        )

        if not is_binary:
            current_verts: list[tuple[float, float, float]] = []
            with p.open("r", encoding="utf-8", errors="replace") as f:
                for line in f:
                    line_str = line.strip()
                    if not line_str:
                        continue
                    lower_line = line_str.lower()
                    if lower_line.startswith("vertex"):
                        parts = line_str.split()
                        if len(parts) >= 4:
                            try:
                                current_verts.append(
                                    (
                                        float(parts[1]),
                                        float(parts[2]),
                                        float(parts[3]),
                                    )
                                )
                            except ValueError:
                                pass
                    elif lower_line.startswith("endfacet"):
                        if len(current_verts) >= 3:
                            for i in range(1, len(current_verts) - 1):
                                triangles.append(
                                    (
                                        current_verts[0],
                                        current_verts[i],
                                        current_verts[i + 1],
                                    )
                                )
                        current_verts = []

    elif ext == ".3mf":
        with zipfile.ZipFile(p, "r") as archive:
            model_entries = [
                name
                for name in archive.namelist()
                if (name.startswith("3D/") or name.startswith("/3D/"))
                and name.endswith(".model")
            ]
            for name in model_entries:
                xml_data = archive.read(name)
                root = ET.fromstring(xml_data)
                for elem in root.iter():
                    tag = elem.tag.split("}")[-1] if "}" in elem.tag else elem.tag
                    if tag == "mesh":
                        mesh_verts: list[tuple[float, float, float]] = []
                        for child in elem:
                            ctag = (
                                child.tag.split("}")[-1]
                                if "}" in child.tag
                                else child.tag
                            )
                            if ctag == "vertices":
                                for v in child:
                                    vtag = (
                                        v.tag.split("}")[-1]
                                        if "}" in v.tag
                                        else v.tag
                                    )
                                    if vtag == "vertex":
                                        attrib = v.attrib
                                        if (
                                            "x" in attrib
                                            and "y" in attrib
                                            and "z" in attrib
                                        ):
                                            try:
                                                mesh_verts.append(
                                                    (
                                                        float(attrib["x"]),
                                                        float(attrib["y"]),
                                                        float(attrib["z"]),
                                                    )
                                                )
                                            except ValueError:
                                                pass
                            elif ctag == "triangles":
                                for t in child:
                                    ttag = (
                                        t.tag.split("}")[-1]
                                        if "}" in t.tag
                                        else t.tag
                                    )
                                    if ttag == "triangle":
                                        attrib = t.attrib
                                        if (
                                            "v1" in attrib
                                            and "v2" in attrib
                                            and "v3" in attrib
                                        ):
                                            try:
                                                v1 = int(attrib["v1"])
                                                v2 = int(attrib["v2"])
                                                v3 = int(attrib["v3"])
                                                if (
                                                    0 <= v1 < len(mesh_verts)
                                                    and 0 <= v2 < len(mesh_verts)
                                                    and 0 <= v3 < len(mesh_verts)
                                                ):
                                                    triangles.append(
                                                        (
                                                            mesh_verts[v1],
                                                            mesh_verts[v2],
                                                            mesh_verts[v3],
                                                        )
                                                    )
                                            except ValueError:
                                                pass

    elif ext == ".obj":
        verts: list[tuple[float, float, float]] = []
        with p.open("r", encoding="utf-8", errors="replace") as f:
            for line in f:
                line_str = line.strip()
                if not line_str or line_str.startswith("#"):
                    continue
                parts = line_str.split()
                if parts[0] == "v" and len(parts) >= 4:
                    try:
                        verts.append(
                            (float(parts[1]), float(parts[2]), float(parts[3]))
                        )
                    except ValueError:
                        pass
                elif parts[0] == "f" and len(parts) >= 4:
                    face_idx: list[int] = []
                    for token in parts[1:]:
                        v_str = token.split("/")[0]
                        if not v_str:
                            continue
                        try:
                            idx = int(v_str)
                        except ValueError:
                            continue
                        if idx < 0:
                            idx = len(verts) + idx
                        else:
                            idx = idx - 1
                        if 0 <= idx < len(verts):
                            face_idx.append(idx)
                    for i in range(1, len(face_idx) - 1):
                        triangles.append(
                            (
                                verts[face_idx[0]],
                                verts[face_idx[i]],
                                verts[face_idx[i + 1]],
                            )
                        )
    else:
        raise ValueError(
            f"Unsupported format {ext!r}. Allowed: .stl, .3mf, .obj"
        )

    scale = float(transform.get("scale", 1.0)) if transform else 1.0
    rx = float(transform.get("rotate_x", 0.0)) if transform else 0.0
    ry = float(transform.get("rotate_y", 0.0)) if transform else 0.0
    rz = float(transform.get("rotate_z", 0.0)) if transform else 0.0
    apply_tf = bool(
        transform and (scale != 1.0 or rx != 0.0 or ry != 0.0 or rz != 0.0)
    )

    if apply_tf:
        transformed: list[
            tuple[
                tuple[float, float, float],
                tuple[float, float, float],
                tuple[float, float, float],
            ]
        ] = []
        for v0, v1, v2 in triangles:
            t0 = _transform_vertex(
                v0[0], v0[1], v0[2], scale=scale, rx=rx, ry=ry, rz=rz
            )
            t1 = _transform_vertex(
                v1[0], v1[1], v1[2], scale=scale, rx=rx, ry=ry, rz=rz
            )
            t2 = _transform_vertex(
                v2[0], v2[1], v2[2], scale=scale, rx=rx, ry=ry, rz=rz
            )
            transformed.append((t0, t1, t2))
        return transformed

    return triangles


def analyze_mesh(
    triangles: list[
        tuple[
            tuple[float, float, float],
            tuple[float, float, float],
            tuple[float, float, float],
        ]
    ],
    overhang_angle: float = 45.0,
) -> dict[str, Any]:
    """Analyze 3D triangular mesh for printability on Bambu Lab P2S (bed 256x256x256 mm).

    Calculates bounding box dimensions, volume, surface area, bed contact area,
    footprint, aspect ratio, and overhang area.

    Overhang convention:
        Standard slicer convention: a face is considered an overhang if the angle
        between its outward normal and -Z is less than (90 - overhang_angle) degrees,
        which equates to:
            -normal_z > cos(radians(90 - overhang_angle)) = sin(radians(overhang_angle)).
        Triangles on the bed (within 0.05 mm of min_z with normal_z < -0.99) are excluded
        from overhangs.
    """
    if not triangles:
        return {
            "size": {"x": 0.0, "y": 0.0, "z": 0.0},
            "triangle_count": 0,
            "volume_mm3": 0.0,
            "surface_area_mm2": 0.0,
            "bed_contact_area_mm2": 0.0,
            "footprint_area_mm2": 0.0,
            "contact_ratio": 0.0,
            "overhang_area_mm2": 0.0,
            "overhang_area_60_mm2": 0.0,
            "overhang_ratio": 0.0,
            "aspect_ratio": 0.0,
            "aspect_ratio_z": 0.0,
            "fits_bed": True,
            "bottom_gap_area_mm2": 0.0,
            "bottom_gap_range": None,
        }

    min_x = min_y = min_z = float("inf")
    max_x = max_y = max_z = float("-inf")

    for v0, v1, v2 in triangles:
        for v in (v0, v1, v2):
            x, y, z = v[0], v[1], v[2]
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

    dx = max(0.0, max_x - min_x)
    dy = max(0.0, max_y - min_y)
    dz = max(0.0, max_z - min_z)

    total_surface_area = 0.0
    signed_volume = 0.0
    bed_contact_area = 0.0
    overhang_area = 0.0
    overhang_area_60 = 0.0
    bottom_gap_area = 0.0
    min_gap_dz = float("inf")
    max_gap_dz = float("-inf")

    sin_overhang = math.sin(math.radians(overhang_angle))

    for v0, v1, v2 in triangles:
        # Cross product e1 x e2
        e1x = v1[0] - v0[0]
        e1y = v1[1] - v0[1]
        e1z = v1[2] - v0[2]

        e2x = v2[0] - v0[0]
        e2y = v2[1] - v0[1]
        e2z = v2[2] - v0[2]

        cx = e1y * e2z - e1z * e2y
        cy = e1z * e2x - e1x * e2z
        cz = e1x * e2y - e1y * e2x

        c_len = math.sqrt(cx * cx + cy * cy + cz * cz)
        tri_area = 0.5 * c_len

        # Signed volume tetrahedron with origin: det(v0, v1, v2) / 6
        det = (
            v0[0] * (v1[1] * v2[2] - v1[2] * v2[1])
            + v0[1] * (v1[2] * v2[0] - v1[0] * v2[2])
            + v0[2] * (v1[0] * v2[1] - v1[1] * v2[0])
        )
        signed_volume += det / 6.0

        if c_len < 1e-12:
            # Degenerate zero-area triangle: ignore for normals and areas
            continue

        total_surface_area += tri_area

        nz = cz / c_len
        centroid_z = (v0[2] + v1[2] + v2[2]) / 3.0
        dz_from_min = centroid_z - min_z

        # Bottom gap: downward-facing triangles (nz < -0.5) whose centroid is 0.05 < dz <= 1.0 mm above bed
        if (nz < -0.5) and (0.05 < dz_from_min <= 1.0):
            bottom_gap_area += tri_area
            if dz_from_min < min_gap_dz:
                min_gap_dz = dz_from_min
            if dz_from_min > max_gap_dz:
                max_gap_dz = dz_from_min

        # Bed contact: downward-facing triangles (normal z < -0.99) lying within 0.05 mm of min z
        is_bed = (nz < -0.99) and (
            v0[2] <= min_z + 0.05
            and v1[2] <= min_z + 0.05
            and v2[2] <= min_z + 0.05
        )
        if is_bed:
            bed_contact_area += tri_area
        else:
            # Overhang: downward-facing triangles NOT on the bed (z above min_z + 0.05)
            # whose angle from vertical exceeds overhang_angle
            if (centroid_z > min_z + 0.05) and (-nz > sin_overhang):
                overhang_area += tri_area

        # Steep overhang (>60° relative to bed, face normal nz < -0.5)
        # Only count faces suspended above z_min + 0.5 mm
        if (centroid_z > min_z + 0.5) and (nz < -0.5):
            overhang_area_60 += tri_area

    volume_mm3 = abs(signed_volume)
    footprint_area = dx * dy
    contact_ratio = (
        (bed_contact_area / footprint_area) if footprint_area > 0 else 0.0
    )
    overhang_ratio = (
        (overhang_area / total_surface_area) if total_surface_area > 0 else 0.0
    )
    min_xy = min(dx, dy)
    aspect_ratio = (dz / min_xy) if min_xy > 0 else 0.0
    fits_bed = bool(dx <= 256.0 and dy <= 256.0 and dz <= 256.0)

    has_bottom_gap = bottom_gap_area > 30.0
    bottom_gap_range = (
        (round(min_gap_dz, 2), round(max_gap_dz, 2))
        if has_bottom_gap and min_gap_dz <= max_gap_dz
        else None
    )

    return {
        "size": {"x": round(dx, 4), "y": round(dy, 4), "z": round(dz, 4)},
        "triangle_count": len(triangles),
        "volume_mm3": round(volume_mm3, 2),
        "surface_area_mm2": round(total_surface_area, 2),
        "bed_contact_area_mm2": round(bed_contact_area, 2),
        "footprint_area_mm2": round(footprint_area, 2),
        "contact_ratio": round(contact_ratio, 4),
        "overhang_area_mm2": round(overhang_area, 2),
        "overhang_area_60_mm2": round(overhang_area_60, 2),
        "overhang_ratio": round(overhang_ratio, 4),
        "aspect_ratio": round(aspect_ratio, 4),
        "aspect_ratio_z": round(aspect_ratio, 4),
        "fits_bed": fits_bed,
        "bottom_gap_area_mm2": round(bottom_gap_area, 2),
        "bottom_gap_range": bottom_gap_range,
    }


AXIS_ORIENTATIONS: list[tuple[dict[str, Any], float, float]] = [
    ({}, 0.0, 0.0),
    ({"rotate_x": 180}, 180.0, 0.0),
    ({"rotate_x": 90}, 90.0, 0.0),
    ({"rotate_x": -90}, -90.0, 0.0),
    ({"rotate_y": 90}, 0.0, 90.0),
    ({"rotate_y": -90}, 0.0, -90.0),
]


def compute_orientation_candidates(
    triangles: list[
        tuple[
            tuple[float, float, float],
            tuple[float, float, float],
            tuple[float, float, float],
        ]
    ],
    overhang_angle: float = 45.0,
    as_is_analysis: dict[str, Any] | None = None,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Compute overhang and bed contact area for 6 axis-aligned orientations.

    Orientations tested:
      1. as-is (empty transform {})
      2. rotate_x 180
      3. rotate_x +90
      4. rotate_x -90
      5. rotate_y +90
      6. rotate_y -90

    Args:
        triangles: Base mesh triangles.
        overhang_angle: Overhang angle threshold in degrees (default: 45.0).
        as_is_analysis: Optional pre-computed analysis dict for the as-is mesh.

    Returns:
        tuple (orientation_candidates, best_orientation) where candidates
        prefer bases of at least 1 mm² and 10% of the largest available base,
        then lower overhang area and larger bed contact. This is a geometric
        shortlist; the Telegram workflow compares actual sliced supports.
    """
    candidates: list[dict[str, Any]] = []

    for tf_dict, rx, ry in AXIS_ORIENTATIONS:
        if not tf_dict and as_is_analysis is not None:
            cand_analysis = as_is_analysis
        elif rx == 0.0 and ry == 0.0:
            cand_analysis = analyze_mesh(triangles, overhang_angle=overhang_angle)
        else:
            rotated = [
                (
                    _transform_vertex(v0[0], v0[1], v0[2], rx=rx, ry=ry),
                    _transform_vertex(v1[0], v1[1], v1[2], rx=rx, ry=ry),
                    _transform_vertex(v2[0], v2[1], v2[2], rx=rx, ry=ry),
                )
                for v0, v1, v2 in triangles
            ]
            cand_analysis = analyze_mesh(rotated, overhang_angle=overhang_angle)

        candidates.append(
            {
                "transform": dict(tf_dict),
                "overhang_area_mm2": cand_analysis["overhang_area_mm2"],
                "bed_contact_area_mm2": cand_analysis["bed_contact_area_mm2"],
                "height_mm": cand_analysis["size"]["z"],
                "fits_bed": cand_analysis["fits_bed"],
            }
        )

    largest_base = max((c["bed_contact_area_mm2"] for c in candidates if c["fits_bed"]), default=0.0)
    contact_floor = max(BED_CONTACT_MIN_AREA_MM2, largest_base * ORIENTATION_MIN_CONTACT_FRACTION)
    for candidate in candidates:
        candidate["stable_base"] = (candidate["fits_bed"]
                                    and candidate["bed_contact_area_mm2"] >= contact_floor)
    candidates.sort(
        # Reject a thin edge too when a substantially wider base is available.
        key=lambda item: (not item["stable_base"],
                          item["overhang_area_mm2"], -item["bed_contact_area_mm2"])
    )
    best_orientation = candidates[0]
    return candidates, best_orientation


def recommend(
    analysis: dict[str, Any],
    filament_type: str | None = None,
    printer_model: str | None = None,
    bed_temperature: float | int | None = None,
) -> dict[str, Any]:
    """Recommend Bambu Studio print process overrides based on mesh analysis.

    Returns:
        Dict with 'process_overrides', 'explanations', 'ask_human',
        'ask_reasons', and 'confidence'.
    """
    process_overrides: dict[str, Any] = {}
    explanations: list[str] = []

    overhang_area = float(analysis.get("overhang_area_mm2", 0.0))
    overhang_ratio = float(analysis.get("overhang_ratio", 0.0))
    overhang_area_60 = float(analysis.get("overhang_area_60_mm2", 0.0))
    contact_ratio = float(analysis.get("contact_ratio", 0.0))
    bed_contact_area = float(analysis.get("bed_contact_area_mm2", 0.0))
    has_explicit_aspect_ratio = "aspect_ratio" in analysis
    aspect_ratio_z = float(analysis.get("aspect_ratio_z", analysis.get("aspect_ratio", 0.0)))
    aspect_ratio = float(analysis.get("aspect_ratio", 0.0))
    fits_bed = bool(analysis.get("fits_bed", True))

    # Support recommendation
    if overhang_area_60 > 50.0:
        process_overrides["enable_support"] = True
        process_overrides["support_type"] = "tree(auto)"
        process_overrides["support_on_build_plate_only"] = True
        process_overrides["support_threshold_angle"] = 60
        explanations.append(
            f"Steep overhang area {overhang_area_60:.1f} mm² (>60°) requires support; "
            "enabled tree(auto) supports with 60° threshold angle"
        )
    elif overhang_area > 0 and (overhang_ratio >= OVERHANG_RATIO_SUPPORT_THRESHOLD
                             or overhang_area >= OVERHANG_AREA_SUPPORT_THRESHOLD_MM2):
        process_overrides["enable_support"] = True
        process_overrides["support_type"] = "tree(auto)"
        process_overrides["support_on_build_plate_only"] = True
        explanations.append(
            f"Overhang area {overhang_area:.1f} mm² ({overhang_ratio * 100:.1f}% of surface) "
            "requires support; enabled tree(auto) supports on build plate only"
        )
    elif overhang_area > 0 and overhang_ratio < OVERHANG_RATIO_SUPPORT_THRESHOLD:
        explanations.append("small overhangs, printable without supports")

    # Brim recommendation
    is_warping_filament = False
    if filament_type:
        ft_upper = filament_type.upper()
        if any(w in ft_upper for w in WARPING_FILAMENT_TYPES):
            is_warping_filament = True

    needs_outer_brim = (
        aspect_ratio_z > ASPECT_RATIO_TALL_THRESHOLD
        or contact_ratio < CONTACT_RATIO_BRIM_THRESHOLD
        or aspect_ratio > ASPECT_RATIO_BRIM_THRESHOLD
        or (
            is_warping_filament
            and contact_ratio < CONTACT_RATIO_WARPING_FILAMENT_THRESHOLD
        )
    )

    if needs_outer_brim:
        process_overrides["brim_type"] = "outer_only"
        if has_explicit_aspect_ratio and aspect_ratio > ASPECT_RATIO_TALL_THRESHOLD:
            brim_w = BRIM_WIDTH_TALL
        else:
            brim_w = BRIM_WIDTH_DEFAULT
        process_overrides["brim_width"] = float(brim_w)
        explanations.append(
            f"Low bed contact ({contact_ratio:.2f}) or high aspect ratio ({max(aspect_ratio, aspect_ratio_z):.2f}); "
            f"set outer_only brim ({brim_w} mm)"
        )
    else:
        process_overrides["brim_type"] = "auto_brim"

    # Wall loops recommendation
    if aspect_ratio > ASPECT_RATIO_TALL_THRESHOLD or aspect_ratio_z > ASPECT_RATIO_TALL_THRESHOLD:
        process_overrides["wall_loops"] = WALL_LOOPS_TALL
        explanations.append(
            "Aspect ratio > 5: increased wall loops to 3 for stiffness"
        )

    # PETG smart profile for Textured PEI
    if filament_type and "PETG" in filament_type.upper():
        process_overrides["sparse_infill_pattern"] = "gyroid"
        process_overrides["reduce_crossing_wall"] = True
        process_overrides["max_detour_length"] = 300
        explanations.append(
            "PETG на Textured PEI: заповнення Gyroid проти усадки, обхід стінок проти стрингінгу."
        )

    # Confidence calculation
    has_no_flat_base = (
        contact_ratio < BED_CONTACT_MIN_RATIO
        or bed_contact_area < BED_CONTACT_MIN_AREA_MM2
    )
    if has_no_flat_base or not fits_bed:
        confidence = "low"
    elif (
        overhang_ratio > OVERHANG_RATIO_MEDIUM_CONFIDENCE
        or aspect_ratio > ASPECT_RATIO_TALL_THRESHOLD
    ):
        confidence = "medium"
    else:
        confidence = "high"

    # Ask human reasons
    ask_reasons: list[str] = []
    if not fits_bed:
        ask_reasons.append("model does not fit bed — rotate/scale needed")
    if overhang_ratio > OVERHANG_RATIO_HEAVY_THRESHOLD:
        ask_reasons.append(
            "heavy supports, may scar visible surfaces — consider reorienting"
        )
    if has_no_flat_base:
        ask_reasons.append(
            "almost no flat base — reorientation recommended"
        )

    # Bottom gap check (non-flat bottom defect protection)
    bottom_gap_area = float(analysis.get("bottom_gap_area_mm2", 0.0))
    bottom_gap_range = analysis.get("bottom_gap_range")
    if bottom_gap_area > 30.0:
        if bottom_gap_range and len(bottom_gap_range) == 2:
            min_dz, max_dz = bottom_gap_range
        else:
            min_dz, max_dz = 0.05, 1.0
        gap_msg = (
            f"Нижня грань деталі не пласка ({bottom_gap_area:.1f} мм² висить на "
            f"{min_dz:.2f}–{max_dz:.2f} мм над столом). Перший шар провисне. "
            "Рекомендується зрізати низ або переорієнтувати деталь."
        )
        explanations.append(gap_msg)
        ask_reasons.append(gap_msg)

    ask_human = bool(ask_reasons or confidence == "low" or bottom_gap_area > 30.0)

    applied_calib: dict[str, Any] = {}
    if filament_type:
        try:
            from .server import find_calibration_for_preset, load_calibration_overrides
            calib_map = load_calibration_overrides()
            calib = find_calibration_for_preset(filament_type, calib_map)
            if calib:
                applied_calib = calib
                notes = []
                if "filament_flow_ratio" in calib:
                    notes.append(f"Flow: {calib['filament_flow_ratio']}")
                if "k_value" in calib:
                    notes.append(f"K-Factor: {calib['k_value']}")
                if "hot_plate_temp" in calib:
                    notes.append(f"Стіл: {calib['hot_plate_temp']}°C")
                if "nozzle_temperature" in calib:
                    notes.append(f"Сопло: {calib['nozzle_temperature']}°C")
                if "overhang_fan_speed" in calib:
                    notes.append(f"Обдув нависань: {calib['overhang_fan_speed']}%")
                if "filament_bridge_speed" in calib:
                    notes.append(f"Мости: {calib['filament_bridge_speed']} мм/с")
                if notes:
                    explanations.append(f"Застосовано збережені калібрувальні оверрайди для {filament_type} ({', '.join(notes)}).")
        except Exception:
            pass

    # PLA heat creep check on enclosed printers (P2S / X1C)
    ft_check = filament_type or analysis.get("filament_type") or analysis.get("material")
    is_pla = bool(ft_check and "PLA" in str(ft_check).upper())
    pm_check = printer_model or analysis.get("printer_model") or analysis.get("printer") or "P2S"
    is_enclosed = not any(o in str(pm_check).upper() for o in ("A1", "OPEN"))
    bed_temp_val = bed_temperature if bed_temperature is not None else analysis.get("bed_temperature")
    if bed_temp_val is None:
        bed_temp_val = analysis.get("bed_temp")
    if bed_temp_val is None and applied_calib.get("hot_plate_temp"):
        bed_temp_val = applied_calib.get("hot_plate_temp")

    heat_creep_warning = None
    if is_pla and is_enclosed and bed_temp_val is not None:
        try:
            bt_float = float(bed_temp_val)
            if bt_float >= 55.0:
                heat_creep_warning = (
                    f"PLA on enclosed printer ({pm_check}) with bed temperature {bt_float:.0f}°C (>= 55°C): "
                    "open the top glass canopy or front door to prevent heat creep in the extruder cold zone."
                )
                explanations.append(heat_creep_warning)
        except (ValueError, TypeError):
            pass

    result: dict[str, Any] = {
        "process_overrides": process_overrides,
        "calibration_overrides": applied_calib,
        "explanations": explanations,
        "ask_human": ask_human,
        "ask_reasons": ask_reasons,
        "confidence": confidence,
    }
    if heat_creep_warning:
        result["heat_creep_warning"] = heat_creep_warning
    return result
