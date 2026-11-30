"""HTTPS preparation for a new packaged installation on all interfaces.

This does not start a listener, advertise a name, or install certificate trust.
The stable name is reserved installation metadata, not a claim of LAN discovery.
Existing manually configured hosts are never adopted by this installer helper.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import uuid

from filelock import FileLock

from . import deployment, tls, windows_files

_IDENTITY = "consumer-network.json"
_TLS = {"method": "ca", "cert": "config/tls/leaf.crt", "key": "config/tls/leaf.key"}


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
