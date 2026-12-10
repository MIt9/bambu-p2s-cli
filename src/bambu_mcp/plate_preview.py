"""Deterministic STL placement, a matching 3MF, and a pre-slice plate PNG.

The preview and exported model use the same transformed vertices and offsets.
Slice the returned 3MF with arrange=False and orient=False to preserve placement.
This is a mesh view, not a prediction of supports or generated toolpaths.
"""

from __future__ import annotations

from dataclasses import dataclass
import io
import math
from pathlib import Path
import re
import struct
import threading
from typing import Any
import xml.etree.ElementTree as ET
import zipfile

from .analysis import load_triangles

BED_SIZE = 256.0
BED_MARGIN = 5.0
COPY_GAP = 10.0
MAX_FILE_BYTES = 20 * 1024 * 1024
MAX_TRIANGLES = 100_000
_RENDER_LOCK = threading.Lock()
_MODEL_NS = "http://schemas.microsoft.com/3dmanufacturing/core/2015/02"
Vertex = tuple[float, float, float]
Triangle = tuple[Vertex, Vertex, Vertex]


@dataclass
class PlateMesh:
    triangles: list[Triangle]
    offsets: list[Vertex]
    size: Vertex


def _validate_transform(transform: dict[str, Any] | None) -> dict[str, Any]:
    values = dict(transform or {})
    unknown = set(values) - {"scale", "rotate_x", "rotate_y", "rotate_z", "copies", "orient", "arrange"}
    if unknown:
        raise ValueError("Unsupported plate transformation")
    if values.get("orient", False) is not False:
        raise ValueError("Automatic orientation must be resolved before plate preview")
    if "arrange" in values and not isinstance(values["arrange"], bool):
        raise ValueError("arrange must be boolean")
    for key in ("scale", "rotate_x", "rotate_y", "rotate_z"):
        if key not in values:
            continue
        value = values[key]
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
            raise ValueError(f"Invalid {key}")
        if key == "scale" and not 0 < value <= 10:
            raise ValueError("scale must be greater than 0 and at most 10")
        if key != "scale" and not -360 <= value <= 360:
            raise ValueError("Rotation must be within -360..360 degrees")
    copies = values.get("copies", 1)
    if isinstance(copies, bool) or not isinstance(copies, int) or copies not in (1, 2, 4):
        raise ValueError("Supported copy counts: 1, 2, 4")
    return values


def _check_stl_budget(path: Path) -> None:
    if path.suffix.lower() != ".stl":
        raise ValueError("Plate preparation currently supports STL only")
    size = path.stat().st_size
    if size > MAX_FILE_BYTES:
        raise ValueError("STL exceeds the 20 MiB limit")
    if size >= 84:
        with path.open("rb") as stream:
            stream.seek(80)
            count = struct.unpack("<I", stream.read(4))[0]
        if size == 84 + 50 * count:
            if count > MAX_TRIANGLES:
                raise ValueError("STL exceeds the 100000 triangle limit")
            return
    # Bound ASCII vertex work before the general parser allocates triangles.
    vertices = facets = facet_vertices = 0
    with path.open("rb") as stream:
        for line in stream:
            if len(line) > 4096:
                raise ValueError("Invalid STL: excessively long line")
            if line.lstrip().lower().startswith(b"vertex"):
                vertices += 1
                facet_vertices += 1
                if vertices > MAX_TRIANGLES * 3:
                    raise ValueError("STL exceeds the 100000 triangle limit")
                if facet_vertices > 3:
                    raise ValueError("Invalid STL: a facet must contain exactly three vertices")
            elif line.lstrip().lower().startswith(b"endfacet"):
                if facet_vertices != 3:
                    raise ValueError("Invalid STL: a facet must contain exactly three vertices")
                facet_vertices = 0
                facets += 1
                if facets > MAX_TRIANGLES:
                    raise ValueError("STL exceeds the 100000 triangle limit")


def load_preview_triangles(model_path: str | Path, transform: dict[str, Any] | None = None) -> list[Triangle]:
    """Load at most 20 MiB/100000 triangles and reject non-finite mesh coordinates."""
    values = _validate_transform(transform)
    path = Path(model_path)
    _check_stl_budget(path)
    triangles = load_triangles(path, transform=values)
    if not triangles or len(triangles) > MAX_TRIANGLES:
        raise ValueError("STL is empty or exceeds the 100000 triangle limit")
    for triangle in triangles:
        for vertex in triangle:
            if not all(math.isfinite(value) for value in vertex):
                raise ValueError("STL contains non-finite coordinates")
    def has_area(triangle: Triangle) -> bool:
        a, b, c = triangle
        u = tuple(b[i] - a[i] for i in range(3))
        v = tuple(c[i] - a[i] for i in range(3))
        return any(abs(value) > 1e-12 for value in (u[1] * v[2] - u[2] * v[1],
                                                    u[2] * v[0] - u[0] * v[2],
                                                    u[0] * v[1] - u[1] * v[0]))
    if not any(has_area(triangle) for triangle in triangles):
        raise ValueError("STL contains only degenerate triangles")
    return triangles


def prepare_plate_mesh(model_path: str | Path, *, transform: dict[str, Any] | None = None) -> PlateMesh:
    """Validate, rotate, put on bed and arrange 1/2/4 copies with a 10 mm gap."""
    values = _validate_transform(transform)
    triangles = load_preview_triangles(model_path, transform=values)
    minimum = [math.inf] * 3
    maximum = [-math.inf] * 3
    for triangle in triangles:
        for vertex in triangle:
            for axis, value in enumerate(vertex):
                minimum[axis] = min(minimum[axis], value)
                maximum[axis] = max(maximum[axis], value)
    size = tuple(maximum[i] - minimum[i] for i in range(3))
    if not all(math.isfinite(value) and value > 1e-6 for value in size):
        raise ValueError("STL must have nonzero finite dimensions on all three axes")
    if size[2] > BED_SIZE:
        raise ValueError("Model exceeds the 256 mm build height")
    copies = values.get("copies", 1)
    candidates = []
    for columns in (1, 2, 4):
        if copies % columns:
            continue
        rows = copies // columns
        width = size[0] * columns + COPY_GAP * (columns - 1)
        depth = size[1] * rows + COPY_GAP * (rows - 1)
        if width <= BED_SIZE - 2 * BED_MARGIN and depth <= BED_SIZE - 2 * BED_MARGIN:
            candidates.append((max(width, depth), abs(width - depth), columns, rows, width, depth))
    if not candidates:
        raise ValueError("Model copies do not fit on the plate with a 5 mm margin and 10 mm gaps")
    _, _, columns, rows, width, depth = min(candidates)
    x0, y0 = (BED_SIZE - width) / 2, (BED_SIZE - depth) / 2
    offsets = [(x0 + col * (size[0] + COPY_GAP), y0 + row * (size[1] + COPY_GAP), 0.0)
               for row in range(rows) for col in range(columns)]
    normalized = [tuple(tuple(vertex[i] - minimum[i] for i in range(3)) for vertex in triangle)
                  for triangle in triangles]
    return PlateMesh(normalized, offsets, size)


def _validate_color(color: str) -> None:
    if not isinstance(color, str) or not re.fullmatch(r"#[0-9a-fA-F]{6}", color):
        raise ValueError("Color must be #RRGGBB")


def _render(mesh: PlateMesh, color: str, *, parts: list[tuple[PlateMesh, str]] | None = None) -> bytes:
    # Figure + Agg avoids pyplot's global figure manager. Serialize font/render access.
    from matplotlib.backends.backend_agg import FigureCanvasAgg
    from matplotlib.figure import Figure
    from mpl_toolkits.mplot3d.art3d import Poly3DCollection

    with _RENDER_LOCK:
        figure = Figure(figsize=(10, 5), dpi=120, facecolor="#f4f5f7")
        FigureCanvasAgg(figure)
        axes = [figure.add_subplot(1, 2, 1, projection="3d"), figure.add_subplot(1, 2, 2)]
        # Full geometry is exported; rendering samples complex meshes to bound image time.
        parts = parts or [(mesh, color)]
        stride = max(1, math.ceil(sum(len(m.triangles) * len(m.offsets) for m, _ in parts) / 30_000))
        for part, part_color in parts:
            for offset in part.offsets:
                faces = [[tuple(vertex[i] + offset[i] for i in range(3)) for vertex in triangle]
                         for triangle in part.triangles[::stride]]
                axes[0].add_collection3d(Poly3DCollection(faces, facecolors=part_color, edgecolors="#555555", linewidths=0.08,
                                                        alpha=1.0, shade=True, lightsource=None))
                from matplotlib.collections import PolyCollection
                axes[1].add_collection(PolyCollection([[(v[0], v[1]) for v in face] for face in faces],
                                                      facecolors=part_color, edgecolors="#555555", linewidths=0.08))
        ax = axes[0]
        ax.add_collection3d(Poly3DCollection([[(0, 0, 0), (BED_SIZE, 0, 0), (BED_SIZE, BED_SIZE, 0), (0, BED_SIZE, 0)]],
                                             facecolors="#dce1e8", alpha=0.3, edgecolors="#6b7280"))
        ax.set(xlim=(0, BED_SIZE), ylim=(0, BED_SIZE), zlim=(0, max(40, mesh.size[2] * 1.15)),
               xlabel="X (mm)", ylabel="Y (mm)", zlabel="Z (mm)", title="Plate — before slicing")
        ax.set_box_aspect((BED_SIZE, BED_SIZE, max(40, mesh.size[2] * 1.15)))
        ax.view_init(elev=28, azim=-60)
        axes[1].set(xlim=(0, BED_SIZE), ylim=(0, BED_SIZE), xlabel="X (mm)", ylabel="Y (mm)", title="Top view")
        axes[1].set_aspect("equal")
        axes[1].grid(alpha=0.25)
        figure.suptitle(f"P2S 256 × 256 mm | {len(mesh.offsets)} copies | {mesh.size[0]:.1f} × {mesh.size[1]:.1f} × {mesh.size[2]:.1f} mm")
        if stride > 1:
            figure.text(0.5, 0.01, "Mesh preview simplified for display; full geometry is used for slicing", ha="center", fontsize=8)
        figure.tight_layout(rect=(0, 0.04, 1, 0.94))
        output = io.BytesIO()
        figure.savefig(output, format="png")
        figure.clear()
        return output.getvalue()


def render_plate_preview(model_path: str | Path, *, color: str = "#808080", transform: dict[str, Any] | None = None) -> bytes:
    """Return a PNG mesh preview using the same placements as prepare_plate."""
    _validate_color(color)
    return _render(prepare_plate_mesh(model_path, transform=transform), color)


def _write_3mf(mesh: PlateMesh, output_path: Path, color: str) -> None:
    # Studio's 3MF importer requires unprefixed core element names. Use a default
    # namespace without mutating ElementTree's process-global namespace registry.
    tag = lambda name: name
    model = ET.Element(tag("model"), {"xmlns": _MODEL_NS, "unit": "millimeter", "xml:lang": "en-US"})
    resources = ET.SubElement(model, tag("resources"))
    material = ET.SubElement(resources, tag("basematerials"), {"id": "2"})
    ET.SubElement(material, tag("base"), {"name": "AMS material", "displaycolor": color.upper() + "FF"})
    obj = ET.SubElement(resources, tag("object"), {"id": "1", "type": "model", "pid": "2", "pindex": "0"})
    mesh_xml = ET.SubElement(obj, tag("mesh"))
    vertices_xml = ET.SubElement(mesh_xml, tag("vertices"))
    triangles_xml = ET.SubElement(mesh_xml, tag("triangles"))
    indices: dict[Vertex, int] = {}
    for triangle in mesh.triangles:
        ids = []
        for vertex in triangle:
            if vertex not in indices:
                indices[vertex] = len(indices)
                ET.SubElement(vertices_xml, tag("vertex"), dict(zip(("x", "y", "z"), (format(v, ".12g") for v in vertex))))
            ids.append(indices[vertex])
        ET.SubElement(triangles_xml, tag("triangle"), dict(zip(("v1", "v2", "v3"), map(str, ids))))
    build = ET.SubElement(model, tag("build"))
    for offset in mesh.offsets:
        ET.SubElement(build, tag("item"), {"objectid": "1", "transform": "1 0 0 0 1 0 0 0 1 " + " ".join(format(v, ".12g") for v in offset)})
    content_types = '<?xml version="1.0"?><Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types"><Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/><Default Extension="model" ContentType="application/vnd.ms-package.3dmanufacturing-3dmodel+xml"/></Types>'
    relationships = '<?xml version="1.0"?><Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"><Relationship Target="/3D/3dmodel.model" Id="rel0" Type="http://schemas.microsoft.com/3dmanufacturing/2013/01/3dmodel"/></Relationships>'
    with zipfile.ZipFile(output_path, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("[Content_Types].xml", content_types)
        archive.writestr("_rels/.rels", relationships)
        archive.writestr("3D/3dmodel.model", ET.tostring(model, encoding="utf-8", xml_declaration=True))


def prepare_plate(model_path: str | Path, output_path: Path, *, color: str = "#808080", transform: dict[str, Any] | None = None) -> bytes:
    """Write a placed 3MF and return its matching PNG; slice with orient/arrange False."""
    _validate_color(color)
    mesh = prepare_plate_mesh(model_path, transform=transform)
    preview = _render(mesh, color)
    _write_3mf(mesh, Path(output_path), color)
    return preview
