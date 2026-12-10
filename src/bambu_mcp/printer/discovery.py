"""Find a printer's IPv4 address from its MAC address via the local ARP table."""

from __future__ import annotations

import re
import socket
import subprocess
import time

_ARP_LINE = re.compile(r"\((\d{1,3}(?:\.\d{1,3}){3})\) at ([0-9a-fA-F:]+) ")


def normalize_mac(mac: str) -> str:
    """Return 12 lowercase hex digits for any common MAC notation, else raise ValueError."""
    text = mac.strip()
    if not re.fullmatch(r"[0-9a-fA-F]{2}([-:][0-9a-fA-F]{2}){5}|[0-9a-fA-F]{4}(\.[0-9a-fA-F]{4}){2}|[0-9a-fA-F]{12}", text):
        raise ValueError("printer_mac is not a valid MAC address")
    digits = re.sub(r"[-:.]", "", text).lower()
    return digits


def _arp_lookup(digits: str) -> str | None:
    try:
        out = subprocess.run(["arp", "-an"], capture_output=True, text=True, timeout=5).stdout
    except (OSError, subprocess.SubprocessError):
        return None
    for line in out.splitlines():
        match = _ARP_LINE.search(line + " ")
        if not match:  # also skips "(incomplete)" entries
            continue
        octets = match.group(2).split(":")
        if len(octets) == 6 and "".join(o.zfill(2) for o in octets).lower() == digits:
            return match.group(1)
    return None


def _wake_arp_cache() -> None:
    probe = None
    try:
        probe = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        probe.connect(("192.0.2.1", 9))  # no packet is sent; just picks the primary interface
        own = probe.getsockname()[0]
    except OSError:
        return
    finally:
        if probe:
            probe.close()
    # ponytail: assumes a /24 on the primary interface; read real netmasks if someone has a bigger subnet
    prefix = own.rsplit(".", 1)[0]
    sender = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        sender.setblocking(False)
        for last in range(1, 255):
            host = f"{prefix}.{last}"
            if host == own:
                continue
            try:
                sender.sendto(b"", (host, 9))
            except OSError:
                pass
    finally:
        sender.close()


def find_ip_by_mac(mac: str, timeout: float = 2.0) -> str | None:
    """Return the IPv4 address of the device with this MAC on the local /24, or None."""
    digits = normalize_mac(mac)
    found = _arp_lookup(digits)
    if found:
        return found
    _wake_arp_cache()
    deadline = time.monotonic() + timeout
    while True:
        time.sleep(0.4)
        found = _arp_lookup(digits)
        if found or time.monotonic() >= deadline:
            return found
