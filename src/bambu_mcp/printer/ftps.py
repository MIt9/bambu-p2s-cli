"""Implicit FTPS client with TLS session reuse for Bambu Lab printers."""

from __future__ import annotations

import ftplib
import os
import re
import socket
import ssl
import sys
from pathlib import Path

from bambu_mcp.printer.client import PrinterConnectionError, PrinterSettings, printer_tls_context

FTPS_PORT = 990
FTPS_USER = "bblp"
DEFAULT_TIMEOUT_S = 60.0


def validate_remote_name(remote_name: str) -> None:
    """Validate remote file name according to Bambu requirements.

    Must be a basename only, composed of [A-Za-z0-9._-], end with .3mf, and <= 64 characters.
    """
    if not isinstance(remote_name, str):
        raise ValueError(f"remote_name must be a string, got {type(remote_name).__name__}")
    if not remote_name:
        raise ValueError("remote_name cannot be empty")
    if len(remote_name) > 64:
        raise ValueError(f"remote_name must be at most 64 characters, got {len(remote_name)}")
    if os.path.basename(remote_name) != remote_name or "/" in remote_name or "\\" in remote_name:
        raise ValueError(f"remote_name must be a basename without directories, got {remote_name!r}")
    if not remote_name.endswith(".3mf"):
        raise ValueError(f"remote_name must end with '.3mf', got {remote_name!r}")
    if not re.fullmatch(r"^[A-Za-z0-9._-]+$", remote_name):
        raise ValueError(f"remote_name contains invalid characters: {remote_name!r}")


class ImplicitFTP_TLS(ftplib.FTP_TLS):
    """Implicit FTPS client that secures control connection on connect and reuses TLS session on data connection."""

    port = FTPS_PORT

    def connect(
        self,
        host: str = "",
        port: int = 0,
        timeout: float = -999,
        source_address: tuple[str, int] | None = None,
    ) -> str:
        """Connect to implicit FTPS host, wrapping socket with TLS immediately."""
        if host != "":
            self.host = host
        if port > 0:
            self.port = port
        if timeout != -999:
            self.timeout = timeout
        if self.timeout is not None and not self.timeout:
            raise ValueError("Non-blocking socket (timeout=0) is not supported")
        if source_address is not None:
            self.source_address = source_address

        sys.audit("ftplib.connect", self, self.host, self.port)
        self.sock = socket.create_connection(
            (self.host, self.port), self.timeout, source_address=self.source_address
        )
        self.af = self.sock.family
        self.sock = self.context.wrap_socket(self.sock, server_hostname=getattr(self, "verify_host", self.host))
        self.file = self.sock.makefile("r", encoding=self.encoding)
        self.welcome = self.getresp()
        return self.welcome

    def ntransfercmd(self, cmd: str, rest: str | None = None) -> tuple[socket.socket, int | None]:
        """Initiate data transfer reusing the TLS session of the control connection."""
        conn, size = ftplib.FTP.ntransfercmd(self, cmd, rest)
        if self._prot_p:
            session = getattr(self.sock, "session", None)
            conn = self.context.wrap_socket(conn, server_hostname=getattr(self, "verify_host", self.host), session=session)
        return conn, size


def upload_file(
    settings: PrinterSettings,
    local_path: str | Path,
    remote_name: str,
    timeout: float = DEFAULT_TIMEOUT_S,
) -> None:
    """Upload a local file to the printer over implicit FTPS.

    Args:
        settings: PrinterSettings with printer IP and access code.
        local_path: Path to the local file to upload.
        remote_name: Remote destination file name (e.g. 'model.3mf').
        timeout: Network timeout in seconds.

    Raises:
        ValueError: If remote_name is invalid.
        FileNotFoundError: If local_path does not exist.
        PrinterConnectionError: If connection or transfer fails (access code is sanitized).
    """
    validate_remote_name(remote_name)
    local_file = Path(local_path)
    if not local_file.is_file():
        raise FileNotFoundError(f"Local file does not exist: {local_file}")

    ctx, verifying = printer_tls_context()

    ftps = ImplicitFTP_TLS(context=ctx, timeout=timeout)
    if verifying:
        ftps.verify_host = settings.serial
    try:
        ftps.connect(host=settings.ip, port=FTPS_PORT, timeout=timeout)
        ftps.login(user=FTPS_USER, passwd=settings.access_code)
        ftps.prot_p()
        with local_file.open("rb") as f:
            ftps.storbinary("STOR " + remote_name, f)
        try:
            ftps.quit()
        except Exception:
            pass
    except Exception as exc:
        if isinstance(exc, ssl.SSLCertVerificationError):
            raise PrinterConnectionError("FTPS certificate verification failed") from None
        msg = str(exc)
        if settings.access_code and settings.access_code in msg:
            msg = msg.replace(settings.access_code, "***")
        if isinstance(exc, PrinterConnectionError):
            raise type(exc)(msg) from None
        raise PrinterConnectionError(f"FTPS upload failed: {msg}") from None
    finally:
        try:
            ftps.close()
        except Exception:
            pass
