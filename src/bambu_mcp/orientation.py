"""Compare axis-aligned print orientations using the actual slicer's support extrusion."""

from __future__ import annotations

import json
from pathlib import Path
import tempfile
from typing import Callable

from .analysis import analyze_mesh, compute_orientation_candidates, recommend
from .gcode_preview import compute_stats, parse_gcode
from .plate_preview import load_preview_triangles, prepare_plate
from .preflight import calculate_supports_on_model


def choose_orientation(model: Path, plate: Path, *, color: str, copies: int,
                       material: str, slice_candidate: Callable[[Path, dict], dict]) -> tuple[bytes, dict, str]:
    """Try at most six stable poses; never substitute guessed metrics for a failed slice."""
    candidates, _ = compute_orientation_candidates(load_preview_triangles(model))
    usable = []
    skipped = 0
    with tempfile.TemporaryDirectory(prefix="orient-", dir=plate.parent) as directory:
        trial_plate = Path(directory) / "plate.3mf"
        for candidate in candidates:
            if not candidate["stable_base"]:
                continue
            transform = {**candidate["transform"], "copies": copies}
            try:
                # Validate the entire plate before comparing it to other feasible poses.
                prepare_plate(model, trial_plate, color=color, transform=transform)
            except ValueError:
                continue
            advice = recommend(analyze_mesh(load_preview_triangles(model, transform=transform)),
                               filament_type=material)
            usable.append((candidate, transform, advice))
        if not usable:
            raise ValueError("Автоорієнтація не знайшла положення з достатньою опорою, яке вміщає всі копії. "
                             "Виберіть «Як у файлі» для ручної перевірки або підготуйте іншу орієнтацію в Studio.")

        trials = []
        # A stable pose without any geometric overhangs needs no comparison slices.
        no_support = next((item for item in usable if item[0]["overhang_area_mm2"] == 0), None)
        if no_support:
            chosen, transform, advice = no_support
            notice = "Автоорієнтація: знайдено положення зі стійкішою опорою без нависань."
        else:
            for candidate, transform, advice in usable:
                prepare_plate(model, trial_plate, color=color, transform=transform)
                try:
                    result = slice_candidate(trial_plate, advice["process_overrides"])
                    gcode = Path(result["job_dir"]) / "plate_1.gcode"
                    segments, extrusion = parse_gcode(gcode)
                    stats = compute_stats(segments, extrusion_mm=extrusion)
                    if extrusion.get("model", 0) <= 0:
                        raise ValueError("Slicer produced no model extrusion")
                    if advice["process_overrides"].get("enable_support") and not stats["segments"]["support"]:
                        raise ValueError("Slicer produced no requested supports")
                    trials.append({"candidate": candidate, "transform": transform, "advice": advice,
                                   "support_extrusion_mm": extrusion.get("support", 0),
                                   "supports_on_model_mm2": calculate_supports_on_model(segments),
                                   "support_mass_ratio": stats["support_mass_ratio"],
                                   "predicted_seconds": result["predicted_seconds"],
                                   "filament_grams": result["filament_grams"], "job_dir": result["job_dir"]})
                except (OSError, ValueError, RuntimeError):
                    skipped += 1
            if not trials:
                raise ValueError("Не вдалося перевірити жодну орієнтацію нарізкою. "
                                 "Автоматичний вибір зупинено; перевірте модель у Studio.")
            best = min(trials, key=lambda trial: (trial["supports_on_model_mm2"],
                                                  trial["support_extrusion_mm"], trial["predicted_seconds"],
                                                  trial["candidate"]["height_mm"],
                                                  -trial["candidate"]["bed_contact_area_mm2"]))
            chosen, transform, advice = best["candidate"], best["transform"], best["advice"]
            notice = (f"Автоорієнтація: порівняно нарізку {len(trials)} положень із достатньою опорою. "
                      "Вибір: менша площа опори підтримок на моделі, потім менша витрата пластику на підтримки.\n"
                      f"Вибране положення: {round(best['predicted_seconds']/60)} хв, "
                      f"{best['filament_grams']:.2f} г загалом; підтримки — "
                      f"{best['support_mass_ratio']:.0%} від маси моделі.")
            if skipped:
                notice += f"\nНе вдалося перевірити {skipped} положень; їх виключено з порівняння."
    image = prepare_plate(model, plate, color=color, transform=transform)
    (plate.parent / "orientation.json").write_text(json.dumps(
        {"selected_transform": transform, "selected_candidate": chosen, "trials": trials,
         "skipped_slices": skipped}, ensure_ascii=False, indent=2))
    notice += (f"\nКонтакт моделі зі столом: {chosen['bed_contact_area_mm2']:.2f} мм²; "
               f"висота: {chosen['height_mm']:.1f} мм. Це оцінка, перевірте тонкі деталі на прев’ю.\n")
    notice += "\n".join(advice.get("explanations", []))
    if advice.get("ask_human"):
        notice += "\nПотрібна ваша перевірка: " + "; ".join(advice.get("ask_reasons", []))
    return image, advice["process_overrides"], notice
