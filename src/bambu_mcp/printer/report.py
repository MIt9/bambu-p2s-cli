# Vendored from https://github.com/heyixuan2/bambu-studio-ai
# License: MIT
# Copyright (c) 2026 Yixuan He
#
# Local modifications:
# - Added Tray.filament_id parsed from raw tray field tray_info_idx
# - Return None for missing/empty gcode_state and file instead of placeholder strings
# - Added Tray.k, Tray.n, Tray.cali_idx parsed from raw tray fields k, n, cali_idx

"""Turn the printer's raw MQTT ``print`` report into typed, JSON-ready values.

Field names follow the report format documented by the OpenBambuAPI project
(https://github.com/Doridian/OpenBambuAPI/blob/main/mqtt.md). Models differ in which
fields they send, so every field here is optional and unknown values become ``None``.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import asdict, dataclass
from typing import Any, cast

#: ``spd_lvl`` values, named as in Bambu Studio.
SPEED_LEVELS = {1: "silent", 2: "standard", 3: "sport", 4: "ludicrous"}

#: ``gcode_state`` values that mean a job is loaded on the printer.
ACTIVE_STATES = frozenset({"PREPARE", "SLICING", "RUNNING", "PAUSE"})

_EXTERNAL_SPOOL_ID = 254
_FIRST_AMS_HT_ID = 128  # AMS HT units report ids from 128 and hold a single spool
_SLOTS_PER_AMS = 4
_UNKNOWN_REMAINING = 100  # values above 100 % mean 'unknown'


@dataclass(frozen=True)
class Tray:
    """A loaded filament slot: an AMS tray or the external spool holder."""

    unit: int | None
    """AMS unit id, or ``None`` for the external spool."""
    slot: int
    material: str
    """Filament type as reported, e.g. ``"PLA"`` or ``"PETG-CF"``."""
    name: str
    """Product name from the RFID tag, e.g. ``"PLA Basic"``; empty for untagged spools."""
    color: str
    """``"#RRGGBB"``, or empty when unknown."""
    remaining_pct: int | None
    active: bool
    """Whether the printer is currently feeding from this slot."""
    filament_id: str = ""
    """Filament identifier e.g. ``"GFG99"`` from ``tray_info_idx``; empty when unknown."""
    k: float | None = None
    """Pressure advance K parameter, e.g. 0.02; None when absent/unknown."""
    n: float | None = None
    """Pressure advance N parameter (non-linear); None when absent/unknown."""
    cali_idx: int | None = None
    """Calibration index (-1 for default/uncalibrated, 0+ for stored profile); None when absent."""


#: AMS ``info`` bits 0-3, as in Bambu Studio DevAmsType.
AMS_TYPES = {1: "AMS", 2: "AMS Lite", 3: "AMS 2 Pro", 4: "AMS HT"}
#: AMS ``info`` bits 4-7, as in Bambu Studio DevAms::DryStatus.
DRY_STATUSES = {0: "off", 1: "checking", 2: "drying", 3: "cooling", 4: "stopping", 5: "error"}


@dataclass(frozen=True)
class AmsUnit:
    """One AMS unit: environment and drying state."""

    id: int
    type: str
    """``AMS``, ``AMS Lite``, ``AMS 2 Pro``, ``AMS HT`` or empty when unknown."""
    humidity_pct: int | None
    temp: float | None
    dry_status: str
    """``off``, ``drying``, ``cooling``, ... (Bambu DryStatus); ``off`` when not reported."""
    dry_left_min: int | None
    dry_blockers: tuple[int, ...] = ()
    """``dry_sf_reason`` codes (Bambu CannotDryReason), empty when drying may start."""

    @property
    def can_dry(self) -> bool:
        return self.type in ("AMS 2 Pro", "AMS HT")


@dataclass(frozen=True)
class PrinterStatus:
    """A snapshot of what the printer is doing."""

    state: str | None
    """``gcode_state``: IDLE, PREPARE, RUNNING, PAUSE, FINISH, FAILED or None when missing."""
    active: bool
    progress_pct: int | None
    remaining_min: int | None
    layer: int | None
    total_layers: int | None
    file: str | None
    nozzle_temp: float | None
    nozzle_target: float | None
    bed_temp: float | None
    bed_target: float | None
    chamber_temp: float | None
    speed: str | None
    light: str | None
    print_error: str | None
    """Printer error code as 8 hex digits, or ``None`` when there is no error."""
    hms: tuple[str, ...]
    """Active health-management (HMS) codes, formatted like ``0300_0100_0001_0007``."""
    trays: tuple[Tray, ...]
    ams_units: tuple[AmsUnit, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-serialisable dict."""
        return asdict(self)


def parse_status(report: Mapping[str, Any]) -> PrinterStatus:
    """Build a status from the ``print`` section of a printer report."""
    raw_state = report.get("gcode_state")
    state = str(raw_state).upper() if raw_state and str(raw_state).strip() else None
    subtask = report.get("subtask_name")
    gcode = report.get("gcode_file")
    job_file = str(subtask or gcode or "").strip() or None
    return PrinterStatus(
        state=state,
        active=bool(state and state in ACTIVE_STATES),
        progress_pct=_count(report.get("mc_percent")),
        remaining_min=_count(report.get("mc_remaining_time")),
        layer=_count(report.get("layer_num")),
        total_layers=_count(report.get("total_layer_num")),
        file=job_file,
        nozzle_temp=_float(report.get("nozzle_temper")),
        nozzle_target=_float(report.get("nozzle_target_temper")),
        bed_temp=_float(report.get("bed_temper")),
        bed_target=_float(report.get("bed_target_temper")),
        chamber_temp=_float(report.get("chamber_temper")),
        speed=SPEED_LEVELS.get(_count(report.get("spd_lvl")) or 0),
        light=parse_chamber_light(report.get("lights_report")),
        print_error=_error_code(report.get("print_error")),
        hms=tuple(code for code in map(_hms_code, _mappings(report.get("hms"))) if code),
        trays=tuple(parse_trays(report)),
        ams_units=tuple(parse_ams_units(report)),
    )


def parse_ams_units(report: Mapping[str, Any]) -> list[AmsUnit]:
    """List AMS units with humidity, temperature and drying state."""
    units: list[AmsUnit] = []
    for unit in _mappings(_mapping(report.get("ams")).get("ams")):
        unit_id = _count(unit.get("id"))
        if unit_id is None:
            continue
        try:
            info = int(str(unit.get("info") or ""), 16)
        except ValueError:
            info = None
        reasons = unit.get("dry_sf_reason")
        units.append(AmsUnit(
            id=unit_id,
            type=AMS_TYPES.get(info & 0xF, "") if info is not None else "",
            humidity_pct=_count(unit.get("humidity_raw")),
            temp=_float(unit.get("temp")),
            dry_status=DRY_STATUSES.get((info >> 4) & 0xF, "error") if info is not None else "off",
            dry_left_min=_count(unit.get("dry_time")),
            dry_blockers=tuple(r for r in reasons if isinstance(r, int)) if isinstance(reasons, list) else (),
        ))
    return units


def parse_trays(report: Mapping[str, Any]) -> list[Tray]:
    """List the loaded AMS trays and the external spool, in slot order."""
    ams = _mapping(report.get("ams"))
    feeding = _count(ams.get("tray_now"))
    trays: list[Tray] = []
    for unit in _mappings(ams.get("ams")):
        unit_id = _count(unit.get("id"))
        if unit_id is None:
            continue
        for raw in _mappings(unit.get("tray")):
            slot = _count(raw.get("id"))
            if slot is None or not raw.get("tray_type"):
                continue  # empty slot
            feed_id = unit_id if unit_id >= _FIRST_AMS_HT_ID else unit_id * _SLOTS_PER_AMS + slot
            trays.append(_tray(raw, unit_id, slot, active=feeding == feed_id))
    external = _mapping(report.get("vt_tray"))
    if external.get("tray_type"):
        trays.append(_tray(external, None, 0, active=feeding == _EXTERNAL_SPOOL_ID))
    return trays


def _tray(raw: Mapping[str, Any], unit: int | None, slot: int, *, active: bool) -> Tray:
    remaining = _count(raw.get("remain"))
    return Tray(
        unit=unit,
        slot=slot,
        material=str(raw.get("tray_type") or ""),
        name=str(raw.get("tray_sub_brands") or ""),
        color=_hex_color(raw.get("tray_color")),
        remaining_pct=remaining
        if remaining is not None and remaining <= _UNKNOWN_REMAINING
        else None,
        active=active,
        filament_id=str(raw.get("tray_info_idx") or ""),
        k=_tray_float(raw.get("k")),
        n=_tray_float(raw.get("n")),
        cali_idx=_tray_int(raw.get("cali_idx")),
    )


def _tray_float(value: object) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        return float(value)
    except (ValueError, TypeError):
        return None


def _tray_int(value: object) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        return int(value)
    except (ValueError, TypeError):
        return None


def _count(value: object) -> int | None:
    """Parse a non-negative integer; the printer uses -1 and "" for 'unknown'."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int | float):
        number = int(value)
    elif isinstance(value, str) and value.strip().lstrip("-").isdigit():
        number = int(value.strip())
    else:
        return None
    return number if number >= 0 else None


def _float(value: object) -> float | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int | float):
        return round(float(value), 1)
    if isinstance(value, str):
        try:
            return round(float(value), 1)
        except ValueError:
            return None
    return None


def _hex_color(value: object) -> str:
    """``"FF6A13FF"`` (RRGGBBAA) -> ``"#FF6A13"``."""
    text = str(value or "")
    if len(text) in (6, 8) and all(c in "0123456789abcdefABCDEF" for c in text):
        return "#" + text[:6].upper()
    return ""


_EXTRUDER_OVERLOAD = ("Мотор екструдера перевантажений: філамент не проходить. "
                      "Що робити: перевірте, чи котушка в AMS крутиться вільно і філамент не заплутався; "
                      "на екрані принтера нагрійте сопло і видавіть трохи філаменту (Extrude). "
                      "Йде рівно — продовжуйте друк; не йде — пробка, потрібна чистка сопла.")
_EXTRUDER_SLIP = ("Екструдер подає нерівно (пробка або проковзування філаменту). "
                  "Що робити: перевірте котушку й шлях філаменту, видавіть філамент вручну з екрана принтера, "
                  "потім продовжуйте друк.")

# Ukrainian meanings with a hint what to do; unknown codes fall back to hms_wiki_url().
ERROR_CODE_MEANINGS: dict[str, str] = {
    "0300400C": "Друк скасовано.",
    "03004006": "Сопло забите. Що робити: почистіть сопло (cold pull) і запустіть друк знову.",
    "03004008": "AMS не зміг змінити філамент. Що робити: перевірте філамент у AMS і трубку до голови.",
    "03008000": "Пауза з невідомої причини. Можна продовжити друк.",
    "03008001": "Пауза, закладена у файлі друку. Продовжте, коли будете готові.",
    "03008003": "AI-камера побачила «спагеті». Що робити: подивіться фото; якщо деталь ціла — продовжуйте, інакше зупиніть.",
    "0300800A": "AI-камера побачила скупчення пластику біля жолоба відходів. Що робити: приберіть пластик і продовжуйте.",
    "0300800C": "Пропуск кроків мотора (можливий зсув шару). Що робити: перевірте деталь, потім продовжуйте.",
    "0300800D": "Екструдер подає нерівно. Що робити: подивіться на деталь; якщо дефект прийнятний — продовжуйте.",
    "0300800F": "Відчинені дверцята, друк на паузі. Що робити: зачиніть і продовжуйте.",
    "03008013": "Друк поставлено на паузу користувачем.",
    "03008014": "Сопло обліплене пластиком або пластина стоїть неправильно. Що робити: зупиніть друк і почистіть сопло.",
    "03008015": "Закінчився філамент на зовнішній котушці. Що робити: заправте новий і продовжуйте.",
    "03008016": "Сопло забите. Що робити: почистіть сопло і продовжуйте або зупиніть друк.",
    "03008017": "На столі сторонній предмет. Що робити: приберіть його і продовжуйте.",
    "03008019": "Не встановлена друкарська пластина.",
    "0300801A": "Збій подачі філаменту. Що робити: перевірте котушку й екструдер, потім продовжуйте.",
    "0300801C": _EXTRUDER_SLIP,
    "0300801E": _EXTRUDER_OVERLOAD,
    "0300090000020001": _EXTRUDER_OVERLOAD,
    "0300090000020002": _EXTRUDER_SLIP,
    "0300090000020003": _EXTRUDER_SLIP,
    "0300960000010001": "Відчинені дверцята, друк на паузі. Що робити: зачиніть або вимкніть перевірку дверцят у налаштуваннях.",
    "0300960000030001": "Відчинені дверцята. Це лише попередження, друк іде далі.",
    "03008005": "Злетіла передня кришка друкувальної голови. Що робити: поставте її на місце і продовжуйте.",
    "0300120000020001": "Злетіла передня кришка друкувальної голови. Що робити: поставте її на місце і продовжуйте.",
    "07008011": "У AMS закінчився філамент. Що робити: вставте новий філамент у той самий слот і продовжуйте.",
    **{f"07002{slot}0000020001": f"У AMS A слот {slot + 1} закінчився філамент. Що робити: вставте новий у цей слот і продовжуйте."
       for slot in range(4)},
    **{f"07002{slot}0000030001": f"У AMS A слот {slot + 1} закінчився філамент, принтер вичищає залишки. Зачекайте."
       for slot in range(4)},
    "0300090000030007": "Збій подачі філаменту, принтер пробує відновитись сам. Зачекайте.",
    "0300090000030008": "Збій подачі філаменту, принтер пробує відновитись сам. Зачекайте.",
}


def error_meaning(code: str) -> str:
    return ERROR_CODE_MEANINGS.get(code) or ERROR_CODE_MEANINGS.get(code.replace("_", ""), "")


def hms_wiki_url(code: str) -> str:
    """Bambu's own help page for a code (same URL Bambu Studio opens)."""
    return f"https://e.bambulab.com/index.php?e={code.replace('_', '')}&s=device_hms&lang=en"


def parse_chamber_light(value: object) -> str | None:
    for light in _mappings(value):
        if light.get("node") == "chamber_light":
            return str(light.get("mode") or "") or None
    return None




def _error_code(value: object) -> str | None:
    code = _count(value)
    return f"{code:08X}" if code else None


def _hms_code(entry: Mapping[str, Any]) -> str:
    attr, code = _count(entry.get("attr")), _count(entry.get("code"))
    if attr is None or code is None:
        return ""
    return f"{attr >> 16:04X}_{attr & 0xFFFF:04X}_{code >> 16:04X}_{code & 0xFFFF:04X}"


def _mapping(value: object) -> Mapping[str, Any]:
    return cast("Mapping[str, Any]", value) if isinstance(value, Mapping) else {}


def _mappings(value: object) -> list[Mapping[str, Any]]:
    items = cast("list[object]", value) if isinstance(value, list) else []
    return [mapping for mapping in map(_mapping, items) if mapping]
