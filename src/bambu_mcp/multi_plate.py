"""Bounded, deterministic placement and explicit per-object filament IDs for one plate."""

from dataclasses import dataclass
from pathlib import Path
import xml.etree.ElementTree as ET
import zipfile

from .plate_preview import (BED_SIZE, BED_MARGIN, COPY_GAP, PlateMesh, _MODEL_NS,
                            _render, _validate_color, prepare_plate_mesh)

MAX_MODELS = 8
MAX_INSTANCES = 16
MAX_PLATE_TRIANGLES = 400_000


def safe_model_name(value) -> str:
    return "".join(ch if ch.isprintable() else " " for ch in str(value))[:100]


@dataclass
class PlateObject:
    mesh: PlateMesh
    color: str
    filament: int
    name: str


def place_objects(specs: list[dict]) -> list[PlateObject]:
    if not 1 <= len(specs) <= MAX_MODELS:
        raise ValueError("Пластина підтримує від 1 до 8 моделей.")
    parts, rectangles = [], []
    triangle_count = 0
    for index, spec in enumerate(specs):
        _validate_color(spec["color"])
        if type(spec["filament"]) is not int or not 1 <= spec["filament"] <= 16:
            raise ValueError("Invalid filament index")
        count = spec.get("copies", 1)
        if type(count) is not int or count not in (1, 2, 4):
            raise ValueError("Supported copy counts: 1, 2, 4")
        mesh = prepare_plate_mesh(spec["path"], transform={**spec.get("transform", {}), "copies": 1})
        triangle_count += len(mesh.triangles) * count
        if triangle_count > MAX_PLATE_TRIANGLES:
            raise ValueError("Пластина перевищує 400000 трикутників з урахуванням копій.")
        mesh.offsets = []
        parts.append(PlateObject(mesh, spec["color"], spec["filament"], str(spec["name"])))
        rectangles.extend((index, mesh.size[0], mesh.size[1]) for _ in range(count))
    if len(rectangles) > MAX_INSTANCES:
        raise ValueError("На одній пластині дозволено до 16 екземплярів.")
    layouts = []
    available = BED_SIZE - 2 * BED_MARGIN
    for key in (lambda r: (-r[2], -r[1]), lambda r: (-r[1], -r[2]), lambda r: (-r[1]*r[2], -r[2])):
        x = y = row_height = width = 0.0
        placements = []
        for index, w, h in sorted(rectangles, key=key):
            if x + w > available:
                x = 0.0
                y += row_height + COPY_GAP
                row_height = 0.0
            if w > available or y + h > available:
                break
            placements.append((index, x, y))
            width = max(width, x + w)
            row_height = max(row_height, h)
            x += w + COPY_GAP
        else:
            depth = y + row_height
            layouts.append((width * depth, width, depth, placements))
    if not layouts:
        raise ValueError("Не вдалося розмістити моделі без перетинів. Зменште кількість копій або розділіть пластину.")
    _, width, depth, placements = min(layouts)
    for index, x, y in placements:
        parts[index].mesh.offsets.append(((BED_SIZE-width)/2+x, (BED_SIZE-depth)/2+y, 0))
    return parts


def write_plate(parts: list[PlateObject], output: Path, *, assembly: bool = False) -> None:
    """Model settings, rather than color deduplication, bind objects to filament indices."""
    model = ET.Element("model", {"xmlns": _MODEL_NS, "unit": "millimeter", "xml:lang": "en-US"})
    resources = ET.SubElement(model, "resources")
    materials = ET.SubElement(resources, "basematerials", {"id": "10000"})
    colors = {part.filament: part.color for part in parts}
    for index in range(1, max(colors)+1):
        ET.SubElement(materials, "base", {"name": f"Filament {index}", "displaycolor": colors.get(index, "#808080")+"FF"})
    settings = ET.Element("config")
    build = ET.SubElement(model, "build")
    parent_id = len(parts)+1
    assembly_config = ET.SubElement(settings, "object", {"id": str(parent_id)}) if assembly else None
    if assembly_config is not None:
        ET.SubElement(assembly_config, "metadata", {"key": "name", "value": "Multicolor assembly"})
    for index, part in enumerate(parts, 1):
        name = safe_model_name(part.name)
        obj = ET.SubElement(resources, "object", {"id": str(index), "type": "model", "name": name,
                                                  "pid": "10000", "pindex": str(part.filament-1)})
        mesh_xml = ET.SubElement(obj, "mesh")
        vertices_xml = ET.SubElement(mesh_xml, "vertices")
        triangles_xml = ET.SubElement(mesh_xml, "triangles")
        indices = {}
        for triangle in part.mesh.triangles:
            ids = []
            for vertex in triangle:
                if vertex not in indices:
                    indices[vertex] = len(indices)
                    ET.SubElement(vertices_xml, "vertex", dict(zip(("x", "y", "z"), (format(v, ".12g") for v in vertex))))
                ids.append(indices[vertex])
            ET.SubElement(triangles_xml, "triangle", dict(zip(("v1", "v2", "v3"), map(str, ids))))
        config = assembly_config if assembly else ET.SubElement(settings, "object", {"id": str(index)})
        if not assembly:
            ET.SubElement(config, "metadata", {"key": "name", "value": name})
            ET.SubElement(config, "metadata", {"key": "extruder", "value": str(part.filament)})
        volume = ET.SubElement(config, "part", {"id": str(index), "subtype": "normal_part"})
        ET.SubElement(volume, "metadata", {"key": "name", "value": name})
        ET.SubElement(volume, "metadata", {"key": "extruder", "value": str(part.filament)})
        if not assembly:
            for offset in part.mesh.offsets:
                ET.SubElement(build, "item", {"objectid": str(index), "transform": "1 0 0 0 1 0 0 0 1 " + " ".join(format(v, ".12g") for v in offset)})
    if assembly:
        parent = ET.SubElement(resources, "object", {"id": str(parent_id), "type": "model"})
        components = ET.SubElement(parent, "components")
        for index in range(1, len(parts)+1):
            ET.SubElement(components, "component", {"objectid": str(index)})
        for offset in parts[0].mesh.offsets:
            ET.SubElement(build, "item", {"objectid": str(parent_id), "transform": "1 0 0 0 1 0 0 0 1 " + " ".join(format(v, ".12g") for v in offset)})
    types = '<?xml version="1.0"?><Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types"><Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/><Default Extension="model" ContentType="application/vnd.ms-package.3dmanufacturing-3dmodel+xml"/><Default Extension="config" ContentType="text/xml"/></Types>'
    rels = '<?xml version="1.0"?><Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"><Relationship Target="/3D/3dmodel.model" Id="rel0" Type="http://schemas.microsoft.com/3dmanufacturing/2013/01/3dmodel"/></Relationships>'
    with zipfile.ZipFile(output, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("[Content_Types].xml", types)
        archive.writestr("_rels/.rels", rels)
        archive.writestr("3D/3dmodel.model", ET.tostring(model, encoding="utf-8", xml_declaration=True))
        archive.writestr("Metadata/model_settings.config", ET.tostring(settings, encoding="utf-8", xml_declaration=True))


def prepare_multi_plate(specs: list[dict], output: Path) -> bytes:
    parts = place_objects(specs)
    write_plate(parts, output)
    minimum = [min(offset[i] for part in parts for offset in part.mesh.offsets) for i in range(3)]
    maximum = [max(offset[i]+part.mesh.size[i] for part in parts for offset in part.mesh.offsets) for i in range(3)]
    summary = PlateMesh([], [offset for part in parts for offset in part.mesh.offsets],
                        tuple(maximum[i]-minimum[i] for i in range(3)))
    return _render(summary, "#808080", parts=[(part.mesh, part.color) for part in parts])
