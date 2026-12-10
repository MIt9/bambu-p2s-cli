"""Printer command module with global safety switch for Bambu Lab printers."""

from __future__ import annotations

import copy
import json
import os
import random
import ssl
import threading
from typing import TYPE_CHECKING, Any

from bambu_mcp.printer.client import (
    DEFAULT_TIMEOUT_S,
    MQTT_PORT,
    PrinterAuthError,
    PrinterConnectionError,
    PrinterSettings,
    create_mqtt_client,
    probe_port,
    read_report,
)

if TYPE_CHECKING:
    from paho.mqtt.client import Client, ConnectFlags, MQTTMessage
    from paho.mqtt.properties import Properties
    from paho.mqtt.reasoncodes import ReasonCode

_seq_counter = random.randint(20000, 29999)
_seq_lock = threading.Lock()


def _next_sequence_id() -> str:
    """Return an incrementing string integer sequence ID."""
    global _seq_counter
    with _seq_lock:
        _seq_counter += 1
        return str(_seq_counter)


def commands_enabled() -> bool:
    """Check if printer commands are globally allowed via environment variable."""
    return os.environ.get("BAMBU_ALLOW_COMMANDS") == "1"


def _format_sequence_id(sequence_id: str | int | None) -> str:
    if sequence_id is not None:
        seq_str = str(sequence_id)
        if not seq_str.isdigit():
            raise ValueError(f"sequence_id must be a string integer, got {sequence_id!r}")
        return seq_str
    return _next_sequence_id()


def build_pause(sequence_id: str | int | None = None) -> dict[str, Any]:
    """Build pause print command payload."""
    return {
        "print": {
            "command": "pause",
            "param": "",
            "sequence_id": _format_sequence_id(sequence_id),
        }
    }


def build_resume(sequence_id: str | int | None = None) -> dict[str, Any]:
    """Build resume print command payload."""
    return {
        "print": {
            "command": "resume",
            "param": "",
            "sequence_id": _format_sequence_id(sequence_id),
        }
    }


def build_stop(sequence_id: str | int | None = None) -> dict[str, Any]:
    """Build stop print command payload."""
    return {
        "print": {
            "command": "stop",
            "param": "",
            "sequence_id": _format_sequence_id(sequence_id),
        }
    }


def build_skip_objects(obj_list: list[int], sequence_id: str | int | None = None) -> dict[str, Any]:
    """Build skip objects command payload.

    Args:
        obj_list: Non-empty list of non-negative integers (maximum 64).
        sequence_id: Optional sequence identifier.
    """
    if not isinstance(obj_list, (list, tuple)) or len(obj_list) == 0:
        raise ValueError("obj_list must be a non-empty list of non-negative integers")
    if len(obj_list) > 64:
        raise ValueError(f"obj_list contains {len(obj_list)} items, maximum allowed is 64")

    validated_ids: list[int] = []
    for item in obj_list:
        if isinstance(item, bool) or not isinstance(item, int) or item < 0:
            raise ValueError(f"All object IDs must be non-negative integers, got {item!r}")
        validated_ids.append(item)

    return {
        "print": {
            "command": "skip_objects",
            "obj_list": validated_ids,
            "sequence_id": _format_sequence_id(sequence_id),
        }
    }


SPEED_LEVELS: dict[str | int, str] = {
    "silent": "1",
    "standard": "2",
    "sport": "3",
    "1": "1",
    "2": "2",
    "3": "3",
    1: "1",
    2: "2",
    3: "3",
}


def build_print_speed(level: str | int, sequence_id: str | int | None = None) -> dict[str, Any]:
    """Build print speed command payload.

    Args:
        level: One of {"silent": 1, "standard": 2, "sport": 3}. Ludicrous is not allowed.
        sequence_id: Optional sequence identifier.
    """
    if str(level).lower() == "ludicrous" or level == 4 or level == "4":
        raise ValueError("Speed level 'ludicrous' is not allowed")

    key = level.lower() if isinstance(level, str) else level
    if key not in SPEED_LEVELS:
        raise ValueError(
            f"Invalid speed level {level!r}. Allowed levels: 'silent', 'standard', 'sport' (ludicrous is not allowed)"
        )

    return {
        "print": {
            "command": "print_speed",
            "param": SPEED_LEVELS[key],
            "sequence_id": _format_sequence_id(sequence_id),
        }
    }


# Convenient alias
build_set_print_speed = build_print_speed


def build_chamber_light(mode: str | bool, sequence_id: str | int | None = None) -> dict[str, Any]:
    """Build chamber light command payload.

    Args:
        mode: Light mode in {"on", "off"} or boolean.
        sequence_id: Optional sequence identifier.
    """
    if isinstance(mode, bool):
        mode_str = "on" if mode else "off"
    elif isinstance(mode, str):
        mode_str = mode.lower()
    else:
        raise ValueError(f"Invalid light mode: {mode!r}. Must be 'on' or 'off'")

    if mode_str not in ("on", "off"):
        raise ValueError(f"Invalid light mode: {mode!r}. Must be 'on' or 'off'")

    return {
        "system": {
            "command": "ledctrl",
            "led_node": "chamber_light",
            "led_mode": mode_str,
            "led_on_time": 500,
            "led_off_time": 500,
            "loop_times": 0,
            "interval_time": 0,
            "sequence_id": _format_sequence_id(sequence_id),
        }
    }


# Convenient alias
build_set_chamber_light = build_chamber_light

#: AMS 2 Pro / AMS HT drying presets from Bambu system filament profiles
#: (filament_dev_ams_drying_temperature/_time [N3F, N3S], filament_dev_drying_softening_temperature).
AMS_DRYING_PRESETS: dict[str, dict[str, tuple[int, int] | int]] = {
    "PLA": {"AMS 2 Pro": (45, 12), "AMS HT": (45, 12), "cooling": 50},
    "PETG": {"AMS 2 Pro": (65, 12), "AMS HT": (65, 12), "cooling": 60},
    "ABS": {"AMS 2 Pro": (65, 12), "AMS HT": (80, 8), "cooling": 80},
    "ASA": {"AMS 2 Pro": (65, 12), "AMS HT": (80, 8), "cooling": 85},
    "TPU": {"AMS 2 Pro": (65, 12), "AMS HT": (75, 18), "cooling": 50},
}


def drying_preset(material: str, ams_type: str) -> tuple[str, int, int, int] | None:
    """Return (filament, temp °C, hours, cooling °C) for a material on an AMS model, or None."""
    m = material.upper()
    for name, preset in AMS_DRYING_PRESETS.items():
        if m.startswith(name) and ams_type in preset:
            temp, hours = preset[ams_type]  # type: ignore[misc]
            return name, temp, hours, int(preset["cooling"])  # type: ignore[arg-type]
    return None


def build_ams_drying(ams_id: int, filament: str = "", temp: int = 0, hours: int = 0,
                     cooling_temp: int = 0, sequence_id: str | int | None = None) -> dict[str, Any]:
    """Build ams_filament_drying payload (Bambu Studio CtrlAmsStartDryingHour); hours=0 stops drying."""
    on = hours > 0
    if on and not (35 <= temp <= 85 and 1 <= hours <= 24):
        raise ValueError(f"Invalid drying {temp}°C / {hours} h")
    return {
        "print": {
            "command": "ams_filament_drying",
            "sequence_id": _format_sequence_id(sequence_id),
            "ams_id": int(ams_id),
            "mode": 1 if on else 0,
            "filament": filament if on else "",
            "temp": temp if on else 0,
            "duration": hours if on else 0,
            "humidity": 0,
            "rotate_tray": False,
            "cooling_temp": cooling_temp if on else 0,
            "close_power_conflict": False,
        }
    }

VALID_DETECTOR_MODULES: tuple[str, ...] = (
    "spaghetti_detector",
    "pileup_detector",
    "clump_detector",
    "airprint_detector",
    "printing_monitor",
    "first_layer_inspector",
    "buildplate_marker_detector",
    "plate_offset_switch",
)

MODULES_WITH_LEVELS: tuple[str, ...] = (
    "spaghetti_detector",
    "pileup_detector",
    "clump_detector",
    "airprint_detector",
)

SENSITIVITY_INT_TO_STR: dict[int, str] = {
    0: "low",
    1: "medium",
    2: "high",
}

SENSITIVITY_STR_TO_INT: dict[str, int] = {
    "low": 0,
    "medium": 1,
    "high": 2,
}


def decode_xcam_cfg(cfg: int) -> dict[str, Any]:
    """Decode Bambu xcam.cfg bitfield integer into detector settings.

    Bit index from LSB:
    - spaghetti_detector: enabled = bit 7, sensitivity = bits 8-9
    - pileup_detector (purge chute pile-up): enabled = bit 10, sensitivity = bits 11-12
    - clump_detector (nozzle clumping): enabled = bit 13, sensitivity = bits 14-15
    - airprint_detector (air printing): enabled = bit 16, sensitivity = bits 17-18
    - FOD (foreign object on bed): enabled = bit 21
    - displacement: enabled = bit 22
    Sensitivity: 0=low, 1=medium, 2=high.
    """
    return {
        "spaghetti_detector": {
            "enabled": bool((cfg >> 7) & 1),
            "sensitivity": SENSITIVITY_INT_TO_STR.get((cfg >> 8) & 0b11, "low"),
        },
        "pileup_detector": {
            "enabled": bool((cfg >> 10) & 1),
            "sensitivity": SENSITIVITY_INT_TO_STR.get((cfg >> 11) & 0b11, "low"),
        },
        "clump_detector": {
            "enabled": bool((cfg >> 13) & 1),
            "sensitivity": SENSITIVITY_INT_TO_STR.get((cfg >> 14) & 0b11, "low"),
        },
        "airprint_detector": {
            "enabled": bool((cfg >> 16) & 1),
            "sensitivity": SENSITIVITY_INT_TO_STR.get((cfg >> 17) & 0b11, "low"),
        },
        "fod": {
            "enabled": bool((cfg >> 21) & 1),
        },
        "displacement": {
            "enabled": bool((cfg >> 22) & 1),
        },
    }


def parse_ai_detectors(xcam: dict[str, Any] | None) -> dict[str, Any]:
    """Decode all AI detectors from raw xcam dictionary and cfg bitfield."""
    raw_xcam = dict(xcam) if isinstance(xcam, dict) else {}
    cfg = raw_xcam.get("cfg")
    cfg_decoded = (
        decode_xcam_cfg(int(cfg))
        if isinstance(cfg, int) or (isinstance(cfg, str) and cfg.isdigit())
        else {}
    )

    detectors: dict[str, Any] = {}

    for mod in MODULES_WITH_LEVELS:
        if mod in cfg_decoded:
            detectors[mod] = dict(cfg_decoded[mod])
            if mod in raw_xcam and isinstance(raw_xcam[mod], bool):
                detectors[mod]["enabled"] = raw_xcam[mod]
        else:
            enabled = bool(raw_xcam[mod]) if mod in raw_xcam and raw_xcam[mod] is not None else None
            detectors[mod] = {"enabled": enabled}
            if "halt_print_sensitivity" in raw_xcam and mod == "spaghetti_detector":
                detectors[mod]["sensitivity"] = str(raw_xcam["halt_print_sensitivity"]).lower()

    for mod in ("printing_monitor", "first_layer_inspector", "buildplate_marker_detector", "plate_offset_switch"):
        enabled = bool(raw_xcam[mod]) if mod in raw_xcam and raw_xcam[mod] is not None else None
        detectors[mod] = {"enabled": enabled}

    for mod in ("fod", "displacement"):
        if mod in cfg_decoded:
            detectors[mod] = dict(cfg_decoded[mod])
            if mod in raw_xcam and isinstance(raw_xcam[mod], bool):
                detectors[mod]["enabled"] = raw_xcam[mod]
        elif mod in raw_xcam and raw_xcam[mod] is not None:
            detectors[mod] = {"enabled": bool(raw_xcam[mod])}
        else:
            detectors[mod] = {"enabled": None}

    return {
        "detectors": detectors,
        "raw": raw_xcam,
    }


def build_xcam_control_set(
    module_name: str,
    enabled: bool,
    sensitivity: str | None = None,
    sequence_id: str | int | None = None,
) -> dict[str, Any]:
    """Build xcam_control_set command payload.

    Note: The printer gives no ack message for xcam commands; confirmation is via reported cfg in push_status.

    Args:
        module_name: One of VALID_DETECTOR_MODULES.
        enabled: Boolean enable/disable flag.
        sensitivity: Sensitivity level ('low', 'medium', 'high') for modules with levels.
            Omitted for modules without levels.
        sequence_id: Optional sequence identifier.
    """
    if module_name not in VALID_DETECTOR_MODULES:
        raise ValueError(
            f"Invalid module_name {module_name!r}. Must be one of: {', '.join(VALID_DETECTOR_MODULES)}"
        )

    has_levels = module_name in MODULES_WITH_LEVELS

    if not has_levels and sensitivity is not None:
        raise ValueError(
            f"Module {module_name!r} does not have sensitivity levels; sensitivity must be None"
        )

    payload_xcam: dict[str, Any] = {
        "command": "xcam_control_set",
        "sequence_id": _format_sequence_id(sequence_id),
        "module_name": module_name,
        "control": bool(enabled),
        "enable": bool(enabled),
        "print_halt": True,
    }

    if has_levels:
        if sensitivity is None:
            raise ValueError(
                f"Module {module_name!r} requires sensitivity ('low', 'medium', 'high')"
            )
        sens = str(sensitivity).lower()
        if sens not in SENSITIVITY_STR_TO_INT:
            raise ValueError(
                f"Invalid sensitivity {sensitivity!r}. Must be one of: 'low', 'medium', 'high'"
            )
        payload_xcam["halt_print_sensitivity"] = sens

    return {"xcam": payload_xcam}



ALLOWED_STORAGE_MODES: tuple[str, ...] = ("emmc", "sdcard")
ALLOWED_URL_SCHEMES: tuple[str, ...] = ("brtc://emmc/", "ftp://")

BED_TYPE_MAPPING: dict[str, str] = {
    "textured pei plate": "textured_plate",
    "textured_plate": "textured_plate",
    "textured": "textured_plate",
    "cool plate": "cool_plate",
    "cool_plate": "cool_plate",
    "engineering plate": "eng_plate",
    "eng_plate": "eng_plate",
    "engineering": "eng_plate",
    "high temp plate": "hot_plate",
    "hot_plate": "hot_plate",
    "hot plate": "hot_plate",
    "supertack plate": "supertack_plate",
    "supertack_plate": "supertack_plate",
    "supertack": "supertack_plate",
    "auto": "auto",
}


def map_bed_type(bed_type: str | None) -> str:
    """Map slice job bed type string to Bambu LAN MQTT bed_type string."""
    if not bed_type:
        return "auto"
    key = str(bed_type).strip().lower()
    return BED_TYPE_MAPPING.get(key, "auto")


def build_project_file(
    remote_name: str,
    plate: int = 1,
    ams_mapping: list[int] | None = None,
    use_ams: bool = False,
    bed_leveling: bool = True,
    storage: str = "emmc",
    bed_type: str = "auto",
    sequence_id: str | int | None = None,
    ams_mapping2: list[dict[str, int]] | None = None,
) -> dict[str, Any]:
    """Build project_file command payload to start a print on the printer.

    Args:
        remote_name: Remote .3mf filename (e.g. 'box.gcode.3mf').
        plate: 1-based plate number (default 1).
        ams_mapping: Optional list of tray indices for AMS.
        use_ams: Whether to use AMS for printing.
        bed_leveling: Whether bed leveling is enabled before print (default True).
        storage: Storage location on printer, 'emmc' (default) or 'sdcard'.
        bed_type: Plate/bed type string (default 'auto').
        sequence_id: Optional sequence identifier.
        ams_mapping2: Optional list of {ams_id, slot_id} dicts.
    """
    storage_mode = storage.lower()
    if storage_mode not in ("emmc", "sdcard", "ftp", "ftps"):
        raise ValueError(
            f"Invalid storage {storage!r}. Allowed values are 'emmc' or 'sdcard'"
        )

    if storage_mode == "emmc":
        url = f"brtc://emmc/{remote_name}"
    else:
        url = f"ftp://{remote_name}"

    if remote_name.endswith(".gcode.3mf"):
        subtask_name = remote_name[:-10]
    elif remote_name.endswith(".3mf"):
        subtask_name = remote_name[:-4]
    else:
        subtask_name = remote_name

    if use_ams:
        resolved_ams = list(ams_mapping) if ams_mapping is not None else []
        if ams_mapping2 is not None:
            resolved_ams2 = list(ams_mapping2)
        else:
            resolved_ams2 = []
            for slot in resolved_ams:
                if slot is None or slot < 0 or slot >= 254:
                    resolved_ams2.append({"ams_id": 255, "slot_id": 255})
                else:
                    resolved_ams2.append({"ams_id": slot // 4, "slot_id": slot % 4})
    else:
        resolved_ams = []
        resolved_ams2 = []

    return {
        "print": {
            "sequence_id": _format_sequence_id(sequence_id),
            "command": "project_file",
            "param": f"Metadata/plate_{plate}.gcode",
            "project_id": "0",
            "profile_id": "0",
            "task_id": "0",
            "subtask_id": "0",
            "subtask_name": subtask_name,
            "file": remote_name,
            "url": url,
            "md5": "from_sd_card",
            "bed_type": map_bed_type(bed_type),
            "bed_leveling": bool(bed_leveling),
            "flow_cali": False,
            "vibration_cali": False,
            "layer_inspect": True,
            "timelapse": False,
            "use_ams": bool(use_ams),
            "ams_mapping": resolved_ams,
            "ams_mapping2": resolved_ams2,
            "auto_bed_leveling": 1,
            "cfg": "0",
            "extrude_cali_flag": 0,
            "nozzle_offset_cali": 0,
        }
    }


class CommandAckCollector:
    """MQTT callbacks that collect an ack for a sequence_id and merge subsequent push_status messages.

    For commands that do not send an ack (e.g. xcam_control_set), confirm_fn is used to evaluate
    post-publish push_status messages.

    Kept separate from network I/O so it can be tested directly with plain dicts.
    """

    def __init__(
        self,
        serial: str,
        our_sequence_ids: set[str] | list[str],
        expect_ack: bool = True,
        confirm_fn: Any | None = None,
        expected_states: set[str] | None = None,
    ) -> None:
        self.report_topic = f"device/{serial}/report"
        self.request_topic = f"device/{serial}/request"
        self.our_sequence_ids = set(str(s) for s in our_sequence_ids)
        self.expect_ack = expect_ack and (confirm_fn is None)
        self.confirm_fn = confirm_fn
        self.expected_states = expected_states
        self.published = False
        self.confirmed: bool = False
        self.ack: dict[str, Any] | None = None
        self.pre_ack_push: dict[str, Any] = {}
        self.post_ack_push: dict[str, Any] = {}
        self.merged_push: dict[str, Any] = {}
        self.has_post_ack_push = False
        self.connected = threading.Event()
        self.subscribed = threading.Event()
        self.done = threading.Event()
        self.error: PrinterConnectionError | None = None

    def mark_published(self) -> None:
        """Mark that the command has been published to MQTT."""
        self.published = True

    def on_connect(
        self,
        client: Client,
        _userdata: object,
        _flags: ConnectFlags,
        reason_code: ReasonCode,
        _properties: Properties | None = None,
    ) -> None:
        if hasattr(reason_code, "is_failure") and reason_code.is_failure:
            self.error = PrinterAuthError(f"printer refused the connection: {reason_code}")
            self.connected.set()
            self.subscribed.set()
            self.done.set()
            return
        if hasattr(client, "subscribe"):
            client.subscribe(self.report_topic)
        self.connected.set()

    def on_subscribe(
        self,
        _client: Client,
        _userdata: object,
        _mid: int,
        reason_codes: Any = None,
        _properties: Properties | None = None,
        *args: Any,
        **kwargs: Any,
    ) -> None:
        if reason_codes is not None:
            rc_list = reason_codes if isinstance(reason_codes, list) else [reason_codes]
            for rc in rc_list:
                if hasattr(rc, "is_failure") and rc.is_failure:
                    self.error = PrinterConnectionError(f"failed to subscribe to {self.report_topic}: {rc}")
                    self.subscribed.set()
                    self.done.set()
                    return
        self.subscribed.set()

    def on_message(self, _client: Client, _userdata: object, message: MQTTMessage) -> None:
        self.feed(message.payload)

    def feed(self, payload: bytes | str | dict[str, Any]) -> None:
        if isinstance(payload, (bytes, bytearray)):
            try:
                document = json.loads(payload.decode("utf-8", errors="replace"))
            except ValueError:
                return
        elif isinstance(payload, str):
            try:
                document = json.loads(payload)
            except ValueError:
                return
        elif isinstance(payload, dict):
            document = payload
        else:
            return

        if not isinstance(document, dict):
            return

        had_ack_before = self.ack is not None

        # (a) Match ack by sequence_id in any top-level object (e.g. print, system, xcam)
        ack_found = False
        if self.expect_ack:
            for obj in document.values():
                if isinstance(obj, dict):
                    seq = obj.get("sequence_id")
                    if seq is not None and str(seq) in self.our_sequence_ids:
                        if self.ack is None:
                            self.ack = {
                                "result": obj.get("result"),
                                "err_code": obj.get("err_code"),
                            }
                            ack_found = True

        # (b) Merge fields from push_status messages
        is_push = False
        extracted_push: dict[str, Any] = {}
        print_section = document.get("print")
        if isinstance(print_section, dict):
            cmd = print_section.get("command")
            if cmd == "push_status" or any(
                k in print_section
                for k in ("gcode_state", "spd_lvl", "spd_mag", "s_obj", "lights_report", "xcam")
            ):
                extracted_push.update(print_section)
                is_push = True

        if "lights_report" in document and isinstance(document["lights_report"], list):
            extracted_push["lights_report"] = document["lights_report"]
            is_push = True
        elif isinstance(document.get("system"), dict):
            sys_dict = document["system"]
            if "lights_report" in sys_dict and isinstance(sys_dict["lights_report"], list):
                extracted_push["lights_report"] = sys_dict["lights_report"]
                is_push = True

        if "xcam" in document and isinstance(document["xcam"], dict) and "xcam" not in extracted_push:
            extracted_push["xcam"] = document["xcam"]
            is_push = True

        if is_push:
            self.merged_push.update(extracted_push)
            if self.expect_ack:
                if had_ack_before or ack_found:
                    self.post_ack_push.update(extracted_push)
                    self.has_post_ack_push = True
                else:
                    self.pre_ack_push.update(extracted_push)
            else:
                if self.published:
                    self.post_ack_push.update(extracted_push)
                    self.has_post_ack_push = True
                else:
                    self.pre_ack_push.update(extracted_push)

        if self.expect_ack:
            if (self.ack is not None and self.has_post_ack_push
                    and (self.expected_states is None
                         or self.post_ack_push.get("gcode_state") in self.expected_states)):
                self.done.set()
        else:
            if self.published and self.has_post_ack_push and self.confirm_fn is not None:
                if self.confirm_fn(self.post_ack_push):
                    self.confirmed = True
                    self.done.set()


def send_command(
    settings: PrinterSettings,
    payload: dict[str, Any],
    timeout: float = 10.0,
    collect_timeout: float = 5.0,
    confirm_fn: Any | None = None,
) -> dict[str, Any]:
    """Connect MQTT, subscribe to report topic, publish payload to device/<serial>/request with QoS 1,
    collect ack and merged push_status messages, disconnect.

    For xcam commands, the printer sends no ack; confirmation is via reported cfg in post-publish push_status.

    Raises:
        PrinterConnectionError: On connection, publish, or acknowledgment failure. Never leaks access code.
    """
    probe_port(settings.ip, MQTT_PORT, timeout)
    msg_payload = copy.deepcopy(payload)
    our_sequence_ids: set[str] = set()
    for section in msg_payload.values():
        if isinstance(section, dict):
            if "sequence_id" not in section:
                section["sequence_id"] = _next_sequence_id()
            our_sequence_ids.add(str(section["sequence_id"]))

    request_topic = f"device/{settings.serial}/request"
    raw_payload = json.dumps(msg_payload)

    is_xcam = "xcam" in msg_payload
    if is_xcam and confirm_fn is None:
        xcam_info = msg_payload.get("xcam", {})
        target_mod = xcam_info.get("module_name")
        target_enabled = xcam_info.get("enable")
        target_sens = xcam_info.get("halt_print_sensitivity")

        def _xcam_confirm(push_data: dict[str, Any]) -> bool:
            if not target_mod or "xcam" not in push_data:
                return False
            parsed = parse_ai_detectors(push_data.get("xcam")).get("detectors", {})
            mod_state = parsed.get(target_mod)
            if not isinstance(mod_state, dict):
                return False
            if mod_state.get("enabled") != target_enabled:
                return False
            if target_sens is not None and mod_state.get("sensitivity") != str(target_sens).lower():
                return False
            return True

        confirm_fn = _xcam_confirm

    expect_ack = not is_xcam and (confirm_fn is None)
    expected_states = {"pause": {"PAUSE"}, "resume": {"RUNNING"},
                       "stop": {"FAILED", "FINISH", "IDLE"}}.get(
                           msg_payload.get("print", {}).get("command"))
    collector = CommandAckCollector(
        settings.serial,
        our_sequence_ids,
        expect_ack=expect_ack,
        confirm_fn=confirm_fn,
        expected_states=expected_states,
    )
    client = create_mqtt_client(settings)
    client.on_connect = collector.on_connect
    client.on_message = collector.on_message
    client.on_subscribe = collector.on_subscribe

    try:
        if getattr(client, "_bambu_tls_verified", False) is True:
            try:
                client.connect(settings.ip, MQTT_PORT, keepalive=60)
            except ssl.SSLCertVerificationError:
                raise PrinterConnectionError("MQTT certificate verification failed") from None
        else:
            client.connect_async(settings.ip, MQTT_PORT, keepalive=60)
        client.loop_start()
        try:
            if not collector.connected.wait(timeout):
                raise PrinterConnectionError(f"timed out connecting to {settings.ip}")
            if collector.error:
                raise collector.error

            if not collector.subscribed.wait(timeout):
                raise PrinterConnectionError(
                    f"timed out waiting for subscription to {collector.report_topic} on {settings.ip}"
                )
            if collector.error:
                raise collector.error

            collector.mark_published()
            info = client.publish(request_topic, raw_payload, qos=1)
            if hasattr(info, "wait_for_publish"):
                info.wait_for_publish(timeout=timeout)
                if hasattr(info, "is_published") and not info.is_published():
                    if collector.error:
                        raise collector.error
                    raise PrinterConnectionError(
                        f"timed out waiting for publish acknowledgment from {settings.ip} on {request_topic}"
                    )
            if collector.error:
                raise collector.error

            collector.done.wait(collect_timeout)
        finally:
            client.disconnect()
            client.loop_stop()
    except Exception as exc:
        msg = str(exc)
        if settings.access_code and settings.access_code in msg:
            msg = msg.replace(settings.access_code, "***")
        if isinstance(exc, PrinterConnectionError):
            raise type(exc)(msg) from None
        raise PrinterConnectionError(msg) from None

    if is_xcam:
        push_data = collector.post_ack_push if collector.has_post_ack_push else collector.pre_ack_push
        target_mod = msg_payload.get("xcam", {}).get("module_name")
        if collector.confirmed:
            confirmed = True
            note = None
        else:
            merged_xcam = collector.merged_push.get("xcam")
            parsed_merged = parse_ai_detectors(merged_xcam).get("detectors", {})
            mod_state = parsed_merged.get(target_mod, {})
            if mod_state.get("enabled") is None:
                confirmed = None
                note = f"printer does not report {target_mod} in status; confirmation impossible"
            else:
                confirmed = False
                n_sec = int(collect_timeout) if collect_timeout == int(collect_timeout) else collect_timeout
                note = f"printer did not report the requested state within {n_sec} s"

        ret: dict[str, Any] = {
            "confirmed": confirmed,
            "push_data": push_data,
            "state_after": push_data.get("gcode_state"),
        }
        if note:
            ret["note"] = note
        return ret

    if collector.has_post_ack_push:
        push_data = collector.post_ack_push
        state_after = collector.post_ack_push.get("gcode_state")
        note = None
    else:
        push_data = collector.pre_ack_push
        state_after = collector.pre_ack_push.get("gcode_state")
        note = "state may be stale"

    if expected_states and not (collector.ack is not None and collector.has_post_ack_push
                               and state_after in expected_states):
        state_after = collector.merged_push.get("gcode_state")
        note = "printer has not reported the new state yet"

    ret: dict[str, Any] = {
        "ack": collector.ack,
        "push_data": push_data,
        "state_after": state_after,
    }
    if note:
        ret["note"] = note
    return ret


def _extract_report_data(
    report_or_settings: PrinterSettings | dict[str, Any],
    timeout: float = DEFAULT_TIMEOUT_S,
) -> dict[str, Any]:
    if isinstance(report_or_settings, PrinterSettings):
        return read_report(report_or_settings, timeout=timeout)
    if isinstance(report_or_settings, dict):
        if "print" in report_or_settings and isinstance(report_or_settings["print"], dict):
            return report_or_settings["print"]
        return report_or_settings
    raise TypeError(f"Expected PrinterSettings or dict, got {type(report_or_settings)}")


def check_pause_preconditions(
    report_or_settings: PrinterSettings | dict[str, Any],
    timeout: float = DEFAULT_TIMEOUT_S,
) -> dict[str, Any]:
    """Check pause preconditions: requires gcode_state RUNNING."""
    report = _extract_report_data(report_or_settings, timeout=timeout)
    state = report.get("gcode_state")
    if state != "RUNNING":
        raise ValueError(f"pause requires gcode_state RUNNING (currently {state!r})")
    return report


def check_resume_preconditions(
    report_or_settings: PrinterSettings | dict[str, Any],
    timeout: float = DEFAULT_TIMEOUT_S,
) -> dict[str, Any]:
    """Check resume preconditions: requires gcode_state PAUSE."""
    report = _extract_report_data(report_or_settings, timeout=timeout)
    state = report.get("gcode_state")
    if state != "PAUSE":
        raise ValueError(f"resume requires gcode_state PAUSE (currently {state!r})")
    return report


def check_stop_preconditions(
    report_or_settings: PrinterSettings | dict[str, Any],
    timeout: float = DEFAULT_TIMEOUT_S,
) -> dict[str, Any]:
    """Check stop preconditions: requires gcode_state RUNNING or PAUSE."""
    report = _extract_report_data(report_or_settings, timeout=timeout)
    state = report.get("gcode_state")
    if state not in ("RUNNING", "PAUSE"):
        raise ValueError(f"stop requires gcode_state RUNNING or PAUSE (currently {state!r})")
    return report


def check_skip_objects_preconditions(
    report_or_settings: PrinterSettings | dict[str, Any],
    obj_ids: list[int],
    timeout: float = DEFAULT_TIMEOUT_S,
) -> tuple[dict[str, Any], list[int], list[int]]:
    """Check skip_objects preconditions: requires RUNNING or PAUSE and filters already-skipped IDs in print.s_obj.

    Returns:
        (report, ids_to_skip, already_skipped_ids)
    """
    report = _extract_report_data(report_or_settings, timeout=timeout)
    state = report.get("gcode_state")
    if state not in ("RUNNING", "PAUSE"):
        raise ValueError(f"skip_objects requires gcode_state RUNNING or PAUSE (currently {state!r})")

    s_obj = report.get("s_obj", [])
    if not isinstance(s_obj, list):
        s_obj = []
    s_obj_set = set(s_obj)

    already_skipped = [i for i in obj_ids if i in s_obj_set]
    to_skip = [i for i in obj_ids if i not in s_obj_set]

    return report, to_skip, already_skipped


def check_speed_preconditions(
    report_or_settings: PrinterSettings | dict[str, Any],
    timeout: float = DEFAULT_TIMEOUT_S,
) -> dict[str, Any]:
    """Check print speed preconditions: requires gcode_state RUNNING or PAUSE."""
    report = _extract_report_data(report_or_settings, timeout=timeout)
    state = report.get("gcode_state")
    if state not in ("RUNNING", "PAUSE"):
        raise ValueError(f"print_speed requires gcode_state RUNNING or PAUSE (currently {state!r})")
    return report


def check_light_preconditions(
    report_or_settings: PrinterSettings | dict[str, Any],
    timeout: float = DEFAULT_TIMEOUT_S,
) -> dict[str, Any]:
    """Check chamber light preconditions: allowed in any state."""
    return _extract_report_data(report_or_settings, timeout=timeout)


def check_start_print_preconditions(
    report_or_settings: PrinterSettings | dict[str, Any],
    timeout: float = DEFAULT_TIMEOUT_S,
) -> dict[str, Any]:
    """Check start print preconditions: requires gcode_state in IDLE, FINISH, or FAILED."""
    report = _extract_report_data(report_or_settings, timeout=timeout)
    state = report.get("gcode_state")
    if state not in ("IDLE", "FINISH", "FAILED"):
        raise ValueError(
            f"start_print requires gcode_state in IDLE, FINISH, or FAILED (currently {state!r})"
        )
    return report

