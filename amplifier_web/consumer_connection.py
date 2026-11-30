"""Public connection material for a native, guided browser-trust setup.

A connection offer is not authority to trust a certificate. Its digest must come
from the host the person has selected/confirmed, separately from the downloaded
offer. Native UI owns that confirmation and the operating system owns its trust
prompt. This module never transfers private keys or signs a browser in.
"""
from __future__ import annotations

import hashlib
import base64
import ipaddress
import json
import os
from pathlib import Path
import re
import socket
import ssl
import subprocess
import sys
import tempfile
from urllib.parse import urlsplit

from cryptography import x509
from cryptography.hazmat.primitives import serialization
from cryptography.x509.verification import PolicyBuilder, Store

LIMIT = 32768


def encode(value: dict) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("ascii")


def digest(value: dict) -> str:
    return hashlib.sha256(encode(value)).hexdigest()


def comparison_code(value: dict) -> str:
    """120-bit comparison shown on the original host and receiving computer."""
    text = base64.b32encode(bytes.fromhex(digest(value))[:15]).decode("ascii")
    return "-".join(text[index:index + 4] for index in range(0, len(text), 4))


def export_connection(home: Path) -> dict:
    """Return public material only; do not initialize an absent installation."""
    from .consumer_network import _identity, _read
    from .linked_instances import LinkStore, state_limit
    root = Path(home)
    identity = _identity(_read(root, "config/consumer-network.json") or b"")
    if _read(root, "config/linked-instances/v1.json", limit=state_limit()) is None:
        raise ValueError("The host's saved identity is missing.")
    with LinkStore(root).transaction() as state:
        if state["instanceId"] != identity["installationId"]:
            raise ValueError("The host's saved identities do not match.")
    value = {
        "schemaVersion": 1, "installationId": identity["installationId"],
        "origin": f"https://{identity['stableName']}:{identity['port']}",
        "rootCertificate": (_read(root, "config/tls/ca.crt") or b"").decode("ascii"),
        "serverCertificate": (_read(root, "config/tls/leaf.crt") or b"").decode("ascii"),
    }
    validate_connection(value, expected_digest=digest(value))
    return value


def validate_connection(value: dict, *, expected_digest: str) -> tuple[x509.Certificate, x509.Certificate]:
    """Verify confirmed identity, bounded trust and a real valid TLS chain."""
    if (not isinstance(value, dict) or set(value) != {
            "schemaVersion", "installationId", "origin", "rootCertificate", "serverCertificate"}
            or type(value["schemaVersion"]) is not int or value["schemaVersion"] != 1
            or not isinstance(value["installationId"], str)
            or not re.fullmatch(r"[a-f0-9]{32}", value["installationId"])
            or not isinstance(expected_digest, str)
            or not re.fullmatch(r"[a-f0-9]{64}", expected_digest)):
        raise ValueError("This connection offer is invalid.")
    raw = encode(value)
    if len(raw) > LIMIT or hashlib.sha256(raw).hexdigest() != expected_digest:
        raise ValueError("The connection does not match the host you confirmed.")
    name = f"amplifier-{value['installationId']}.local"
    origin = urlsplit(value["origin"])
    if (origin.scheme != "https" or origin.hostname != name or origin.username or origin.password
            or origin.path or origin.query or origin.fragment or origin.port is None
            or value["origin"] != f"https://{name}:{origin.port}"):
        raise ValueError("The connection address does not match this host.")
    try:
        roots = x509.load_pem_x509_certificates(value["rootCertificate"].encode("ascii"))
        leaves = x509.load_pem_x509_certificates(value["serverCertificate"].encode("ascii"))
        if len(roots) != 1 or len(leaves) != 1:
            raise ValueError("Expected one root and one server certificate.")
        root, leaf = roots[0], leaves[0]
        root.verify_directly_issued_by(root)
        basic = root.extensions.get_extension_for_class(x509.BasicConstraints)
        constraints = root.extensions.get_extension_for_class(x509.NameConstraints)
        if (not basic.critical or not basic.value.ca or basic.value.path_length != 0
                or not constraints.critical or constraints.value.excluded_subtrees
                or not constraints.value.permitted_subtrees):
            raise ValueError("Expected a root restricted to this installation.")
        allowed_dns = {name, "localhost"}
        seen_dns = set()
        for subtree in constraints.value.permitted_subtrees:
            if isinstance(subtree, x509.DNSName) and subtree.value in allowed_dns:
                seen_dns.add(subtree.value)
            elif (isinstance(subtree, x509.IPAddress)
                  and isinstance(subtree.value, (ipaddress.IPv4Network, ipaddress.IPv6Network))
                  and subtree.value.num_addresses == 1
                  and (subtree.value.network_address.is_loopback
                       or subtree.value.network_address.is_unspecified)):
                # Existing Windows key-less identities include wildcard bind
                # addresses as single-address constraints, never whole networks.
                pass
            else:
                raise ValueError("The certificate permits names outside this installation.")
        if name not in seen_dns:
            raise ValueError("The root does not cover this host's stable name.")
        PolicyBuilder().store(Store([root])).build_server_verifier(x509.DNSName(name)).verify(leaf, [])
    except Exception as exc:
        raise ValueError("This host's certificate cannot be used for browser setup.") from exc
    return root, leaf


def _probe(value: dict) -> None:
    """Prove current reachability with the confirmed root, before changing trust."""
    origin = urlsplit(value["origin"])
    context = ssl.create_default_context(cadata=value["rootCertificate"])
    try:
        with socket.create_connection((origin.hostname, origin.port), timeout=10) as connection:
            with context.wrap_socket(connection, server_hostname=origin.hostname):
                pass
    except ssl.SSLError as error:
        raise RuntimeError("The connection does not match the host you chose. "
                           "Get a fresh connection file from that host and try again.") from error
    except OSError as error:
        raise RuntimeError("This computer could not reach that Amplifier host. "
                           "Check that both computers are online and on the same network, then try again. "
                           "For another network, use the secure remote address shown on the host.") from error


def install_browser_trust(value: dict, *, expected_digest: str) -> dict:
    """Native setup seam. Call off the UI thread; an OS prompt can wait for input.

    It requires the independently confirmed offer digest. It neither discovers
    hosts nor accepts a confirmation on the person's behalf. A returned trust
    result is not proof of Edge/PWA acceptance or a completed sign-in.
    """
    root, leaf = validate_connection(value, expected_digest=expected_digest)
    if sys.platform not in {"darwin", "win32"}:
        raise RuntimeError("Guided browser connection is supported on Mac and Windows.")
    _probe(value)
    der = root.public_bytes(serialization.Encoding.DER)
    if sys.platform == "win32":
        from . import windows_trust
        if windows_trust.user_roots_disabled():
            outcome = "blocked"
        else:
            outcome = windows_trust.add_root(der)
    else:
        # security uses Security.framework's ordinary user authentication prompt.
        # The validated critical NameConstraints bound this root's authority to
        # this installation and local addresses. Use SSL-only user trust:
        # Chromium ignores macOS trust rules with a hostname PolicyString (-s).
        # Keep exact-host verification below. Never modify System.keychain or
        # answer the prompt.
        with tempfile.TemporaryDirectory(prefix="amplifier-connect-") as temporary:
            cert = Path(temporary) / "host-root.pem"
            cert.write_bytes(root.public_bytes(serialization.Encoding.PEM))
            os.chmod(cert, 0o600)
            name = urlsplit(value["origin"]).hostname
            result = subprocess.run([
                "/usr/bin/security", "add-trusted-cert", "-r", "trustRoot", "-p", "ssl",
                "-k", str(Path.home() / "Library/Keychains/login.keychain-db"),
                str(cert)], capture_output=True, check=False)
            outcome = "added" if result.returncode == 0 else "not_added"
            if outcome == "added":
                cert.write_bytes(leaf.public_bytes(serialization.Encoding.PEM))
                check = subprocess.run([
                    "/usr/bin/security", "verify-cert", "-c", str(cert), "-p", "ssl", "-s", name
                ], capture_output=True, check=False, timeout=15)
                if check.returncode != 0:
                    outcome = "not_verified"
    return {"installationId": value["installationId"], "origin": value["origin"],
            "rootSha256": hashlib.sha256(der).hexdigest(), "trust": outcome,
            "browserVerified": False}


def main(argv=None):
    """Bounded public-file adapter for native setup's included interpreter."""
    import argparse
    parser = argparse.ArgumentParser(description="Set up a verified Amplifier browser connection.")
    parser.add_argument("--offer-file", type=Path, required=True)
    parser.add_argument("--confirmed-digest", help="Exact offer digest after the person compares both computers")
    args = parser.parse_args(argv)
    try:
        from .consumer_bundles import _object
        with args.offer_file.open("rb") as stream:
            raw = stream.read(LIMIT + 1)
        if len(raw) > LIMIT:
            raise ValueError("This connection file is too large.")
        value = json.loads(raw, object_pairs_hook=_object)
        selected = digest(value)
        # Inspection validates material but grants no trust. Only the later
        # explicit comparison confirmation enters the OS trust owner.
        validate_connection(value, expected_digest=selected)
        result = {"ok": True, "origin": value["origin"], "digest": selected,
                  "comparisonCode": comparison_code(value), "trust": "not_requested"}
        if args.confirmed_digest is not None:
            result.update(install_browser_trust(value, expected_digest=args.confirmed_digest))
            result["ok"] = result["trust"] in {"added", "present"}
        print(json.dumps(result, sort_keys=True))
        return 0 if result["ok"] else 1
    except (OSError, ValueError, RuntimeError, TypeError, KeyError) as error:
        print(json.dumps({"ok": False, "message": str(error)}))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
