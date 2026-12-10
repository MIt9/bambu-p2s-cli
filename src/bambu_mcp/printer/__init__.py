# Vendored from https://github.com/heyixuan2/bambu-studio-ai
# License: MIT
# Copyright (c) 2026 Yixuan He

"""Read-only access to a Bambu Lab printer over local MQTT.

Works while the printer stays in normal cloud mode: it only needs the printer's IP,
serial number and LAN access code, and it never sends commands, so the Bambu Handy
app and Bambu Studio keep working. Starting, pausing or changing a print is left to
Bambu Studio and the Handy app.
"""

from .camera import grab_frame
from .client import (
    PrinterAuthError,
    PrinterConnectionError,
    PrinterUnreachableError,
    PrinterSettings,
    create_mqtt_client,
    read_report,
    probe_port,
    printer_tls_context,
)
from .commands import (
    ALLOWED_STORAGE_MODES,
    ALLOWED_URL_SCHEMES,
    BED_TYPE_MAPPING,
    MODULES_WITH_LEVELS,
    VALID_DETECTOR_MODULES,
    CommandAckCollector,
    build_chamber_light,
    build_pause,
    build_print_speed,
    build_project_file,
    build_resume,
    build_set_chamber_light,
    build_set_print_speed,
    build_skip_objects,
    build_stop,
    build_xcam_control_set,
    check_light_preconditions,
    check_pause_preconditions,
    check_resume_preconditions,
    check_skip_objects_preconditions,
    check_speed_preconditions,
    check_start_print_preconditions,
    check_stop_preconditions,
    commands_enabled,
    decode_xcam_cfg,
    map_bed_type,
    parse_ai_detectors,
    send_command,
)
from .ftps import ImplicitFTP_TLS, upload_file, validate_remote_name
from .report import (
    ERROR_CODE_MEANINGS,
    PrinterStatus,
    Tray,
    parse_chamber_light,
    parse_status,
    parse_trays,
)
from .tunnel6000 import BambuTunnel6000, upload_file_tunnel6000

__all__ = [
    "ALLOWED_STORAGE_MODES",
    "ALLOWED_URL_SCHEMES",
    "BED_TYPE_MAPPING",
    "BambuTunnel6000",
    "CommandAckCollector",
    "ERROR_CODE_MEANINGS",
    "ImplicitFTP_TLS",
    "PrinterAuthError",
    "PrinterConnectionError",
    "PrinterUnreachableError",
    "probe_port",
    "printer_tls_context",
    "PrinterSettings",
    "PrinterStatus",
    "Tray",
    "VALID_DETECTOR_MODULES",
    "MODULES_WITH_LEVELS",
    "build_chamber_light",
    "build_pause",
    "build_print_speed",
    "build_project_file",
    "build_resume",
    "build_set_chamber_light",
    "build_set_print_speed",
    "build_skip_objects",
    "build_stop",
    "build_xcam_control_set",
    "check_light_preconditions",
    "check_pause_preconditions",
    "check_resume_preconditions",
    "check_skip_objects_preconditions",
    "check_speed_preconditions",
    "check_start_print_preconditions",
    "check_stop_preconditions",
    "commands_enabled",
    "create_mqtt_client",
    "decode_xcam_cfg",
    "grab_frame",
    "map_bed_type",
    "parse_ai_detectors",
    "parse_chamber_light",
    "parse_status",
    "parse_trays",
    "read_report",
    "send_command",
    "upload_file",
    "upload_file_tunnel6000",
    "validate_remote_name",
]
