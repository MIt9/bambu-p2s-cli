"""Import one bounded 3MF plate as geometry and color data, without executable settings."""

from dataclasses import dataclass
import json
import math
from pathlib import Path
import re
import xml.etree.ElementTree as ET
import zipfile

from .multi_plate import PlateObject, safe_model_name, write_plate
from .plate_preview import PlateMesh, _MODEL_NS

IDENTITY = (1., 0., 0., 0., 1., 0., 0., 0., 1., 0., 0., 0.)
MAX_UNPACKED_BYTES = 80_000_000


def tag(element):
    return element.tag.rsplit("}", 1)[-1]


def xml(data):
    if b"\0" in data:
        raise ValueError("Підтримується лише звичайне текстове кодування XML 3MF.")
    if b"<!DOCTYPE" in data.upper() or b"<!ENTITY" in data.upper():
        raise ValueError("3MF містить непідтримувані XML declarations.")
    return ET.fromstring(data)


def transform(value):
    result = tuple(float(v) for v in value.split()) if value else IDENTITY
    if len(result) != 12 or not all(math.isfinite(v) and abs(v) <= 1e6 for v in result):
        raise ValueError("Некоректна трансформація 3MF.")
    m = result
    determinant = m[0]*(m[4]*m[8]-m[7]*m[5])-m[3]*(m[1]*m[8]-m[7]*m[2])+m[6]*(m[1]*m[5]-m[4]*m[2])
    if determinant <= 1e-12:
        raise ValueError("Дзеркальні або вироджені трансформації 3MF поки не підтримуються.")
    return result


def apply(vertex, matrix):
    return tuple(sum(vertex[j]*matrix[j*3+i] for j in range(3))+matrix[9+i] for i in range(3))


def paint_states(paint):
    """Validate the same reverse-nibble triangle tree used by FacetsAnnotation."""
    if not paint:
        return set()
    if len(paint) > 8192 or not re.fullmatch(r"[0-9A-F]+", paint):
        raise ValueError("Некоректне розфарбовування трикутника 3MF.")
    codes = [int(ch, 16) for ch in reversed(paint)]
    cursor, states = 0, set()
    def node(depth=0):
        nonlocal cursor
        if depth > 32 or cursor >= len(codes):
            raise ValueError("Некоректне дерево розфарбовування 3MF.")
        code = codes[cursor]
        cursor += 1
        splits = code & 3
        if splits:
            for _ in range(splits+1):
                node(depth+1)
        else:
            state = code >> 2
            if state == 3:
                while True:
                    if cursor >= len(codes):
                        raise ValueError("Неповне розфарбовування 3MF.")
                    extra = codes[cursor]
                    cursor += 1
                    state += extra
                    if extra != 15:
                        break
            states.add(state)
    node()
    if cursor != len(codes):
        raise ValueError("Зайві дані розфарбовування 3MF.")
    return states


@dataclass
class Project:
    palette: list[str]
    leaves: list[dict]
    groups: list[str]
    palette_unknown: bool = False


def read_project(path: Path) -> Project:
    """Bake geometric transforms while retaining object/part grouping and facet paint."""
    if path.stat().st_size > 20_000_000:
        raise ValueError("3MF перевищує 20 МБ.")
    try:
        archive = zipfile.ZipFile(path)
    except zipfile.BadZipFile as exc:
        raise ValueError("Некоректний ZIP/3MF.") from exc
    with archive:
        entries = archive.infolist()
        if (len(entries) > 256 or sum(e.file_size for e in entries) > MAX_UNPACKED_BYTES
                or len({e.filename for e in entries}) != len(entries) or any(e.flag_bits & 1 for e in entries)):
            raise ValueError("3MF перевищує ліміт ZIP або містить дублікати/шифрування.")
        names = set(archive.namelist())
        if "Metadata/Slic3r_PE_model.config" in names and "Metadata/model_settings.config" not in names:
            raise ValueError("Проєкт має окремі Prusa-налаштування об'ємів. Перезбережіть його в Bambu Studio для імпорту без втрати призначень.")
        def read(name):
            name = name.lstrip("/")
            if (not name or "\\" in name or any(p in (".", "..") for p in name.split("/"))
                    or name not in names):
                raise ValueError("Некоректне або зовнішнє посилання у 3MF.")
            return archive.read(name)
        config = xml(read("Metadata/model_settings.config")) if "Metadata/model_settings.config" in names else ET.Element("config")
        if len(config.findall("plate")) > 1:
            raise ValueError("3MF містить кілька пластин. Збережіть потрібну пластину окремо в Studio.")
        object_configs = {int(o.get("id")): o for o in config.findall("object")}
        palette = []
        if "Metadata/project_settings.config" in names:
            settings = json.loads(read("Metadata/project_settings.config"))
            if not isinstance(settings, dict):
                raise ValueError("Некоректні налаштування 3MF.")
            palette = settings.get("filament_colour", settings.get("filament_color", []))
            if not isinstance(palette, list):
                raise ValueError("Некоректна палітра 3MF.")
        if len(palette) > 8 or any(not isinstance(c, str) or not re.fullmatch(r"#[0-9a-fA-F]{6}", c) for c in palette):
            raise ValueError("Підтримуються до 8 кольорів 3MF у форматі #RRGGBB.")
        palette = [c.upper() for c in palette]
        files = {}
        geometry_budget = 0
        def model_file(name):
            nonlocal geometry_budget
            name = name.lstrip("/")
            if name in files:
                return files[name]
            root = xml(read(name))
            if tag(root) != "model" or root.get("unit", "millimeter") != "millimeter":
                raise ValueError("3MF має бути моделлю в міліметрах.")
            objects, materials = {}, {}
            resources = next((e for e in root if tag(e) == "resources"), [])
            for element in resources:
                if tag(element) == "basematerials":
                    materials[int(element.get("id"))] = [b.get("displaycolor", "#808080")[:7].upper() for b in element]
                if tag(element) != "object":
                    continue
                ident = int(element.get("id"))
                if ident in objects:
                    raise ValueError("Дубльований object ID у 3MF.")
                objects[ident] = element
                mesh = next((e for e in element if tag(e) == "mesh"), None)
                if mesh is not None:
                    tris = next((e for e in mesh if tag(e) == "triangles"), [])
                    geometry_budget += len(tris)
                    if geometry_budget > 100_000:
                        raise ValueError("3MF перевищує 100000 трикутників.")
            files[name] = root, objects, materials
            return files[name]
        root_name = "3D/3dmodel.model"
        root, _, _ = model_file(root_name)
        build = next((e for e in root if tag(e) == "build"), [])
        leaves, groups, paint_used = [], [], set()
        expanded = 0
        for item in build:
            if item.get("printable", "1").lower() in ("0", "false"):
                continue
            if len(groups) >= 16:
                raise ValueError("3MF перевищує 16 друкованих об'єктів.")
            root_id = int(item.get("objectid"))
            metadata = object_configs.get(root_id, ET.Element("object"))
            root_values = {m.get("key"): m.get("value") for m in metadata.findall("metadata")}
            part_values = {}
            for part in metadata.findall("part"):
                if part.get("subtype", "normal_part") != "normal_part":
                    raise ValueError("Модифікатори/негативні об'єми 3MF поки не підтримуються. Збережіть звичайну модель.")
                part_values[int(part.get("id"))] = {m.get("key"): m.get("value") for m in part.findall("metadata")}
            group_index = len(groups)
            groups.append(safe_model_name(root_values.get("name") or f"Object {group_index+1}"))
            part_files = {}
            def visit(filename, ident, matrices, ancestors):
                nonlocal expanded
                key = (filename, ident)
                expanded += 1
                if key in ancestors or len(ancestors) > 16 or expanded > 128:
                    raise ValueError("Цикл або надто складна структура компонентів 3MF.")
                _, objects, materials = model_file(filename)
                if ident not in objects:
                    raise ValueError("Відсутній компонент 3MF.")
                obj = objects[ident]
                if obj.get("type", "model") != "model":
                    raise ValueError("Непідтримуваний тип об'єкта 3MF.")
                components = next((e for e in obj if tag(e) == "components"), None)
                if components is not None:
                    for component in components:
                        target = component.get("{http://schemas.microsoft.com/3dmanufacturing/production/2015/06}path", filename)
                        target = target.lstrip("/")
                        if not target.startswith("3D/"):
                            raise ValueError("Зовнішній компонент 3MF не підтримується.")
                        visit(target, int(component.get("objectid")), matrices+[transform(component.get("transform"))], ancestors | {key})
                    return
                mesh = next((e for e in obj if tag(e) == "mesh"), None)
                if mesh is None:
                    raise ValueError("Порожній компонент 3MF.")
                vertices_xml = next((e for e in mesh if tag(e) == "vertices"), [])
                if len(vertices_xml) > 300_000:
                    raise ValueError("Забагато вершин 3MF.")
                vertices = []
                for v in vertices_xml:
                    point = tuple(float(v.get(axis)) for axis in ("x", "y", "z"))
                    for matrix in reversed(matrices):
                        point = apply(point, matrix)
                    if not all(math.isfinite(value) and abs(value) <= 1e6 for value in point):
                        raise ValueError("Некоректні координати 3MF.")
                    vertices.append(point)
                if ident in part_values:
                    if ident in part_files and part_files[ident] != filename:
                        raise ValueError("Неоднозначний ID частини 3MF. Перезбережіть проєкт у Studio.")
                    part_files[ident] = filename
                values = part_values.get(ident, {})
                filament = int(values.get("extruder") or root_values.get("extruder") or 0)
                if not filament:
                    colors = materials.get(int(obj.get("pid", "0")), [])
                    index = int(obj.get("pindex", "0"))
                    if colors and 0 <= index < len(colors):
                        color = colors[index]
                        if not re.fullmatch(r"#[0-9A-F]{6}", color):
                            raise ValueError("Некоректний колір 3MF.")
                        if color not in palette:
                            palette.append(color)
                        filament = palette.index(color)+1
                    else:
                        filament = 1
                if not 1 <= filament <= 8:
                    raise ValueError("Непідтримуваний індекс філамента 3MF.")
                triangles, paints = [], []
                for triangle in next((e for e in mesh if tag(e) == "triangles"), []):
                    ids = [int(triangle.get(axis)) for axis in ("v1", "v2", "v3")]
                    if any(i < 0 or i >= len(vertices) for i in ids):
                        raise ValueError("Некоректні індекси сітки 3MF.")
                    attributes = {k.rsplit("}", 1)[-1]: v for k, v in triangle.attrib.items()}
                    paint = attributes.get("paint_color", attributes.get("mmu_segmentation", ""))
                    if any(k in attributes for k in ("p1", "p2", "p3", "pid")):
                        raise ValueError("Властивості/текстури трикутників цього 3MF не підтримуються. Потрібне Bambu/Prusa facet painting.")
                    paint_used.update(paint_states(paint))
                    triangles.append(tuple(vertices[i] for i in ids))
                    paints.append(paint)
                if not triangles or sum(len(leaf["triangles"]) for leaf in leaves)+len(triangles) > 400_000:
                    raise ValueError("3MF порожній або перевищує 400000 трикутників з екземплярами.")
                leaves.append({"triangles": triangles, "paints": paints, "filament": filament,
                               "group": group_index, "name": safe_model_name(values.get("name") or obj.get("name") or groups[group_index])})
            before = len(leaves)
            visit(root_name, root_id, [transform(item.get("transform"))], set())
            if len(leaves) == before:
                raise ValueError("Порожній об'єкт 3MF.")
        if not leaves:
            raise ValueError("3MF не містить друкованої геометрії.")
        needed = max([leaf["filament"] for leaf in leaves] + list(paint_used))
        unknown = not palette
        if unknown:
            palette = ["#808080"] * needed
        if not 1 <= len(palette) <= 8 or needed > len(palette):
            raise ValueError("Індекси кольорів 3MF не відповідають палітрі (до 8 кольорів).")
        return Project(palette, leaves, groups, unknown)


def prepare_project(project: Project, output: Path, colors: list[str]) -> list:
    """Write only trusted geometry/paint metadata, centering the complete plate as one group."""
    if len(colors) != len(project.palette):
        raise ValueError("Призначте AMS кожному кольору 3MF.")
    minimum = [min(v[i] for leaf in project.leaves for t in leaf["triangles"] for v in t) for i in range(3)]
    maximum = [max(v[i] for leaf in project.leaves for t in leaf["triangles"] for v in t) for i in range(3)]
    size = tuple(maximum[i]-minimum[i] for i in range(3))
    if any(v <= 1e-6 for v in size) or size[0] > 246 or size[1] > 246 or size[2] > 256:
        raise ValueError("Геометрія 3MF не вміщається на P2S з відступом 5 мм.")
    shift = ((256-size[0])/2-minimum[0], (256-size[1])/2-minimum[1], -minimum[2])
    parts = []
    all_triangles = []
    for leaf in project.leaves:
        triangles = [tuple(tuple(v[i]+shift[i] for i in range(3)) for v in t) for t in leaf["triangles"]]
        all_triangles.extend(triangles)
        parts.append(PlateObject(PlateMesh(triangles, [(0, 0, 0)], size), colors[leaf["filament"]-1], leaf["filament"], leaf["name"]))
    write_plate(parts, output)
    with zipfile.ZipFile(output) as archive:
        payload = {name: archive.read(name) for name in archive.namelist()}
    model = xml(payload["3D/3dmodel.model"])
    # Remove namespaces for Studio's importer without changing global ElementTree state.
    for element in model.iter():
        element.tag = tag(element)
    model.set("xmlns", _MODEL_NS)
    resources, build = model.find("resources"), model.find("build")
    build.clear()
    materials = resources.find("basematerials")
    materials.clear()
    materials.set("id", "10000")
    for index, color in enumerate(colors, 1):
        ET.SubElement(materials, "base", {"name": f"Filament {index}", "displaycolor": color+"FF"})
    settings = ET.Element("config")
    for index, leaf in enumerate(project.leaves):
        triangles = resources.findall("object")[index].findall("mesh/triangles/triangle")
        for triangle, paint in zip(triangles, leaf["paints"]):
            if paint:
                triangle.set("paint_color", paint)
    for group, name in enumerate(project.groups):
        ident = len(parts)+group+1
        parent = ET.SubElement(resources, "object", {"id": str(ident), "type": "model", "name": name})
        components = ET.SubElement(parent, "components")
        config = ET.SubElement(settings, "object", {"id": str(ident)})
        ET.SubElement(config, "metadata", {"key": "name", "value": name})
        for index, leaf in enumerate(project.leaves, 1):
            if leaf["group"] != group:
                continue
            ET.SubElement(components, "component", {"objectid": str(index)})
            part = ET.SubElement(config, "part", {"id": str(index), "subtype": "normal_part"})
            ET.SubElement(part, "metadata", {"key": "name", "value": leaf["name"]})
            ET.SubElement(part, "metadata", {"key": "extruder", "value": str(leaf["filament"])})
        ET.SubElement(build, "item", {"objectid": str(ident)})
    payload["3D/3dmodel.model"] = ET.tostring(model, encoding="utf-8", xml_declaration=True)
    payload["Metadata/model_settings.config"] = ET.tostring(settings, encoding="utf-8", xml_declaration=True)
    with zipfile.ZipFile(output, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, data in payload.items():
            archive.writestr(name, data)
    return all_triangles
