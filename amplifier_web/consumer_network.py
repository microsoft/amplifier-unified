"""HTTPS preparation for a new packaged installation on all interfaces.

This does not start a listener, advertise a name, or install certificate trust.
The stable name is reserved installation metadata, not a claim of LAN discovery.
Existing manually configured hosts are never adopted by this installer helper.
"""
from __future__ import annotations

import hashlib
import ipaddress
import json
import os
from pathlib import Path
import re
import uuid

from filelock import FileLock

from . import deployment, tls, windows_files

_IDENTITY = "consumer-network.json"
_TLS = {"method": "ca", "cert": "config/tls/leaf.crt", "key": "config/tls/leaf.key"}


def local_browser_material(home, origin, ca_fingerprint, leaf_fingerprint):
    """Read exact local consumer certificates before native browser consent.

    This proves the limited namespace of a root, not installed browser trust.
    The caller separately observes the installed service and repeats this read
    around that observation. No files, certificate stores or hosts are changed.
    """
    from cryptography import x509
    from cryptography.exceptions import InvalidSignature, UnsupportedAlgorithm
    from cryptography.hazmat.primitives import hashes
    from .consumer_bundles import _object
    from .consumer_setup_discovery import _directory, _read as read_owned

    if (not isinstance(origin, str)
            or any(not isinstance(value, str) or not re.fullmatch(r"(?:[0-9A-F]{2}:){31}[0-9A-F]{2}", value)
                   for value in (ca_fingerprint, leaf_fingerprint))):
        raise ValueError("Choose the exact local certificates shown by Setup.")
    root = _directory(home)
    for path in (root / "config", root / "config/tls", root / "config/linked-instances"):
        _directory(path)
    names = ("config/server.yaml", "config/consumer-network.json", "config/linked-instances/v1.json",
             "config/tls/ca.crt", "config/tls/leaf.crt", "config/tls/ca.key", "config/tls/leaf.key")
    material = {name: read_owned(root / name) for name in names}
    if any(len(material[name]) > 32768 for name in names if name.endswith((".crt", ".key"))):
        raise ValueError("The local certificate material is too large.")
    identity = _identity(material["config/consumer-network.json"])
    ledger = json.loads(material["config/linked-instances/v1.json"], object_pairs_hook=_object)
    if (not isinstance(ledger, dict) or type(ledger.get("version")) is not int or ledger["version"] != 1
            or ledger.get("instanceId") != identity["installationId"]):
        raise ValueError("The saved consumer and installation identities differ.")
    expected_origins = {f"https://localhost:{identity['port']}",
                        f"https://{identity['stableName']}:{identity['port']}"}
    if origin not in expected_origins or deployment.validate_origin(origin) != origin:
        raise ValueError("Browser trust is limited to this installation's own local address.")
    config = deployment.load_server_config(root, create=False)
    # Additional remote (LAN/Tailscale) origins are allowed; loading the settings
    # has already validated every entry as an exact HTTPS origin.
    if (config["tls"] != _TLS or config["port"] != identity["port"]
            or not expected_origins <= set(config["public_origins"])):
        raise ValueError("This installation no longer has its consumer HTTPS settings.")
    # The name-constrained local certificate covers only the local names, so
    # browser trust is checked against those and never widened to remote ones.
    local_config = {**config, "public_origins": sorted(expected_origins)}
    ca_raw, leaf_raw = material["config/tls/ca.crt"], material["config/tls/leaf.crt"]
    try:
        roots, leaves = x509.load_pem_x509_certificates(ca_raw), x509.load_pem_x509_certificates(leaf_raw)
        if len(roots) != 1 or len(leaves) != 1:
            raise ValueError("Expected one local CA and one server certificate")
        ca, leaf = roots[0], leaves[0]
        fingerprints = [":".join(f"{byte:02X}" for byte in certificate.fingerprint(hashes.SHA256()))
                        for certificate in (ca, leaf)]
        if fingerprints != [ca_fingerprint, leaf_fingerprint]:
            raise ValueError("The local certificates changed before confirmation")
        _local_certificate_names(ca, leaf, identity["stableName"])
        if tls.ssl_context(root, config) is None or not all(
                check.get("ok") is True for check in tls.certificate_checks(root, local_config)):
            raise ValueError("The configured certificates or signing keys do not verify")
    except (ValueError, TypeError, InvalidSignature, UnsupportedAlgorithm,
            x509.ExtensionNotFound, x509.DuplicateExtension) as error:
        raise ValueError("The local certificates are not this installation's constrained HTTPS identity.") from error
    # Include the private keys only as change witnesses, never in the response.
    witness = {name: hashlib.sha256(raw).hexdigest() for name, raw in material.items()}
    if any(read_owned(root / name) != raw for name, raw in material.items()):
        raise ValueError("The local connection changed while Setup checked it.")
    return {"home": str(root), "origin": origin, "installationId": identity["installationId"],
            "stableName": identity["stableName"], "port": identity["port"],
            "caFingerprint": ca_fingerprint, "leafFingerprint": leaf_fingerprint,
            "trust": "not_requested"}, witness


def _local_certificate_names(ca, leaf, stable_name):
    """Refuse any CA that could grant trust outside this consumer's names."""
    from cryptography import x509
    from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID
    from datetime import UTC, datetime

    now = datetime.now(UTC)
    names = [x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, name)]) for name in tls.LOCAL_CA_NAMES]
    basic = ca.extensions.get_extension_for_class(x509.BasicConstraints)
    usage = ca.extensions.get_extension_for_class(x509.KeyUsage)
    constraints = ca.extensions.get_extension_for_class(x509.NameConstraints)
    if (ca.subject not in names or ca.issuer != ca.subject or not basic.critical
            or not basic.value.ca or basic.value.path_length != 0
            or not usage.critical or not usage.value.key_cert_sign or not usage.value.crl_sign
            or usage.value.digital_signature or usage.value.content_commitment
            or usage.value.key_encipherment or usage.value.data_encipherment or usage.value.key_agreement
            or not constraints.critical or constraints.value.excluded_subtrees
            or not ca.not_valid_before_utc <= now < ca.not_valid_after_utc
            or not leaf.not_valid_before_utc <= now < leaf.not_valid_after_utc):
        raise ValueError("The local CA shape or validity differs")
    expected_dns = {"localhost", stable_name}
    expected_ips = {ipaddress.ip_address("127.0.0.1"), ipaddress.ip_address("::1")}
    permitted = constraints.value.permitted_subtrees or []
    dns, addresses = set(), set()
    for name in permitted:
        if isinstance(name, x509.DNSName):
            dns.add(name.value)
        elif (isinstance(name, x509.IPAddress)
              and isinstance(name.value, (ipaddress.IPv4Network, ipaddress.IPv6Network))
              and name.value.num_addresses == 1):
            addresses.add(name.value.network_address)
        else:
            raise ValueError("The local CA permits a broader namespace")
    if dns != expected_dns or addresses != expected_ips or len(permitted) != 4:
        raise ValueError("The local CA permits names outside this installation")
    ca.verify_directly_issued_by(ca)
    leaf.verify_directly_issued_by(ca)
    names = leaf.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
    leaf_basic = leaf.extensions.get_extension_for_class(x509.BasicConstraints)
    leaf_usage = leaf.extensions.get_extension_for_class(x509.KeyUsage).value
    if (not leaf_basic.critical or leaf_basic.value.ca or leaf_usage.key_cert_sign
            or list(leaf.extensions.get_extension_for_class(x509.ExtendedKeyUsage).value)
            != [ExtendedKeyUsageOID.SERVER_AUTH]
            or set(names.get_values_for_type(x509.DNSName)) != expected_dns
            or set(names.get_values_for_type(x509.IPAddress)) != expected_ips or len(names) != 4):
        raise ValueError("The server certificate differs from this installation's local names")


def existing_network(home):
    """Keep the existing local address or HTTPS identity without changing it."""
    config = deployment.load_server_config(home, create=False)
    if config["tls"]["method"] == "none":
        if not deployment.config_path(home).is_file():
            raise ValueError("Keep the existing host's connection settings before using setup.")
        return {"mode": "retained-loopback-http", "origin": _existing_local_origin(home, config)}
    origins = [origin for origin in config["public_origins"] if origin.startswith("https://")]
    preferred = f"https://localhost:{config['port']}"
    fingerprint = tls.ca_fingerprint(home)
    if not fingerprint or not tls.tls_ready(home, config):
        raise ValueError("Keep this host's secure connection working before using setup. Its settings were kept.")
    if not origins:
        origins = [_existing_local_origin(home, config)]
    return {"origin": preferred if preferred in origins else origins[0],
            "caFingerprint": fingerprint, "caCertificate": str(tls.tls_dir(home) / "ca.crt")}


def _existing_local_origin(home, config):
    """Use ordinary local browser entry without publishing another address."""
    from types import SimpleNamespace
    from .update_readiness import probe_targets

    try:
        secure = config["tls"] == _TLS
        local_http = (os.name != "nt" and config["tls"] == {"method": "none", "cert": "", "key": ""}
                      and not config["public_origins"])
        if not (secure or local_http) or not all(deployment.is_loopback(bind) for bind in config["bind"]):
            raise ValueError("An existing local connection is required")
        # This is the same source as CLI open when public_origins is empty.
        # No listener is started, network request sent or credential read.
        urls, _ = probe_targets(SimpleNamespace(home=home, service=SimpleNamespace(
            server_config=config, port=config["port"])))
        if not urls:
            raise ValueError("No existing local address")
        origin = deployment.validate_origin(urls[0].removesuffix("/api/health"))
        if secure:
            checks = tls.certificate_checks(home, {**config, "public_origins": [origin]})
            if not all(check.get("ok") is True for check in checks):
                raise ValueError("The existing certificate does not verify for local entry")
        return origin
    except (OSError, ValueError, TypeError) as error:
        raise ValueError("Keep this host's connection working before using setup. Its settings were kept.") from error


def _read(root: Path, relative: str, *, limit: int = 8192) -> bytes | None:
    path = root / relative
    try:
        if os.name == "nt":
            with windows_files.directory(path.parent, owned_root=root) as pinned:
                return pinned.read_private(path.name, limit=limit)
        with path.open("rb") as stream:
            content = stream.read(limit + 1)
        if len(content) > limit:
            raise ValueError(f"Consumer installation record is too large: {relative}")
        return content
    except FileNotFoundError:
        return None


def _identity(content: bytes) -> dict:
    try:
        value = json.loads(content)
        if not isinstance(value, dict) or set(value) != {"schemaVersion", "installationId", "stableName", "port"}:
            raise ValueError
        identity = uuid.UUID(value["installationId"])
        if (type(value["schemaVersion"]) is not int or value["schemaVersion"] != 1
                or identity.hex != value["installationId"]
                or value["stableName"] != f"amplifier-{identity.hex}.local"
                or type(value["port"]) is not int or not 1 <= value["port"] <= 65535):
            raise ValueError
        return value
    except (ValueError, TypeError, KeyError, AttributeError) as exc:
        raise ValueError("Consumer installation identity is invalid; preserve it for recovery.") from exc


def _material(root: Path) -> dict[str, bytes | None]:
    return {name: _read(root, f"config/tls/{name}")
            for name in ("ca.crt", "ca.key", "leaf.crt", "leaf.key")}


def prepare_consumer_network(data_dir: Path, *, port: int = 8941) -> dict:
    """Prepare HTTPS once and return installation metadata for the installer.

    Keep ``data_dir`` outside the immutable application bundle. Repeated calls
    retain the UUID, CA, leaf and unrelated settings. A changed network setup is
    left to its configuration owner, never reset to these installation defaults.
    The returned trust/discovery fields describe work done here, not OS state.
    """
    if type(port) is not int or not 1 <= port <= 65535:
        raise ValueError("Consumer HTTPS port must be an integer from 1 through 65535.")
    root = windows_files.address(data_dir) if os.name == "nt" else Path(data_dir).expanduser().resolve()
    # Refuse existing hosts before even creating an installer lock or record.
    if (_read(root, f"config/{_IDENTITY}") is None
            and _read(root, "config/server.yaml", limit=1024 * 1024) is not None
            and _read(root, f"config/{_IDENTITY}") is None):
        raise ValueError("This host already has server configuration; consumer setup will not replace it.")
    if os.name == "nt":
        with windows_files.directory(root / "config", owned_root=root, create=True):
            pass
    else:
        (root / "config").mkdir(parents=True, exist_ok=True, mode=0o700)
    with FileLock(str(root / "config/.consumer-network.lock"), timeout=10, mode=0o600):
        content = _read(root, f"config/{_IDENTITY}")
        existing = _read(root, "config/server.yaml", limit=1024 * 1024)
        if content is None:
            if existing is not None or any(item is not None for item in _material(root).values()):
                raise ValueError("Existing server or TLS configuration will not be adopted by consumer setup.")
            from .linked_instances import LinkStore
            with LinkStore(root).transaction() as state:
                identity = uuid.UUID(state["instanceId"])
            record = {"schemaVersion": 1, "installationId": identity.hex,
                      "stableName": f"amplifier-{identity.hex}.local", "port": port}
            # Persist before certificate creation so an interrupted preparation
            # resumes this installation rather than assigning another identity.
            deployment.write_private(root / "config" / _IDENTITY,
                                     json.dumps(record, sort_keys=True) + "\n", owned_root=root)
        else:
            record = _identity(content)
            if record["port"] != port:
                raise ValueError("Consumer setup cannot change this installation's saved HTTPS port.")
            # The link ledger owns installation identity. A missing ledger
            # must not silently create a different host behind this saved name.
            from .linked_instances import LinkStore, MAX_STATE
            if _read(root, "config/linked-instances/v1.json", limit=MAX_STATE) is None:
                raise ValueError("The installation identity ledger is missing; preserve the consumer record for recovery.")
            with LinkStore(root).transaction() as state:
                matches = state["instanceId"] == record["installationId"]
            if not matches:
                raise ValueError("Consumer and linked installation identities differ; nothing was replaced.")
        origin = deployment.validate_origin(f"https://localhost:{port}")
        lan_origin = deployment.validate_origin(f"https://{record['stableName']}:{port}")
        config = deployment.load_server_config(root)
        # Wildcard listeners follow address changes and cover wired, wireless and
        # VPN interfaces without recording the current IP or choosing a device.
        # Exact origins and TLS identity remain separate from listener addresses.
        expected = {"bind": ["0.0.0.0", "::"], "port": port,
                    "public_origins": [origin, lan_origin], "tls": _TLS}
        if config["tls"] == _TLS:
            if any(config[key] != value for key, value in expected.items()):
                raise ValueError("This installation's network settings changed; consumer setup will not replace them.")
            # Never regenerate a missing CA or leaf during a repeat install.
            if not tls.tls_ready(root, config) or tls.ca_fingerprint(root) is None:
                raise ValueError("Existing consumer HTTPS material needs recovery; nothing was replaced.")
        else:
            # load_server_config may have saved defaults before an interrupted
            # first TLS preparation. Only that exact default setup is resumable.
            if config != deployment.validate_server({}):
                raise ValueError("Existing server configuration will not be replaced by consumer setup.")
            material = _material(root)
            if os.name != "nt" and any(value is not None for value in material.values()):
                if (material["ca.crt"] is None or material["ca.key"] is None
                        or (material["leaf.crt"] is None) != (material["leaf.key"] is None)):
                    raise ValueError("Incomplete HTTPS material needs recovery; the CA will not be replaced.")
            if os.name == "nt":
                # Native consumer setup uses the existing key-less identity:
                # no persistent CA signing key and no trust-store change here.
                from .windows_tls import create_identity
                create_identity(root, {**config, **expected})
            config = tls.setup_local_ca(root, {**config, **expected}, constrain_names=True)
            if not tls.tls_ready(root, config) or tls.ca_fingerprint(root) is None:
                raise ValueError("Consumer HTTPS preparation did not produce usable certificate material.")
        return {**record, "origin": origin, "lanOrigin": lan_origin,
                "caCertificate": str(tls.tls_dir(root) / "ca.crt"),
                "caFingerprint": tls.ca_fingerprint(root), "trustInstalled": False,
                "discoveryEnabled": False}
