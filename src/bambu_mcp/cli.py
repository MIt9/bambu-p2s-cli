"""CLI entry point. `init` and plain `doctor` never contact the printer; `doctor --live` only opens TCP ports."""

from __future__ import annotations

import argparse
import inspect
import json
import os
import platform
import shutil
import struct
import sys
import traceback
import typing
from datetime import datetime, timezone
from pathlib import Path

from . import config


class CommandsDisabledError(RuntimeError):
    pass


def binary_architectures(path: Path) -> set[str]:
    """Read Mach-O headers, including universal binaries, without executing code."""
    cpu_names = {0x01000007: "x86_64", 0x0100000C: "arm64"}
    with path.open("rb") as stream:
        magic = stream.read(4)
        if magic in (b"\xcf\xfa\xed\xfe", b"\xfe\xed\xfa\xcf"):
            endian = "<" if magic[0] == 0xCF else ">"
            return {cpu_names.get(struct.unpack(endian + "I", stream.read(4))[0], "unknown")}
        fat = {b"\xca\xfe\xba\xbe": (">", 20), b"\xbe\xba\xfe\xca": ("<", 20),
               b"\xca\xfe\xba\xbf": (">", 32), b"\xbf\xba\xfe\xca": ("<", 32)}
        if magic not in fat:
            return set()
        endian, size = fat[magic]
        count = struct.unpack(endian + "I", stream.read(4))[0]
        if count > 32:
            raise ValueError("Invalid Mach-O architecture count")
        result = set()
        for _ in range(count):
            record = stream.read(size)
            if len(record) != size:
                raise ValueError("Truncated Mach-O architecture table")
            result.add(cpu_names.get(struct.unpack(endian + "I", record[:4])[0], "unknown"))
        return result


def initialize() -> int:
    directory = config.home_dir()
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    path = directory / "config.json"
    try:
        with path.open("x", encoding="utf-8") as stream:
            json.dump({"printer_ip": "", "printer_mac": "", "serial": "", "workdir": "~/BambuAI",
                       "studio_bin": str(config.default_studio_bin()),
                       "user_datadir": str(config.default_user_datadir())}, stream, indent=2)
            stream.write("\n")
    except FileExistsError:
        print(f"Configuration already exists; preserved: {path}")
        return 0
    print(f"Created {path}")
    print("Set printer_ip or printer_mac, and serial there; keep access_code in .secrets.json alongside it.")
    return 0


def doctor(live: bool = False, json_output: bool = False) -> int:
    from .printer.client import PrinterUnreachableError, probe_port
    from .printer.discovery import find_ip_by_mac, normalize_mac

    host = f"{platform.system()} {platform.machine()}"
    python = platform.python_version()
    checks = []
    lines = [f"Host: {host} / Python {python}"]
    result = {"host": host, "python": python, "checks": checks}

    def check(name, status, detail):
        checks.append({"name": name, "status": status, "detail": detail})
        lines.append(f"{status.upper().replace('_', ' ')}: {detail}")

    try:
        data = config.load_config()
        studio = config.path_setting("BAMBU_STUDIO_BIN", "studio_bin", config.default_studio_bin())
        user = config.path_setting("BAMBU_USER_DATADIR", "user_datadir", config.default_user_datadir())
        paths = {"config_path": config.home_dir() / "config.json", "workdir": config.workdir(),
                 "supervisor_dir": config.supervisor_dir(), "studio_path": studio, "presets_path": user}
        result.update({key: str(value) for key, value in paths.items()})
        for label, value in zip(("Config", "Workdir", "Supervisor", "Studio", "Presets"), paths.values()):
            lines.append(f"{label}: {value}")
        ready = studio.is_file() and os.access(studio, os.X_OK)
        check("studio", "ok" if ready else "error", "Bambu Studio executable")
        if ready and platform.system() == "Darwin":
            try:
                architectures = binary_architectures(studio)
                compatible = platform.machine() in architectures
            except (OSError, ValueError, struct.error):
                architectures, compatible = set(), False
            check("architecture", "ok" if compatible else "error", f"Studio architecture: {', '.join(sorted(architectures)) or 'unrecognized'}")
            ready = ready and compatible
        for tool in ("ffmpeg", "claude"):
            executable = os.environ.get("BAMBU_CLAUDE_BIN", "claude") if tool == "claude" else tool
            check(tool, "ok" if shutil.which(executable) else "optional_missing", tool)
        mac = str(os.environ.get("BAMBU_MAC") or data.get("printer_mac") or "").strip()
        if mac:
            normalize_mac(mac)
        has_printer = bool(os.environ.get("BAMBU_IP") or data.get("printer_ip") or mac) and bool(
            os.environ.get("BAMBU_SERIAL") or data.get("serial"))
        check("printer", "ok" if has_printer else "missing", "printer IP and serial configured")
        ok = bool(ready and has_printer)
        ip = os.environ.get("BAMBU_IP") or data.get("printer_ip")
        if live and mac:
            found = find_ip_by_mac(mac)
            check("mac", "ok" if found else "unreachable",
                  f"printer MAC resolved to {found}" if found else "printer MAC not found on the local network")
            ip = found or ip
        if live and not ip:
            ok = False
        if live and ip:
            targets = [(ip, 8883), (ip, 990), (ip, 322), (ip, 6000)]
            mini = os.environ.get("BAMBU_MINI_HOST") or data.get("mini_host")
            if mini:
                targets.append((mini, 22))
            for target, port in targets:
                try:
                    probe_port(target, port, 3.0)
                    status = "ok"
                except PrinterUnreachableError as exc:
                    status = "closed" if exc.closed else "unreachable"
                check(f"{target}:{port}", status, f"{target}:{port}")
                if port == 8883 and status != "ok":
                    ok = False
        lines.append("Access code, Keychain, Studio CLI capabilities" + (" are not checked." if live else " and live connectivity are not checked."))
        result["ok"] = ok
        print(json.dumps(result, ensure_ascii=False) if json_output else "\n".join(lines))
        return 0 if ok else 1
    except ValueError as exc:
        if json_output:
            check("configuration", "error", str(exc))
            result["ok"] = False
            print(json.dumps(result, ensure_ascii=False))
        else:
            print("\n".join(lines))
            print(f"ERROR: {exc}", file=sys.stderr)
        return 1


def _argument_type(annotation):
    args = typing.get_args(annotation)
    if type(None) in args:
        args = tuple(arg for arg in args if arg is not type(None))
        if len(args) == 1:
            annotation = args[0]
    if annotation is str:
        return str
    if annotation is bool:
        def parse_bool(value):
            if value.lower() in ("true", "1", "yes"):
                return True
            if value.lower() in ("false", "0", "no"):
                return False
            raise argparse.ArgumentTypeError("expected true/false, 1/0, or yes/no")
        return parse_bool
    def parse_json(value):
        try:
            return json.loads(value)
        except ValueError:
            return value
    return parse_json


def _images(value, directory, command, stamp, counter):
    from .registry import Image
    if isinstance(value, Image):
        directory.mkdir(parents=True, exist_ok=True)
        counter[0] += 1
        path = (directory / f"{command}-{stamp}-{counter[0]}.{value.format}").resolve()
        path.write_bytes(value.data)
        return {"image_path": str(path), "format": value.format}
    if isinstance(value, (list, tuple)):
        return [_images(v, directory, command, stamp, counter) for v in value]
    if isinstance(value, dict):
        return {k: _images(v, directory, command, stamp, counter) for k, v in value.items()}
    return value


def main(argv=None) -> int:
    from . import registry, server
    parser = argparse.ArgumentParser(prog="bambu")
    parser.add_argument("--out-dir", type=Path, default=None, help="Directory for returned images")
    subparsers = parser.add_subparsers(dest="command", required=True)
    helps = {"init": "Create the config file if missing", "doctor": "Report local paths and binaries without contacting the printer"}
    for name in helps:
        sub = subparsers.add_parser(name, help=helps[name])
        if name == "doctor":
            sub.add_argument("--live", action="store_true")
            sub.add_argument("--json", action="store_true")
    for name, function in registry.TOOLS.items():
        doc = inspect.getdoc(function) or ""
        sub = subparsers.add_parser(name.replace("_", "-"), help=doc.splitlines()[0] if doc else "",
                                    description=doc, formatter_class=argparse.RawDescriptionHelpFormatter)
        hints = typing.get_type_hints(function)
        for parameter in inspect.signature(function).parameters.values():
            sub.add_argument("--" + parameter.name.replace("_", "-"), dest=parameter.name,
                             required=parameter.default is inspect.Parameter.empty,
                             default=argparse.SUPPRESS,
                             type=_argument_type(hints.get(parameter.name, parameter.annotation)))
        sub.set_defaults(_function=function)
    args = parser.parse_args(argv)
    if args.command == "init":
        return initialize()
    if args.command == "doctor":
        return doctor(live=args.live, json_output=args.json)
    try:
        kwargs = vars(args).copy()
        function = kwargs.pop("_function")
        command = kwargs.pop("command")
        out_dir = kwargs.pop("out_dir")
        result = function(**kwargs)
        if isinstance(result, dict) and result.get("sent") is False and str(result.get("error", "")).startswith("commands disabled:"):
            raise CommandsDisabledError(result["error"])
        if isinstance(result, str):
            print(result)
        else:
            stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
            result = _images(result, out_dir or config.workdir() / "cli-out", command, stamp, [0])
            print(json.dumps(result, ensure_ascii=False, indent=2, default=str))
        return 0
    except Exception as exc:
        try:
            settings = server.resolve_printer_settings()
        except Exception:
            settings = None
        if os.environ.get("BAMBU_DEBUG") == "1":
            print(server._sanitize_text(traceback.format_exc(), settings), file=sys.stderr, end="")
        from .printer.client import PrinterAuthError, PrinterConnectionError, PrinterUnreachableError
        code = ("printer_unreachable" if isinstance(exc, PrinterUnreachableError) else
                "auth_failed" if isinstance(exc, PrinterAuthError) else
                "printer_no_report" if isinstance(exc, PrinterConnectionError) else
                "commands_disabled" if isinstance(exc, CommandsDisabledError) else
                "not_configured" if isinstance(exc, server.PrinterNotConfiguredError) else "error")
        name = "RuntimeError" if isinstance(exc, CommandsDisabledError) else "ValueError" if isinstance(exc, server.PrinterNotConfiguredError) else type(exc).__name__
        print(json.dumps({"error": server._sanitize_text(f"{name}: {exc}", settings), "code": code}, ensure_ascii=False), file=sys.stderr)
        return 1
