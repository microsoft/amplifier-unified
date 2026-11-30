"""Validate an existing complete POSIX installation and its stable launcher.

Fresh installation, native registration and adoption remain with the installer.
This module only reads its completed records; application_generations owns updates.
"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import shlex
import stat
import sys

from .consumer_bundles import _object
from .consumer_runtime import load_runtime

RECORD = "consumer-installation.json"
BINDING = "config/consumer-installation.json"


def _root(value):
    path = Path(value).expanduser().absolute()
    if path.resolve() != path or any(ord(c) < 32 or ord(c) == 127 for c in str(path)):
        raise ValueError("The installation folder must have a direct, ordinary path.")
    return path


def _read(path):
    path = _root(path)
    info = path.stat()
    if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
            or info.st_size > 1024 * 1024 or info.st_uid != os.getuid()
            or stat.S_IMODE(info.st_mode) & 0o077):
        raise ValueError("The installation record is not private to this account.")
    return json.loads(path.read_bytes(), object_pairs_hook=_object)


def _launcher(root):
    python = root / "bootstrap/python/bin/python3.13"
    command = [str(python), "-B", "-I", "-m", "amplifier_web.consumer_installation",
               "--installation", str(root)]
    return ("#!/bin/sh\nexec " + " ".join(shlex.quote(part) for part in command) + ' "$@"\n').encode()


def paths(root, value=None):
    """The bound writable roots; existing installations keep their original paths."""
    value = value or {}
    selected = value.get("paths")
    if selected is None:
        return {key: root / name for key, name in
                (("home", "app"), ("shared", "shared"), ("ownership", "ownership"), ("workspace", "workspace"))}
    if not isinstance(selected, dict) or set(selected) != {"home", "shared", "ownership", "workspace"}:
        raise ValueError("The existing installation paths are invalid.")
    return {key: _root(path) for key, path in selected.items()}


def installation_home(root):
    return paths(root, _read(root / RECORD))["home"]


def adoption_identity(root, value):
    """Bind explicit POSIX paths to their saved identity, without loading setup."""
    path = root / "adoption-backup/identity.json"
    original = _read(path)
    receipt = value["adoption"]
    if (receipt.get("identitySha256") != hashlib.sha256(path.read_bytes()).hexdigest()
            or original.get("paths") != value.get("paths")
            or any(original.get(key) != receipt.get(key) for key in
                   ("snapshot", "bootstrap", "servicePath", "serviceSha256", "pointerSha256",
                    "retainedWorker", "retainedWorkerResult"))):
        raise ValueError("The original installation identity changed; its files were kept.")
    return original


def _identity(root, delivery, version, revision, target, *, existing=None):
    return {"schemaVersion": 1, "kind": "packaged-posix-host", "root": str(root),
            "home": str(paths(root, {"paths": existing} if existing else {})["home"]),
            **({"paths": existing} if existing else {}), "bootstrap": str(root / "bootstrap/python"),
            "launcher": str(root / "bin/amplifier-unified"), "delivery": delivery,
            "version": version, "revision": revision, "target": target}


def record(home):
    """Validate the installation's binding and stable launcher, without network."""
    if os.name == "nt":
        raise ValueError("This runtime supports existing POSIX consumer installations; use the Windows installation owner.")
    home = _root(home)
    binding = _read(home / BINDING)
    if not isinstance(binding, dict) or set(binding) != {"schemaVersion", "root"} or binding["schemaVersion"] != 1:
        raise ValueError("The installation binding is invalid.")
    root = _root(binding["root"])
    value = _read(root / RECORD)
    from .consumer_updates import validate_delivery
    delivery = validate_delivery(value["delivery"], version=value["version"], target=value["target"])
    identity = _identity(root, delivery, value["version"], value["revision"], value["target"],
                         existing=value.get("paths"))
    if (home != paths(root, value)["home"] or value.get("phase") != "complete"
            or any(value.get(key) != item for key, item in identity.items())):
        raise ValueError("The host does not match its completed installation.")
    if "paths" in value:
        adoption_identity(root, value)
    launcher = _root(value["launcher"])
    info = launcher.stat()
    expected = _launcher(root)
    if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_uid != os.getuid()
            or stat.S_IMODE(info.st_mode) != 0o700 or launcher.read_bytes() != expected
            or value.get("launcherSha256") != hashlib.sha256(expected).hexdigest()):
        raise ValueError("The installed launcher changed; preserve this installation for recovery.")
    from .application_generations import bootstrap_identity
    if value.get("installation") != bootstrap_identity(value["bootstrap"]):
        raise ValueError("The installation's bootstrap changed.")
    from .app_component_graph import digest, validate_graph
    if digest(validate_graph(value.get("componentGraph"))) != value.get("componentDigest"):
        raise ValueError("The initial package qualification changed.")
    return value


def baseline_runtime(home):
    """Read the baseline from setup evidence, never from environment alone."""
    value = record(home)
    runtime = load_runtime(Path(value.get("payload", Path(value["root"]) / "bootstrap")),
                           expected_sha256=value["delivery"]["manifestSha256"])
    if any(runtime.manifest[key] != value[key] for key in ("version", "target")):
        raise ValueError("The baseline differs from its installation record.")
    if runtime.manifest["source"] != value["revision"]:
        raise ValueError("The baseline source differs from its installation record.")
    return runtime


def baseline_qualification(home):
    value = record(home)
    return {key: value[key] for key in ("probe", "componentGraph", "componentDigest", "version", "revision")} | {
        "consumerBundle": value["delivery"]}


def installed_target(home):
    """Resolve this serving process's proven original launcher and bootstrap."""
    if os.name == "nt":
        raise ValueError("This runtime supports existing POSIX consumer installations; use the Windows installation owner.")
    from .application_generations import active, executable
    value = record(home)
    baseline = baseline_runtime(home)
    prefix = Path(sys.prefix).resolve()
    if prefix == Path(value["bootstrap"]):
        python = baseline.python
    else:
        generation = active(home)
        if (generation is None or prefix != generation["prefix"].resolve()
                or generation["bootstrap"] != value["installation"]):
            raise ValueError("This process does not belong to the selected installation.")
        python = executable(generation)
    if not Path(__file__).resolve().is_relative_to(prefix):
        raise ValueError("A source checkout cannot claim an installed launcher.")
    return {"bootstrap": Path(value["bootstrap"]), "launcher": Path(value["launcher"]),
            "python": python, "identity": value["installation"], "record": value}


if __name__ == "__main__":
    raise SystemExit("Open Amplifier using the existing installation’s launcher. This module does not install or adopt a host.")
