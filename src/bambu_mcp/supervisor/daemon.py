"""Supervisor daemon orchestrating MQTT monitor, periodic health checks, journal, and Telegram."""

from __future__ import annotations

import json
import logging
import os
import signal
import sys
import threading
import time
import tempfile
import uuid
from dataclasses import asdict, replace
from datetime import datetime
from pathlib import Path
from typing import Any

from ..printer.client import MQTT_PORT, PrinterSettings, create_mqtt_client
from ..printer.commands import build_pause, build_resume, build_skip_objects, build_stop, commands_enabled, send_command
from ..printer.report import error_meaning
from ..server import resolve_printer_settings
from .checks import SupervisorChecks
from .journal import Journal, get_supervisor_dir, register_secret, sanitize_text
from .telegram import TelegramBot, get_telegram_token
from .vision import evaluate

log = logging.getLogger("bambu_mcp.supervisor")

RULES = (
    "The second image is the slicer 3D render of the expected finished object (not to scale, whole object; the camera shows the partially printed state at the given layer). "
    "Use failure/suspicious ONLY for a visible defect: spaghetti/loose strands, part detached or shifted, blob on nozzle, layers missing, "
    "empty bed while layer >= 2 and layer < total_layers (part knocked off; if layer >= total_layers or heater targets are 0, empty bed means the part was already collected after completion -> ok). "
    "Dark or unclear frame, or you are unsure -> ok with low confidence."
)

MILESTONE_LAYER_1 = "layer_1"
MILESTONE_PROGRESS_50 = "progress_50"
MILESTONE_FINISH = "finish"

MILESTONE_CAPTIONS: dict[str, str] = {
    MILESTONE_LAYER_1: "📸 Контрольний знімок 1-го шару: перевірте якість адгезії та ліній на столі.",
    MILESTONE_PROGRESS_50: "📸 Проміжний знімок (прогрес 50%): друк триває штатно.",
    MILESTONE_FINISH: "🎉 Друк успішно завершено! Фінальне фото деталі на столі.",
}


class SupervisorDaemon:
    """Long-running supervisor daemon observing printer state and dispatching alerts."""

    def __init__(
        self,
        settings: PrinterSettings,
        journal: Journal,
        telegram_bot: TelegramBot | None = None,
        checks: SupervisorChecks | None = None,
    ) -> None:
        self.settings = settings
        register_secret(settings.access_code)
        register_secret(settings.serial)

        self.journal = journal
        self.checks = checks or SupervisorChecks()
        self.telegram = telegram_bot
        self._last_report_at: float | None = None
        if self.telegram:
            self.telegram.status_observed_at_fn = lambda: self._last_report_at
            self.telegram.clear_job_fn = self.clear_finished_job
        self._vision_active = False
        self._vision_lock = threading.Lock()
        self._command_lock = threading.Lock()
        self._milestone_lock = threading.Lock()
        self._last_vision: float | None = None
        self._recommendations: dict[str, dict[str, Any]] = {}
        self._auto_paused = False
        self._sent_milestones: set[str] = set()
        self._current_job_id: str | None = None
        self._job_has_run: bool = False
        # False from a new job's start until layer/% read near zero: the printer's first pushes
        # still carry the previous job's layer_num/mc_percent (seen: instant 1st-layer + 50% photos).
        self._progress_fresh: bool = True
        # Preserve per-job state (auto-pause, sent milestones) across daemon restarts.
        for event in reversed(journal.read_events(limit=0)):
            data = event.get("data", {})
            if ((event.get("kind") == "state_transition" and data.get("to") in ("FINISH", "FAILED", "IDLE"))
                    or (event.get("kind") == "own_command" and data.get("command") == "start_print")):
                break
            if event.get("kind") == "auto_pause_attempt":
                self._auto_paused = True
            if event.get("kind") == "milestone_photo":
                cap = data.get("caption", "")
                for m_key, m_cap in MILESTONE_CAPTIONS.items():
                    if m_cap == cap:
                        self._sent_milestones.add(m_key)

        self.report_topic = f"device/{settings.serial}/report"
        self.request_topic = f"device/{settings.serial}/request"

        self._stop_event = threading.Event()
        self._mqtt_client: Any = None
        self._last_ip_check = time.monotonic()
        self._poll_thread: threading.Thread | None = None
        self._telegram_thread: threading.Thread | None = None

    def start(self) -> None:
        """Start MQTT client and Telegram polling loop."""
        self._stop_event.clear()
        self._vision_active = True

        # Connect Telegram status getter
        if self.telegram:
            self.telegram.printer_settings = self.settings
            self.telegram.get_status_fn = lambda: self.checks.last_status
            self.telegram.clear_job_fn = self.clear_finished_job
            self.telegram.approval_fn = self._approve_vision

            self._telegram_thread = threading.Thread(
                target=self._run_telegram_loop,
                name="bambu-supervisor-telegram",
                daemon=True,
            )
            self._telegram_thread.start()

        # Start MQTT loop
        self._start_mqtt()

    def stop(self) -> None:
        """Stop supervisor daemon and disconnect."""
        self._stop_event.set()
        if self.telegram and self.telegram.print_workflow:
            self.telegram.print_workflow.close()
        self._vision_active = False
        if self._mqtt_client:
            try:
                self._mqtt_client.disconnect()
                self._mqtt_client.loop_stop()
            except Exception:
                pass

    def run_forever(self) -> None:
        """Run main observation loop until interrupted."""
        self.start()
        try:
            while not self._stop_event.is_set():
                self._periodic_check()
                self._stop_event.wait(timeout=5.0)
        finally:
            self.stop()

    def _start_mqtt(self) -> None:
        """Initialize paho MQTT client with TLS and reconnect handling."""
        client = create_mqtt_client(self.settings)
        self._mqtt_client = client

        client.on_connect = self._on_mqtt_connect
        client.on_disconnect = self._on_mqtt_disconnect
        client.on_message = self._on_mqtt_message

        backoff = 2.0
        while not self._stop_event.is_set():
            try:
                log.info("Connecting to printer MQTT at %s:%s...", self.settings.ip, MQTT_PORT)
                client.connect_async(self.settings.ip, MQTT_PORT, keepalive=60)
                client.loop_start()
                break
            except Exception as exc:
                log.warning("MQTT connect failed (%s), retrying in %.1fs...", exc, backoff)
                self.checks.set_mqtt_connected(False)
                self._stop_event.wait(timeout=backoff)
                backoff = min(backoff * 2, 30.0)

    def _on_mqtt_connect(
        self,
        client: Any,
        _userdata: object,
        _flags: Any,
        reason_code: Any,
        _properties: Any = None,
    ) -> None:
        """Subscribe to report topic and request initial full push."""
        if getattr(reason_code, "is_failure", False):
            log.warning("MQTT connection rejected: %s", reason_code)
            events = self.checks.set_mqtt_connected(False)
            self._dispatch_events(events)
            return

        log.info("MQTT connected to %s", self.report_topic)
        events = self.checks.set_mqtt_connected(True)
        self._dispatch_events(events)

        client.subscribe(self.report_topic)

        # Request a full status snapshot on connect.
        pushall_cmd = {"pushing": {"sequence_id": "0", "command": "pushall"}}
        client.publish(self.request_topic, json.dumps(pushall_cmd))

    def _on_mqtt_disconnect(
        self,
        _client: Any,
        _userdata: object,
        _disconnect_flags: Any,
        reason_code: Any,
        _properties: Any = None,
    ) -> None:
        """Handle MQTT disconnection."""
        log.warning("MQTT disconnected: %s", reason_code)
        events = self.checks.set_mqtt_connected(False)
        self._dispatch_events(events)

    def _on_mqtt_message(self, _client: Any, _userdata: object, message: Any) -> None:
        """Handle incoming MQTT message payload."""
        try:
            doc = json.loads(message.payload)
        except Exception:
            return

        if not isinstance(doc, dict):
            return

        print_section = doc.get("print")
        if isinstance(print_section, dict):
            if print_section.get("command") == "push_status" or "gcode_state" in print_section:
                self._last_report_at = time.time()
            events = self.checks.feed_report(print_section)
            self._dispatch_events(events)
            self.check_milestones()

    def _periodic_check(self) -> None:
        """Periodic background checks for stalls, temperature deviations, and MQTT loss."""
        events: list[dict[str, Any]] = []
        events.extend(self.checks.check_connection())
        if self.checks.last_status:
            events.extend(self.checks.evaluate_status(self.checks.last_status))
        self._dispatch_events(events)

        self._follow_printer_ip()
        self.check_milestones()
        self._request_vision()

    def _follow_printer_ip(self) -> None:
        """While MQTT is down, look the printer up again (by MAC): DHCP may have moved it."""
        if self.checks.mqtt_connected or not self._mqtt_client or time.monotonic() - self._last_ip_check < 60:
            return
        self._last_ip_check = time.monotonic()
        try:
            ip = resolve_printer_settings().ip
        except Exception as exc:
            log.warning("Printer lookup failed: %s", exc)
            return
        if not ip or ip == self.settings.ip:
            return
        log.info("Printer moved from %s to %s, reconnecting", self.settings.ip, ip)
        self.settings = replace(self.settings, ip=ip)
        if self.telegram:
            self.telegram.printer_settings = self.settings
        self._mqtt_client.connect_async(ip, MQTT_PORT, keepalive=60)

    def feed_report(self, report_fragment: dict[str, Any], now: float | None = None) -> list[dict[str, Any]]:
        """Feed report fragment to checks, dispatch resulting events, and evaluate milestones."""
        events = self.checks.feed_report(report_fragment, now=now)
        self._dispatch_events(events)
        self.check_milestones()
        return events

    def check_milestones(self) -> None:
        """Evaluate milestones for current print job and send milestone photos once."""
        with self._milestone_lock:
            status = self.checks.last_status
            if not status or not self.telegram:
                return

            if status.state == "RUNNING":
                self._job_has_run = True
            elif status.state in ("IDLE", "FAILED"):
                self._job_has_run = False

            job_id = status.file or "current_job"
            if self._current_job_id is not None and self._current_job_id != job_id:
                self._sent_milestones.clear()
                if status.state != "RUNNING":
                    self._job_has_run = False
            self._current_job_id = job_id

            if (not self._progress_fresh and status.state == "RUNNING"
                    and (status.layer or 0) <= 1 and (status.progress_pct or 0) <= 1):
                self._progress_fresh = True

            # 1. First layer (RUNNING and layer >= 2)
            if (self._progress_fresh and status.state == "RUNNING"
                    and status.layer is not None and status.layer >= 2):
                if MILESTONE_LAYER_1 not in self._sent_milestones:
                    self._sent_milestones.add(MILESTONE_LAYER_1)
                    self._send_milestone(MILESTONE_LAYER_1)

            # 2. 50% progress (RUNNING and (layer >= total_layers // 2 or progress_pct >= 50))
            if self._progress_fresh and status.state == "RUNNING":
                is_half = False
                if status.progress_pct is not None and status.progress_pct >= 50:
                    is_half = True
                elif (
                    status.total_layers is not None
                    and status.total_layers > 1
                    and status.layer is not None
                    and status.layer >= (status.total_layers // 2)
                ):
                    is_half = True

                if is_half and MILESTONE_PROGRESS_50 not in self._sent_milestones:
                    self._sent_milestones.add(MILESTONE_PROGRESS_50)
                    self._send_milestone(MILESTONE_PROGRESS_50)

            # 3. Finish (state == FINISH, only if job was actively running)
            if status.state == "FINISH" and self._job_has_run:
                if MILESTONE_FINISH not in self._sent_milestones:
                    self._sent_milestones.add(MILESTONE_FINISH)
                    self._job_has_run = False
                    self._send_milestone(MILESTONE_FINISH)

    _check_milestones = check_milestones

    def _send_milestone(self, milestone: str) -> None:
        """Send milestone photo alert and record sent state."""
        self._sent_milestones.add(milestone)
        caption = MILESTONE_CAPTIONS.get(milestone, "")
        if not self.telegram:
            return
        try:
            self.telegram.send_milestone_photo(caption)
        except Exception as exc:
            log.warning("Failed to dispatch milestone photo %s: %s", milestone, sanitize_text(str(exc)))
            self.journal.record_event(
                kind="milestone_photo_failed",
                severity="warn",
                message=f"Milestone photo failed ({milestone}): {sanitize_text(str(exc))}",
                data={"milestone": milestone, "caption": caption},
            )

    def _dispatch_events(self, events: list[dict[str, Any]]) -> None:
        """Record events to journal and dispatch warn/alarm notifications."""
        told: set[str] = set()  # codes already explained in the self-pause message
        for event in events:
            data = event.get("data", {})
            if event.get("kind") == "state_transition":
                to_state = data.get("to")
                from_state = data.get("from")
                if to_state == "RUNNING" and from_state != "PAUSE":
                    self._auto_paused = False
                    self._sent_milestones.clear()
                    self._job_has_run = True
                    if from_state != "PREPARE":
                        self._progress_fresh = False
                elif to_state == "RUNNING":
                    self._job_has_run = True
                elif to_state == "PREPARE" and from_state not in ("RUNNING", "PAUSE"):
                    self._sent_milestones.clear()
                    self._job_has_run = False
                    self._progress_fresh = False
                elif to_state in ("IDLE", "FAILED"):
                    self._sent_milestones.clear()
                    self._current_job_id = None
                    self._job_has_run = False
                if data.get("from") == "RUNNING" and data.get("to") == "PAUSE":
                    now = datetime.fromisoformat(event["ts"]).timestamp()
                    own_pause = False
                    for entry in reversed(self.journal.read_events(limit=0)):
                        marker = entry.get("data", {})
                        if (entry.get("kind") == "own_command"
                                and marker.get("command") in ("pause", "pause_print")
                                and marker.get("source") in ("mcp", "supervisor")):
                            try:
                                age = now - datetime.fromisoformat(entry["ts"]).timestamp()
                                own_pause = 0 <= age <= 90
                            except (ValueError, KeyError, TypeError):
                                continue
                            if own_pause:
                                break
                    event["severity"] = "info" if own_pause else "alarm"
                    event["message"] = "paused by us" if own_pause else "Printer paused by itself"
                    status = self.checks.last_status
                    if not own_pause and status:
                        codes = [c for c in (status.print_error, *status.hms) if c]
                        data["codes"] = {c: error_meaning(c) for c in codes}
                        told.update(codes)
                        event["message"] += "".join(
                            f"\n{code}: {meaning}" for code, meaning in data["codes"].items())
            status = self.checks.last_status
            with self._command_lock:
                self._maybe_auto_pause(event, data, status)
            self.journal.append_event(event)
            if self.telegram and not (event.get("kind") in ("print_error", "hms_code") and data.get("code") in told):
                self.telegram.notify_event(event)
            if event.get("severity") in ("warn", "alarm"):
                self._request_vision(immediate=True)

    def _maybe_auto_pause(self, event: dict[str, Any], data: dict[str, Any], status: Any) -> None:
            if (event.get("severity") == "alarm"
                    and event.get("kind") in ("layer_stall", "temp_deviation", "hms_code")
                    and status and status.state == "RUNNING" and not self._auto_paused):
                if not commands_enabled():
                    event["message"] += "\ncommands disabled, not paused"
                else:
                    # Claim the attempt before sending; never retry during this print job.
                    self._auto_paused = True
                    self.journal.record_event("auto_pause_attempt", data={"file": status.file})
                    try:
                        send_command(self.settings, build_pause(), timeout=10.0)
                        self.journal.record_event("own_command", data={"command": "pause", "source": "supervisor"})
                        self.journal.append_event(event)
                        event.update({"kind": "auto_pause",
                                 "message": "Auto-paused: " + event["message"],
                                 "data": {**data, "trigger": event["kind"]}})
                    except Exception as exc:
                        event["message"] += "\nPause failed: " + sanitize_text(str(exc))

    def _job_key(self) -> tuple[Any, ...]:
        status = self.checks.last_status
        start = self.journal.latest_start(status.file if status else None)
        # Include the latest lifecycle boundary for jobs started outside MCP.
        boundary = next((e["ts"] for e in reversed(self.journal.read_events(limit=0))
                         if e.get("kind") == "state_transition"
                         and e.get("data", {}).get("to") == "RUNNING"
                         and e.get("data", {}).get("from") != "PAUSE"), None)
        return (status.file if status else None, start.get("start_ts"), boundary)

    def _request_vision(self, immediate: bool = False) -> None:
        status = self.checks.last_status
        if not self._vision_active or not status:
            return
        if not immediate and (
            status.state != "RUNNING"
            or (status.layer or 0) < 2
            or (status.total_layers and status.layer and status.layer >= status.total_layers)
            or (status.progress_pct and status.progress_pct >= 99 and (status.remaining_min or 0) <= 0)
        ):
            return
        now = self.checks.clock()
        interval = float(os.environ.get("BAMBU_VISION_INTERVAL_MIN", "10")) * 60
        if not immediate and self._last_vision is not None and now - self._last_vision < interval:
            return
        if not self._vision_lock.acquire(blocking=False):
            return
        self._last_vision = now
        threading.Thread(target=self._vision_worker, name="bambu-supervisor-vision", daemon=True).start()

    def _vision_worker(self) -> None:
        try:
            self._check_vision()
        except Exception:
            # Never include subprocess stdout/stderr or credentials in the journal.
            self.journal.record_event("vision_error", "warn", "Vision evaluation failed")
        finally:
            self._vision_lock.release()

    def _check_vision(self) -> None:
        from ..server import get_plate_preview, list_print_objects

        status = self.checks.last_status
        if not status:
            return
        job_key = self._job_key()
        start = self.journal.latest_start(status.file)
        capture = self.telegram or TelegramBot("", self.journal, self.settings,
                                               lambda: self.checks.last_status)
        photo = capture._capture_photo()
        if not photo:
            raise ValueError("No camera frame")
        with tempfile.TemporaryDirectory(prefix="bambu-vision-") as folder:
            frame = Path(folder) / "frame.jpg"
            frame.write_bytes(photo)
            preview = None
            objects = []
            job_dir = start.get("job_dir")
            if job_dir:
                try:
                    image = get_plate_preview(job_dir, plate=start.get("plate", 1), view="plate")
                    preview = Path(folder) / "preview.png"
                    preview.write_bytes(image.data)
                except Exception:
                    preview = None
                try:
                    objects = list_print_objects(job_dir)["objects"]
                except Exception:
                    pass
            context = f"File {status.file}; layer {status.layer}/{status.total_layers}; progress {status.progress_pct}%. " + RULES
            haiku = evaluate("haiku", context, frame, preview)
            self.journal.record_event("vision_check", "info" if haiku["verdict"] in ("ok", "no_print") else "warn",
                                      haiku["reason"], haiku)
            if (haiku["verdict"] not in ("suspicious", "failure")
                    or haiku["confidence"] < float(os.environ.get("BAMBU_VISION_MIN_CONFIDENCE", "0.6"))
                    or job_key != self._job_key()):
                return
            current = self.checks.last_status
            if not current or current.state not in ("RUNNING", "PAUSE"):
                return
            with self._command_lock:
                if current.state == "RUNNING" and commands_enabled() and not self._auto_paused:
                    self._auto_paused = True
                    self.journal.record_event("auto_pause_attempt", data={"file": current.file})
                    send_command(self.settings, build_pause(), timeout=10.0)
                    self.journal.record_event("own_command", data={"command": "pause", "source": "supervisor"})
            used = sum(e.get("kind") == "vision_opus_attempt" and e.get("data", {}).get("job_key") == list(job_key)
                       for e in self.journal.read_events(limit=0))
            if used >= 3:
                if self.telegram:
                    self.telegram.notify_event({"severity": "alarm", "message": haiku["reason"] + " (Opus limit reached)"})
                return
            self.journal.record_event("vision_opus_attempt", data={"job_key": list(job_key)})
            recommendation = evaluate("opus", context + " Status: " + json.dumps(asdict(current))
                                      + " Recent events: " + json.dumps(self.journal.read_events(limit=10))
                                      + " Objects: " + json.dumps(objects), frame, preview)
            valid_ids = {o["id"] for o in objects}
            if recommendation["action"] == "skip_objects" and (
                    not recommendation["object_ids"] or not set(recommendation["object_ids"]) <= valid_ids):
                raise ValueError("Unknown recommended object")
            if job_key != self._job_key():
                return
            recommendation_id = uuid.uuid4().hex[:16]
            self._recommendations[recommendation_id] = {**recommendation, "created": self.checks.clock(),
                                                       "job_key": job_key}
            self.journal.record_event("vision_recommendation", data={**recommendation, "id": recommendation_id})
            if self.telegram:
                self.telegram.notify_vision(photo, haiku["reason"], recommendation, recommendation_id)

    def clear_finished_job(self) -> None:
        """Reset finished job tracking and clear print telemetry in checks."""
        with self._milestone_lock:
            self.checks.clear_finished_print()
            self._sent_milestones.add(MILESTONE_FINISH)
            self._current_job_id = None
            self._auto_paused = False
            self._job_has_run = False

    def _approve_vision(self, recommendation_id: str, choice: str) -> str:
        with self._command_lock:
            recommendation = self._recommendations.pop(recommendation_id, None)
            if choice == "Ні":
                return "Лишаємо паузу"
            if not recommendation:
                return "Рекомендація недоступна"
            status = self.checks.last_status
            if (not commands_enabled() or not status or status.state != "PAUSE"
                    or recommendation["job_key"] != self._job_key()
                    or not 0 <= self.checks.clock() - recommendation["created"] <= 1800):
                return "Виконання відхилено: стан, дозвіл або термін рекомендації"
            action = "stop" if choice == "Стоп" else recommendation["action"]
            if action == "wait_human":
                return "Підтверджено, очікуємо людину"
            if choice not in ("Так", "Стоп"):
                return "Невідома відповідь"
            payload = (build_skip_objects(recommendation["object_ids"]) if action == "skip_objects"
                       else {"resume": build_resume, "stop": build_stop}[action]())
            try:
                send_command(self.settings, payload, timeout=10.0)
            except Exception:
                self.journal.record_event("vision_error", "warn", "Approved command failed")
                return "Команда не виконана"
            self.journal.record_event("own_command", data={"command": action, "source": "telegram_approved",
                                      "object_ids": recommendation["object_ids"] if action == "skip_objects" else []})
            return "Виконано: " + action

    def _run_telegram_loop(self) -> None:
        """Telegram long-polling worker thread."""
        if not self.telegram:
            return

        offset = 0
        while not self._stop_event.is_set():
            try:
                updates = self.telegram.get_updates(offset=offset, timeout=10)
                for update in updates:
                    update_id = update.get("update_id", 0)
                    if update_id >= offset:
                        offset = update_id + 1
                    self.telegram.process_update(update)
            except Exception as exc:
                log.warning("Telegram polling error: %s", sanitize_text(str(exc)))
                self._stop_event.wait(timeout=5.0)


def main() -> None:
    """CLI entry point for bambu-supervisor."""
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )
    log.info("Starting Bambu Supervisor daemon...")

    settings = resolve_printer_settings()
    missing = settings.missing()
    if missing:
        sys.exit(f"Error: Missing printer settings: {', '.join(missing)}")

    supervisor_dir = get_supervisor_dir()
    supervisor_dir.mkdir(parents=True, exist_ok=True)
    journal = Journal(supervisor_dir)

    bot: TelegramBot | None = None
    try:
        token = get_telegram_token()
        bot = TelegramBot(token=token, journal=journal, printer_settings=settings)
        from .print_workflow import PrintWorkflow
        bot.print_workflow = PrintWorkflow(bot)
    except Exception as exc:
        log.warning("Telegram bot disabled: %s", exc)

    checks = SupervisorChecks()
    daemon = SupervisorDaemon(
        settings=settings,
        journal=journal,
        telegram_bot=bot,
        checks=checks,
    )

    def _signal_handler(signum: int, _frame: Any) -> None:
        log.info("Received signal %s, shutting down...", signum)
        daemon.stop()
        sys.exit(0)

    signal.signal(signal.SIGINT, _signal_handler)
    signal.signal(signal.SIGTERM, _signal_handler)

    daemon.run_forever()


if __name__ == "__main__":
    main()
