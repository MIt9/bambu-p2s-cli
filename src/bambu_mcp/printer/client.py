# Vendored from https://github.com/heyixuan2/bambu-studio-ai
# License: MIT
# Copyright (c) 2026 Yixuan He

"""Read one full status report from a printer over its local MQTT broker.

Every Bambu Lab printer runs an MQTT broker on port 8883 that accepts the user
``bblp`` with the LAN access code shown on the printer's screen. Subscribing to the
report topic and asking for a full push ("pushall") is read-only and works in the
printer's normal cloud mode; LAN Only Mode and Developer Mode are not needed.
"""

from __future__ import annotations

import json
import os
import socket
import ssl
import threading
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, cast

if TYPE_CHECKING:
    from paho.mqtt.client import Client, ConnectFlags, MQTTMessage
    from paho.mqtt.properties import Properties
    from paho.mqtt.reasoncodes import ReasonCode

MQTT_PORT = 8883
MQTT_USER = "bblp"
DEFAULT_TIMEOUT_S = 20.0

# A full report (the answer to "pushall") carries these; incremental pushes from
# P1/A1 printers may carry only the fields that changed.
_FULL_REPORT_KEYS = ("gcode_state", "mc_percent")


class PrinterConnectionError(RuntimeError):
    """The printer could not be reached or sent no full report in time."""


class PrinterAuthError(PrinterConnectionError):
    """The printer rejected the access code or serial number."""


class PrinterUnreachableError(PrinterConnectionError):
    """The printer's TCP port could not be reached."""

    closed = False


def probe_port(ip: str, port: int, timeout: float = 3.0) -> None:
    timeout = min(timeout, 3.0)
    try:
        with socket.create_connection((ip, port), timeout=timeout):
            pass
    except ConnectionRefusedError:
        error = PrinterUnreachableError(f"host {ip} is up but port {port} is closed")
        error.closed = True
        raise error from None
    except OSError:
        raise PrinterUnreachableError(
            f"host {ip} does not answer on port {port} within {timeout:g} s — printer off or this computer is on another network"
        ) from None


def printer_tls_context() -> tuple[ssl.SSLContext, bool]:
    from .. import config

    ca = os.environ.get("BAMBU_PRINTER_CA_FILE") or config.load_config().get("printer_ca_file")
    if ca:
        path = config.path_setting("BAMBU_PRINTER_CA_FILE", "printer_ca_file", str(ca))
        if not path.is_file():
            raise ValueError("Printer certificate file not found")
        context = ssl.create_default_context(cafile=str(path))
        context.verify_flags |= ssl.VERIFY_X509_PARTIAL_CHAIN
        context.hostname_checks_common_name = True
        return context, True
    context = ssl.create_default_context()
    context.check_hostname = False
    context.verify_mode = ssl.CERT_NONE
    return context, False


@dataclass(frozen=True)
class PrinterSettings:
    """What is needed to reach a printer on the local network."""

    ip: str
    serial: str
    access_code: str

    def missing(self) -> list[str]:
        """Names of the config keys that are still empty."""
        fields = {"printer_ip": self.ip, "serial": self.serial, "access_code": self.access_code}
        return [name for name, value in fields.items() if not value]


class ReportCollector:
    """MQTT callbacks that gather one full ``print`` report.

    Kept separate from the network code so it can be tested with plain dicts.
    """

    def __init__(self, serial: str) -> None:
        """Collect reports published by the printer with this serial number."""
        self.report_topic = f"device/{serial}/report"
        self.request_topic = f"device/{serial}/request"
        self.report: dict[str, Any] = {}
        self.error: PrinterConnectionError | None = None
        self.done = threading.Event()

    def on_connect(
        self,
        client: Client,
        _userdata: object,
        _flags: ConnectFlags,
        reason_code: ReasonCode,
        _properties: Properties | None,
    ) -> None:
        """Subscribe and request a full report, or record why the broker refused us."""
        if reason_code.is_failure:
            self.error = PrinterAuthError(f"printer refused the connection: {reason_code}")
            self.done.set()
            return
        client.subscribe(self.report_topic)
        request = {"pushing": {"sequence_id": "0", "command": "pushall"}}
        client.publish(self.request_topic, json.dumps(request))

    def on_message(self, _client: Client, _userdata: object, message: MQTTMessage) -> None:
        """Merge the ``print`` section of each report until a full one has arrived."""
        self.feed(message.payload)

    def feed(self, payload: bytes) -> None:
        """Process one raw MQTT payload."""
        try:
            document: object = json.loads(payload)
        except ValueError:
            return
        if not isinstance(document, dict):
            return
        section: object = cast("dict[str, object]", document).get("print")
        if isinstance(section, dict):
            self.report.update(cast("dict[str, Any]", section))
            if all(key in self.report for key in _FULL_REPORT_KEYS):
                self.done.set()


def create_mqtt_client(settings: PrinterSettings) -> Client:
    """Create and configure a paho-mqtt Client with credentials and TLS settings."""
    from paho.mqtt.client import Client, MQTTv311  # noqa: PLC0415
    from paho.mqtt.enums import CallbackAPIVersion  # noqa: PLC0415

    client = Client(CallbackAPIVersion.VERSION2, protocol=MQTTv311)
    client.username_pw_set(MQTT_USER, settings.access_code)
    # The printer presents a certificate signed by Bambu's own CA for its serial
    # number, not its IP, so hostname checks can't pass on a LAN address.
    tls, verifying = printer_tls_context()
    # Paho verifies against the connect IP; verify the chain only for MQTT.
    if verifying:
        tls.check_hostname = False
    client.tls_set_context(tls)  # pyright: ignore[reportUnknownMemberType]  (paho leaves it unannotated)
    client._bambu_tls_verified = verifying
    return client


def read_report(settings: PrinterSettings, timeout: float = DEFAULT_TIMEOUT_S) -> dict[str, Any]:
    """Connect, wait for one full report, disconnect, and return its ``print`` section.

    Raises:
        PrinterAuthError: the access code or serial number was rejected.
        PrinterConnectionError: no full report arrived within ``timeout`` seconds.
    """
    probe_port(settings.ip, MQTT_PORT, timeout)
    collector = ReportCollector(settings.serial)
    client = create_mqtt_client(settings)
    client.on_connect = collector.on_connect
    client.on_message = collector.on_message

    try:
        if getattr(client, "_bambu_tls_verified", False) is True:
            client.connect(settings.ip, MQTT_PORT, keepalive=60)
        else:
            client.connect_async(settings.ip, MQTT_PORT, keepalive=60)
    except ssl.SSLCertVerificationError:
        raise PrinterConnectionError("MQTT certificate verification failed") from None
    client.loop_start()
    try:
        arrived = collector.done.wait(timeout)
    finally:
        client.disconnect()
        client.loop_stop()

    if collector.error:
        raise collector.error
    if not arrived:
        raise PrinterConnectionError(
            f"no report from {settings.ip} within {timeout:.0f} s "
            "(is the printer on and on this network, and are the IP and serial number right?)"
        )
    return collector.report
