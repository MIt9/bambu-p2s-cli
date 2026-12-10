"""Discover a camera certificate, or apply a previously recorded certificate pin.

Discovery is explicit trust-on-first-use on the known printer network. Apply mode
requires the same SHA256 certificate on the target and tests verified TLS before
writing runtime configuration. No access code is printed or stored in this bundle.
"""

import argparse
import hashlib
import json
from pathlib import Path
import socket
import ssl
import subprocess

from cryptography import x509
from cryptography.x509.oid import NameOID
from bambu_mcp import config, server


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("mode", choices=("inspect", "discover", "apply"))
    parser.add_argument("bundle", type=Path)
    args = parser.parse_args()
    settings = server.resolve_printer_settings()
    pem = ssl.get_server_certificate((settings.ip, 322), timeout=10)
    der = ssl.PEM_cert_to_DER_cert(pem)
    fingerprint = hashlib.sha256(der).hexdigest()
    certificate = x509.load_pem_x509_certificate(pem.encode())
    san_count = 0
    try:
        names = certificate.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
        san_count = len(names)
        hosts = names.get_values_for_type(x509.DNSName)
        if not hosts:
            hosts = [str(ip) for ip in names.get_values_for_type(x509.IPAddress)]
    except x509.ExtensionNotFound:
        hosts = []
    if not hosts:
        hosts = [item.value for item in certificate.subject.get_attributes_for_oid(NameOID.COMMON_NAME)]
    if not hosts:
        raise SystemExit("Camera certificate has no verifiable hostname")
    if hosts[0] != settings.serial:
        raise SystemExit("Camera certificate hostname does not match the configured printer serial")
    if args.mode in ("inspect", "discover"):
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        context.load_verify_locations(cadata=pem)
        context.verify_flags |= ssl.VERIFY_X509_PARTIAL_CHAIN
        with socket.create_connection((settings.ip, 322), timeout=10) as connection:
            with context.wrap_socket(connection, server_hostname=hosts[0]) as verified:
                verified_pin = hashlib.sha256(verified.getpeercert(binary_form=True)).hexdigest() == fingerprint
        if not verified_pin:
            raise SystemExit("Printer changed certificate during discovery")
        if args.mode == "inspect":
            print(json.dumps({"sha256": fingerprint, "san_count": san_count, "partial_chain_pin_verified": verified_pin,
                              "host_matches_serial": True}))
            return
        args.bundle.mkdir(parents=True, exist_ok=True)
        (args.bundle / "camera.pem").write_text(pem)
        (args.bundle / "camera.json").write_text(json.dumps({"sha256": fingerprint, "verify_host": hosts[0]}))
        print(json.dumps({"sha256": fingerprint, "has_san": bool(san_count),
                          "host_matches_serial": hosts[0] == settings.serial,
                          "self_signed": certificate.subject == certificate.issuer,
                          "signature": certificate.signature_algorithm_oid.dotted_string,
                          "expires": certificate.not_valid_after_utc.isoformat()}))
        return
    recorded = json.loads((args.bundle / "camera.json").read_text())
    source_pem = (args.bundle / "camera.pem").read_text()
    if (recorded["sha256"] != fingerprint or hashlib.sha256(ssl.PEM_cert_to_DER_cert(source_pem)).hexdigest() != fingerprint):
        raise SystemExit("Camera certificate differs from the recorded printer; configuration unchanged")
    from bambu_mcp.printer.camera import _find_ffmpeg, _verified_rtsp_bridge
    output = server.get_workdir() / "camera-tls-check.jpg"
    output.parent.mkdir(parents=True, exist_ok=True)
    with _verified_rtsp_bridge(settings, args.bundle / "camera.pem", recorded["verify_host"], 20) as url:
        argv = [_find_ffmpeg(), "-nostdin", "-loglevel", "error", "-rtsp_transport", "tcp",
                "-protocol_whitelist", "tcp", "-i", url,
                "-frames:v", "1", "-q:v", "3", "-y", str(output)]
        result = subprocess.run(argv, capture_output=True, text=True, timeout=20)
    if result.returncode or not output.is_file() or not output.stat().st_size:
        raise SystemExit(server._sanitize_text(result.stderr, settings))
    ca_path = config.home_dir() / "camera-ca.pem"
    ca_path.write_text(source_pem)
    data = config.load_config()
    data.update(camera_ca_file="camera-ca.pem", camera_verify_host=recorded["verify_host"])
    (config.home_dir() / "config.json").write_text(json.dumps(data, indent=2) + "\n")
    print("Camera capture succeeded with certificate verification; config updated")


if __name__ == "__main__":
    main()
