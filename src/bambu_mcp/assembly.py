"""Prepare a multi-part STL assembly without independently normalizing its parts."""

import json
from pathlib import Path
import struct
import tempfile

from .multi_plate import PlateObject, MAX_PLATE_TRIANGLES, write_plate
from .plate_preview import PlateMesh, _render, load_preview_triangles, prepare_plate_mesh


def prepare_assembly(draft, backend):
    # Import at runtime to keep workflow and geometry modules independently testable.
    from .supervisor.print_workflow import Draft, selected_trays

    raw = [load_preview_triangles(draft.directory / model.filename) for model in draft.models]
    count = sum(len(triangles) for triangles in raw)
    if count > 100_000 or count * draft.assembly_copies > MAX_PLATE_TRIANGLES:
        raise ValueError("Збірка перевищує 100000 трикутників або 400000 з копіями.")
    if len(draft.models) * draft.assembly_copies > 16:
        raise ValueError("Збірка перевищує 16 екземплярів частин на пластині.")
    with tempfile.TemporaryDirectory(prefix="assembly-", dir=draft.directory) as directory:
        root = Path(directory)
        combined = root / "input.stl"
        with combined.open("wb") as stream:
            stream.write(b"Bambu multipart assembly".ljust(80, b"\0"))
            stream.write(struct.pack("<I", count))
            for triangles in raw:
                for triangle in triangles:
                    stream.write(struct.pack("<12fH", 0, 0, 0, *(v for vertex in triangle for v in vertex), 0))
        single = Draft(draft.id+"-assembly", draft.chat_id, root, "Assembly", tray=draft.models[0].tray,
                       copies=draft.assembly_copies, quality=draft.quality, orientation=draft.assembly_orientation)
        _, overrides, notice = backend.prepare(single)
        choice = root / "orientation.json"
        transform = json.loads(choice.read_text())["selected_transform"] if choice.is_file() else {"copies": draft.assembly_copies}
        group = prepare_plate_mesh(combined, transform=transform)
        transformed = [load_preview_triangles(draft.directory / model.filename, transform=transform) for model in draft.models]
    minimum = [min(vertex[i] for triangles in transformed for triangle in triangles for vertex in triangle) for i in range(3)]
    slots = [tray["label"] for tray in selected_trays(draft)]
    parts = []
    for model, triangles in zip(draft.models, transformed):
        normalized = [tuple(tuple(vertex[i]-minimum[i] for i in range(3)) for vertex in triangle) for triangle in triangles]
        parts.append(PlateObject(PlateMesh(normalized, list(group.offsets), group.size), model.tray["color"],
                                 slots.index(model.tray["label"])+1, model.title))
    write_plate(parts, draft.directory / "plate.3mf", assembly=True)
    image = _render(group, "#808080", parts=[(part.mesh, part.color) for part in parts])
    return image, overrides, "Частини зберігають взаємні координати; орієнтація й копії застосовані до всієї збірки.\n" + notice
