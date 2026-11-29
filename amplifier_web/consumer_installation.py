"""Standalone payload setup and its stable POSIX launcher binding.

Native installers select a published delivery and call prepare. Registration,
trust and browser opening remain explicit subsequent native setup operations.
The launcher enters the existing CLI and application-generation owner; this
module never chooses a newer version, stops work or owns another active pointer.
"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import platform
import shlex
import stat
import sys

from filelock import FileLock

from .consumer_bundles import _object, stage_archive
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


def _write(path, value):
    from .deployment import write_private
    write_private(path, json.dumps(value, sort_keys=True) + "\n")


def _target():
    arch = {"arm64": "aarch64", "AMD64": "x86_64"}.get(platform.machine(), platform.machine())
    return f"{sys.platform}-{arch}"


def _launcher(root):
    python = root / "bootstrap/python/bin/python3.13"
    command = [str(python), "-B", "-I", "-m", "amplifier_web.consumer_installation",
               "--installation", str(root)]
    return ("#!/bin/sh\nexec " + " ".join(shlex.quote(part) for part in command) + ' "$@"\n').encode()


def _identity(root, delivery, version, revision, target):
    return {"schemaVersion": 1, "kind": "packaged-posix-host", "root": str(root),
            "home": str(root / "app"), "bootstrap": str(root / "bootstrap/python"),
            "launcher": str(root / "bin/amplifier-unified"), "delivery": delivery,
            "version": version, "revision": revision, "target": target}


def record(home):
    """Validate the installation's binding and stable launcher, without network."""
    if os.name == "nt":
        from .windows_consumer_payload import record as native_record
        return native_record(home)
    home = _root(home)
    binding = _read(home / BINDING)
    if not isinstance(binding, dict) or set(binding) != {"schemaVersion", "root"} or binding["schemaVersion"] != 1:
        raise ValueError("The installation binding is invalid.")
    root = _root(binding["root"])
    value = _read(root / RECORD)
    from .consumer_updates import validate_delivery
    delivery = validate_delivery(value["delivery"], version=value["version"], target=value["target"])
    identity = _identity(root, delivery, value["version"], value["revision"], value["target"])
    if (home != root / "app" or value.get("phase") != "complete"
            or any(value.get(key) != item for key, item in identity.items())):
        raise ValueError("The host does not match its completed installation.")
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
        from .windows_consumer_payload import installed_target as native_target
        return native_target(home)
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


async def prepare(archive, destination, *, delivery, revision, version, target, port=8941, run=None):
    """Install or resume the same fresh payload without resolver or OS effects.

    A different delivery uses the app updater. Failures retain the setup record
    and owned files for recovery. This operation starts no host or model call.
    """
    from .consumer_updates import qualify_runtime, validate_delivery
    from .consumer_network import prepare_consumer_network
    from .application_generations import bootstrap_identity
    if os.name == "nt" or sys.platform not in {"darwin", "linux"}:
        raise ValueError("Use the native Windows setup owner on Windows.")
    if target != _target():
        raise ValueError("This download is for another kind of computer.")
    delivery = validate_delivery(delivery, version=version, target=target)
    root = _root(destination)
    identity = _identity(root, delivery, version, revision, target)
    created = False
    try:
        root.mkdir(mode=0o700)
        created = True
    except FileExistsError:
        previous = _read(root / RECORD)
        if any(previous.get(key) != item for key, item in identity.items()):
            raise ValueError("This folder holds another installation; use its normal updater.")
    with FileLock(root / ".consumer-install.lock", timeout=0, mode=0o600):
        if created:
            _write(root / RECORD, {**identity, "phase": "preparing"})
        else:
            previous = _read(root / RECORD)
            if any(previous.get(key) != item for key, item in identity.items()):
                raise ValueError("This folder's setup selection changed.")
            if previous.get("phase") == "complete":
                baseline_runtime(root / "app")
                return {**record(root / "app"), "status": "current"}
        payload = root / "bootstrap"
        if not payload.exists():
            stage_archive(archive, payload, expected_archive_sha256=delivery["sha256"],
                          expected_sha256=delivery["manifestSha256"], target=target)
        runtime = load_runtime(payload, expected_sha256=delivery["manifestSha256"])
        if any(runtime.manifest[key] != expected for key, expected in
               (("source", revision), ("version", version), ("target", target))):
            raise ValueError("The downloaded payload differs from setup's selected release.")
        qualified = await qualify_runtime(runtime, run=run)
        for name in ("app", "shared", "ownership", "workspace", "bin"):
            path = root / name
            path.mkdir(mode=0o700, exist_ok=True)
            _root(path)
        network = prepare_consumer_network(root / "app", port=port)
        _write(root / "app" / BINDING, {"schemaVersion": 1, "root": str(root)})
        from .deployment import write_file
        launcher = root / "bin/amplifier-unified"
        expected = _launcher(root)
        if launcher.exists() and launcher.read_bytes() != expected:
            raise ValueError("An earlier launcher differs; no file was replaced.")
        write_file(launcher, expected, mode=0o700)
        value = {**identity, **qualified, "phase": "complete",
                 "launcherSha256": hashlib.sha256(expected).hexdigest(),
                 "installation": bootstrap_identity(runtime.python.parent.parent),
                 "network": network, "startupRegistered": False, "browserVerified": False}
        _write(root / RECORD, value)
        return {**record(root / "app"), "status": "installed"}


def launch(root, args):
    """Enter the existing CLI from the exact stable launcher setup installed."""
    root = _root(root)
    value = record(root / "app")
    runtime = baseline_runtime(root / "app")
    if (Path(sys.prefix).resolve() != Path(value["bootstrap"])
            or not Path(__file__).resolve().is_relative_to(Path(value["bootstrap"]))):
        raise ValueError("Open Amplifier using this installation's launcher.")
    # An alternate data root would no longer be this installed host. Preserve
    # workspace choice and every ordinary CLI operation within the bound home.
    for index, argument in enumerate(args):
        if argument == "--data-dir":
            if index + 1 >= len(args) or _root(args[index + 1]) != root / "app":
                raise ValueError("The launcher belongs to a different host data folder.")
        if argument.startswith("--data-dir=") and _root(argument.split("=", 1)[1]) != root / "app":
            raise ValueError("The launcher belongs to a different host data folder.")
    os.environ.update(runtime.environment())
    os.environ.update(AMPLIFIER_WEB_HOME=str(root / "app"), AMPLIFIER_HOME=str(root / "shared"),
                      AMPLIFIER_SESSION_STATE_HOME=str(root / "ownership"))
    # The existing service installer records this stable public command rather
    # than a previous uv installation found elsewhere on the person's PATH.
    os.environ["PATH"] = os.pathsep.join((str(root / "bin"), os.environ.get("PATH", "")))
    if args == ["--consumer-wsl-keepalive"]:
        import asyncio
        from .consumer_wsl import keepalive
        return asyncio.run(keepalive(root))
    if len(args) == 2 and args[0] == "--consumer-wsl-startup":
        from .consumer_wsl import configure
        print(json.dumps(configure(root, args[1]), sort_keys=True))
        return
    if args in (["--consumer-setup-service"], ["--consumer-setup-observe"]):
        # Native setup enters through the installed launcher, so this operation
        # uses the verified bootstrap and the ordinary service/readiness owners.
        import asyncio
        from .consumer_setup import start_installed, observe_installed
        operation = observe_installed if args == ["--consumer-setup-observe"] else start_installed
        print(json.dumps(asyncio.run(operation(root)), sort_keys=True))
        return
    sys.argv = [value["launcher"], "--data-dir", str(root / "app"),
                "--workspace", str(root / "workspace"), *args]
    from .cli import main
    return main()


if __name__ == "__main__":
    if len(sys.argv) < 3 or sys.argv[1] != "--installation":
        raise SystemExit("Open Amplifier using its installed shortcut.")
    launch(sys.argv[2], sys.argv[3:])
