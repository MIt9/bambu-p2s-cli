"""Health and safety checks producing debounced supervisor events."""

from __future__ import annotations

import time
from collections.abc import Callable
from datetime import datetime, timezone
from typing import Any

from ..printer.report import PrinterStatus, error_meaning, parse_status

DEFAULT_LAYER_STALL_MINUTES = 15
DEFAULT_DEBOUNCE_MINUTES = 10
TEMP_DEV_THRESHOLD_DEG = 15.0
TEMP_DEV_DURATION_SEC = 180.0  # 3 minutes
MQTT_LOST_DURATION_SEC = 120.0  # 2 minutes


class SupervisorChecks:
    """Evaluates printer state and connection health to produce debounced events."""

    def __init__(
        self,
        clock: Callable[[], float] = time.time,
        layer_stall_minutes: float = DEFAULT_LAYER_STALL_MINUTES,
        debounce_minutes: float = DEFAULT_DEBOUNCE_MINUTES,
    ) -> None:
        self.clock = clock
        self.layer_stall_timeout = layer_stall_minutes * 60.0
        self.debounce_window = debounce_minutes * 60.0

        # Printer state
        self.merged_report: dict[str, Any] = {}
        self.last_status: PrinterStatus | None = None
        self.last_state: str | None = None

        # State tracking
        self.seen_print_errors: set[str] = set()
        self.seen_hms_codes: set[str] = set()

        # Layer stall tracking
        self.last_layer: int | None = None
        self.last_layer_time: float | None = None
        self.last_progress_pct: int | None = None

        # Temperature deviation tracking
        self.nozzle_dev_start: float | None = None
        self.bed_dev_start: float | None = None

        # Connection tracking
        self.mqtt_connected: bool = False
        self.mqtt_disconnect_time: float | None = None

        # Debounce: (kind, code) -> last_emitted_timestamp
        self.last_emitted: dict[tuple[str, str], float] = {}
        self._cleared_finish: bool = False

    def set_mqtt_connected(self, connected: bool, now: float | None = None) -> list[dict[str, Any]]:
        """Update MQTT connection status and check for disconnect events."""
        current_time = self.clock() if now is None else now
        events: list[dict[str, Any]] = []

        if connected:
            self.mqtt_connected = True
            self.mqtt_disconnect_time = None
        else:
            if self.mqtt_connected or self.mqtt_disconnect_time is None:
                self.mqtt_disconnect_time = current_time
            self.mqtt_connected = False
            events.extend(self.check_connection(current_time))

        return events

    def check_connection(self, now: float | None = None) -> list[dict[str, Any]]:
        """Produce mqtt_lost event if disconnected for >2 minutes."""
        current_time = self.clock() if now is None else now
        events: list[dict[str, Any]] = []

        if not self.mqtt_connected and self.mqtt_disconnect_time is not None:
            duration = current_time - self.mqtt_disconnect_time
            if duration >= MQTT_LOST_DURATION_SEC:
                event = self._make_event(
                    kind="mqtt_lost",
                    code="connection",
                    severity="alarm",
                    message=f"MQTT connection lost for >2 min ({int(duration)}s)",
                    data={"duration_s": round(duration, 1)},
                    now=current_time,
                )
                if event:
                    events.append(event)
        return events

    def feed_report(self, report_fragment: dict[str, Any], now: float | None = None) -> list[dict[str, Any]]:
        """Merge incoming report fragment, update state, and return any newly triggered events."""
        current_time = self.clock() if now is None else now
        # A new job starts from FINISH/IDLE: the printer pushes only changed fields, so the previous
        # job's layer/progress would otherwise linger (seen: layer 185 of the old job -> false stall pause).
        new_job = (report_fragment.get("gcode_state") == "PREPARE"
                   and self.merged_report.get("gcode_state") not in ("PREPARE", None)) or (
            report_fragment.get("subtask_name") not in (None, self.merged_report.get("subtask_name")))
        if new_job:
            for key in ("layer_num", "total_layer_num", "mc_percent", "mc_remaining_time", "print_error"):
                if key not in report_fragment:
                    self.merged_report.pop(key, None)
        self.merged_report.update(report_fragment)
        if self._cleared_finish:
            if self.merged_report.get("gcode_state") in ("PREPARE", "RUNNING"):
                self._cleared_finish = False
            elif self.merged_report.get("gcode_state") in ("FINISH", "FAILED"):
                self.merged_report["gcode_state"] = "IDLE"
                for key in ("gcode_file", "subtask_name", "layer_num", "total_layer_num", "mc_percent", "mc_remaining_time", "print_error"):
                    self.merged_report.pop(key, None)
        if self.merged_report.get("gcode_state") == "IDLE":
            for key in ("gcode_file", "subtask_name", "layer_num", "total_layer_num", "mc_percent", "mc_remaining_time"):
                self.merged_report.pop(key, None)
        status = parse_status(self.merged_report)
        return self.evaluate_status(status, current_time)

    def clear_finished_print(self) -> None:
        """Clear finished or failed print telemetry so status reverts to IDLE with no active file."""
        self._cleared_finish = True
        for key in ("gcode_file", "subtask_name", "layer_num", "total_layer_num", "mc_percent", "mc_remaining_time", "print_error"):
            self.merged_report.pop(key, None)
        if self.merged_report.get("gcode_state") in ("FINISH", "FAILED"):
            self.merged_report["gcode_state"] = "IDLE"
        self.last_state = "IDLE"
        self.last_layer = None
        self.last_layer_time = None
        self.nozzle_dev_start = None
        self.bed_dev_start = None
        self.last_status = parse_status(self.merged_report)


    def evaluate_status(self, status: PrinterStatus, now: float | None = None) -> list[dict[str, Any]]:
        """Run all rule checks against the given PrinterStatus snapshot."""
        current_time = self.clock() if now is None else now
        events: list[dict[str, Any]] = []

        curr_state = status.state
        prev_state = self.last_state

        # 1. State transitions
        if curr_state != prev_state:
            if prev_state is not None and curr_state is not None:
                if curr_state == "FAILED":
                    sev = "alarm"
                    msg = f"Print failed: transitioned to FAILED"
                elif prev_state == "RUNNING" and curr_state == "PAUSE":
                    sev = "alarm"
                    msg = "Printer paused by itself"
                elif curr_state == "FINISH":
                    if prev_state in ("RUNNING", "PAUSE"):
                        sev = "info"
                        msg = f"Print finished: {status.file or 'job'}"
                    else:
                        # Stale MQTT finish state after clear/IDLE; do not re-emit finish event
                        self.last_state = curr_state
                        self.last_status = status
                        return events
                else:
                    sev = "info"
                    msg = f"Printer state changed from {prev_state} to {curr_state}"

                transition_code = f"{prev_state}->{curr_state}"
                event = self._make_event(
                    kind="state_transition",
                    code=transition_code,
                    severity=sev,
                    message=msg,
                    data={"from": prev_state, "to": curr_state, "file": status.file},
                    now=current_time,
                )
                if event:
                    events.append(event)

            self.last_state = curr_state

            # Reset or initialize state-dependent trackers
            if curr_state == "RUNNING":
                self.last_layer = status.layer
                self.last_layer_time = current_time
                self.nozzle_dev_start = None
                self.bed_dev_start = None
            else:
                self.last_layer = None
                self.last_layer_time = None
                self.nozzle_dev_start = None
                self.bed_dev_start = None

        # 2. Print error codes
        if status.print_error and status.print_error != "00000000":
            err_code = status.print_error
            if err_code not in self.seen_print_errors:
                self.seen_print_errors.add(err_code)
                meaning = error_meaning(err_code)
                if err_code == "0300400C":
                    sev = "info"
                else:
                    sev = "alarm"
                desc = f" ({meaning})" if meaning else ""
                event = self._make_event(
                    kind="print_error",
                    code=err_code,
                    severity=sev,
                    message=f"Printer error {err_code}{desc}",
                    data={"code": err_code, "meaning": meaning},
                    now=current_time,
                )
                if event:
                    events.append(event)
        elif not status.print_error:
            self.seen_print_errors.clear()

        # 3. HMS codes
        active_hms = set(status.hms)
        new_hms = active_hms - self.seen_hms_codes
        for hms in sorted(new_hms):
            self.seen_hms_codes.add(hms)
            # Try lookup with and without underscores
            normalized = hms.replace("_", "")
            meaning = error_meaning(hms)
            level = (int(normalized[-8:], 16) >> 16) & 0xFFFF
            level_name = {1: "fatal", 2: "serious", 3: "common", 4: "info"}.get(level, "unknown")
            if "0300400C" in normalized:
                sev = "info"
            elif level in (1, 2):
                sev = "alarm"
            elif level == 4:
                sev = "info"
            else:
                sev = "warn"
            desc = f" ({meaning})" if meaning else ""
            event = self._make_event(
                kind="hms_code",
                code=hms,
                severity=sev,
                message=f"New HMS alert {hms} [{level_name}]{desc}",
                data={"code": hms, "meaning": meaning, "level": level, "level_name": level_name},
                now=current_time,
            )
            if event:
                events.append(event)
        # Clear cleared HMS codes so they can trigger again later
        self.seen_hms_codes &= active_hms

        # 4. Layer stall while RUNNING
        if curr_state == "RUNNING":
            cur_layer = status.layer
            if cur_layer is not None:
                # Any layer or % change is progress (a long first layer still moves mc_percent)
                if (self.last_layer is None or cur_layer != self.last_layer
                        or status.progress_pct != self.last_progress_pct):
                    self.last_layer = cur_layer
                    self.last_progress_pct = status.progress_pct
                    self.last_layer_time = current_time
                elif self.last_layer_time is not None:
                    stall_sec = current_time - self.last_layer_time
                    if stall_sec >= self.layer_stall_timeout:
                        stall_min = int(stall_sec / 60)
                        event = self._make_event(
                            kind="layer_stall",
                            code=f"layer_{self.last_layer}",
                            severity="alarm",
                            message=f"Layer {self.last_layer} has not advanced for {stall_min} min while RUNNING",
                            data={"layer": self.last_layer, "stall_minutes": stall_min, "duration_s": round(stall_sec, 1)},
                            now=current_time,
                        )
                        if event:
                            events.append(event)

            # 5. Temperature deviation while RUNNING
            # Nozzle
            if (
                status.nozzle_target is not None
                and status.nozzle_target > 0
                and status.nozzle_temp is not None
            ):
                noz_diff = abs(status.nozzle_temp - status.nozzle_target)
                if noz_diff > TEMP_DEV_THRESHOLD_DEG:
                    if self.nozzle_dev_start is None:
                        self.nozzle_dev_start = current_time
                    elif (current_time - self.nozzle_dev_start) >= TEMP_DEV_DURATION_SEC:
                        duration = current_time - self.nozzle_dev_start
                        event = self._make_event(
                            kind="temp_deviation",
                            code="nozzle",
                            severity="alarm",
                            message=(
                                f"Nozzle temp ({status.nozzle_temp}°C) deviated from target "
                                f"({status.nozzle_target}°C) by {noz_diff:.1f}°C (>15°C) for >3 min"
                            ),
                            data={
                                "heater": "nozzle",
                                "temp": status.nozzle_temp,
                                "target": status.nozzle_target,
                                "deviation": round(noz_diff, 1),
                                "duration_s": round(duration, 1),
                            },
                            now=current_time,
                        )
                        if event:
                            events.append(event)
                else:
                    self.nozzle_dev_start = None
            else:
                self.nozzle_dev_start = None

            # Bed
            if (
                status.bed_target is not None
                and status.bed_target > 0
                and status.bed_temp is not None
            ):
                bed_diff = abs(status.bed_temp - status.bed_target)
                if bed_diff > TEMP_DEV_THRESHOLD_DEG:
                    if self.bed_dev_start is None:
                        self.bed_dev_start = current_time
                    elif (current_time - self.bed_dev_start) >= TEMP_DEV_DURATION_SEC:
                        duration = current_time - self.bed_dev_start
                        event = self._make_event(
                            kind="temp_deviation",
                            code="bed",
                            severity="alarm",
                            message=(
                                f"Bed temp ({status.bed_temp}°C) deviated from target "
                                f"({status.bed_target}°C) by {bed_diff:.1f}°C (>15°C) for >3 min"
                            ),
                            data={
                                "heater": "bed",
                                "temp": status.bed_temp,
                                "target": status.bed_target,
                                "deviation": round(bed_diff, 1),
                                "duration_s": round(duration, 1),
                            },
                            now=current_time,
                        )
                        if event:
                            events.append(event)
                else:
                    self.bed_dev_start = None
            else:
                self.bed_dev_start = None

        self.last_status = status
        return events

    def _make_event(
        self,
        kind: str,
        code: str,
        severity: str,
        message: str,
        data: dict[str, Any],
        now: float,
    ) -> dict[str, Any] | None:
        """Create an event dict if not debounced."""
        key = (kind, code)
        last_time = self.last_emitted.get(key)
        if kind != "state_transition" and last_time is not None and (now - last_time) < self.debounce_window:
            return None

        self.last_emitted[key] = now
        iso_ts = datetime.fromtimestamp(now, tz=timezone.utc).isoformat()
        return {
            "ts": iso_ts,
            "kind": kind,
            "severity": severity,
            "message": message,
            "data": data,
        }
