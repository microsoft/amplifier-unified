"""Complete host payloads under the existing native Windows setup owner.

Native setup authenticates and expands the selected release archive. This module
binds that immutable payload to the same private consumer receipt, Task Scheduler
owner, shortcuts and application generations used by the earlier installer. It
does not acquire dependencies, register a second service, or select an app pointer.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
from pathlib import Path

from . import windows_consumer_paths as locations
import re
import sys

KIND = "windows-consumer-packaged"
RECEIPT = "consumer-install.json"
QUALIFICATION = "consumer-qualified.json"
# The native command is a small bootstrap executable (5 KiB in the qualified
# producer), not the setup download. Retain the private-file owner's 1 MiB bound.
MAX_LAUNCHER_BYTES = 1024 * 1024


def target():
    """Use the same native architecture selection as online setup and updates."""
    from .release_channels import target as selected_target
    value = selected_target()
    if not value.startswith("windows-"):
        raise ValueError("Use this Windows installation's native interpreter.")
    return value


def _digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def _read(root, name):
    from .windows_files import address, directory
    root = address(root)
    with directory(root, owned_root=root, create=False) as owned:
        return json.loads(owned.read_private(name, limit=1024 * 1024))


def read(root, value=None):
    """Read the private native setup selection, without trusting environment."""
    from .windows_files import address, directory
    from .consumer_updates import validate_delivery
    root = address(root)
    value = _read(root, RECEIPT) if value is None else value
    if (not isinstance(value, dict) or set(value) not in ({
            "schema", "kind", "version", "revision", "delivery", "launcherSha256", "uv", "git"},
            {"schema", "kind", "version", "revision", "delivery", "launcherSha256", "uv", "git", "paths", "adoption"})
            or type(value.get("schema")) is not int or value["schema"] != 2 or value.get("kind") != KIND
            or not isinstance(value.get("revision"), str) or not re.fullmatch("[a-f0-9]{40}", value["revision"])
            or not isinstance(value.get("launcherSha256"), str)
            or not re.fullmatch("[a-f0-9]{64}", value["launcherSha256"])):
        raise ValueError("The packaged Windows installation receipt is invalid.")
    locations.paths(root, value)
    delivery = validate_delivery(value["delivery"], version=value["version"], target=target())
    if delivery != value["delivery"]:
        raise ValueError("The native host delivery changed.")
    expected = {"uv": root / "uv/uv.exe", "git": root / "git/cmd/git.exe"}
    from .windows_read_files import open_file
    for name, path in expected.items():
        if value[name] != str(path):
            raise ValueError("The native private helper binding changed.")
        with directory(path.parent, owned_root=root), open_file(path) as stream:
            if stream.read(2) != b"MZ":
                raise ValueError("A native private helper is missing.")
    with directory(root / "bin", owned_root=root, create=False) as owned:
        launcher = owned.read_private("amplifier-unified.exe", limit=MAX_LAUNCHER_BYTES)
    if not launcher.startswith(b"MZ") or hashlib.sha256(launcher).hexdigest() != value["launcherSha256"]:
        raise ValueError("The native command launcher changed.")
    return value


def prefix(root):
    return Path(root) / "host/python"


def runtime(root, value=None, *, verify_files=True):
    from .consumer_bundles import _regular
    from .consumer_runtime import _load_runtime_for_worker, load_runtime
    value = read(root, value)
    load = load_runtime if verify_files else _load_runtime_for_worker
    selected = load(Path(root) / "host", expected_sha256=value["delivery"]["manifestSha256"])
    if (selected.manifest["target"] != value["delivery"]["target"] or selected.manifest["version"] != value["version"]
            or selected.manifest["source"] != value["revision"]):
        raise ValueError("The packaged host differs from its native setup selection.")
    if not verify_files:
        _regular(selected.python)
    return selected


def repair_snapshot(folder, *, expected_sha256):
    """The common observed-byte proof for a privately bound Windows payload."""
    from .consumer_bundles import repair_snapshot as snapshot
    return snapshot(folder, expected_sha256=expected_sha256, target=target())


def installation(root, value=None):
    from .windows_files import address
    from .app_release_artifacts import source_revision
    from importlib import metadata
    root = address(root)
    value = read(root, value)
    dist = metadata.distribution("amplifier-unified")
    if (Path(sys.prefix) != prefix(root) or Path(dist.locate_file("amplifier_web")) != Path(__file__).parent
            or dist.version != value["version"] or source_revision(dist) != value["revision"]):
        raise ValueError("Use this packaged installation's original shortcut.")
    return root, value


def qualification(root, value=None):
    """The complete original audit, tied to this current native receipt."""
    from .application_generations import bootstrap_identity
    from .app_component_graph import digest, validate_graph
    value = read(root, value)
    proof = _read(root, QUALIFICATION)
    if (not isinstance(proof, dict) or set(proof) != {"schema", "receiptDigest", "installation", "qualification"}
            or type(proof["schema"]) is not int or proof["schema"] != 2
            or proof["receiptDigest"] != _digest(value)
            or proof["installation"] != bootstrap_identity(prefix(root))):
        raise ValueError("The native payload's qualification binding changed.")
    qualified = proof["qualification"]
    flags = ("ok", "isolated", "packageInEnvironment", "frontendPresent", "loginAvailable", "workerImportsAvailable")
    if (not isinstance(qualified, dict) or set(qualified) != {
            "consumerBundle", "version", "revision", "probe", "componentGraph", "componentDigest", "extras"}
            or qualified["consumerBundle"] != value["delivery"] or qualified["version"] != value["version"]
            or qualified["revision"] != value["revision"]
            or not isinstance(qualified["probe"], dict)
            or any(qualified["probe"].get(flag) is not True for flag in flags)
            or qualified["probe"].get("version") != value["version"]
            or qualified["probe"].get("stage") != "complete"
            or digest(validate_graph(qualified["componentGraph"])) != qualified["componentDigest"]):
        raise ValueError("The native payload's qualified contents changed.")
    return proof


def build_qualification_proof(root, value, checked, *, installation=None):
    """Build the canonical schema-2 qualification receipt bound to root/host/python."""
    from .application_generations import bootstrap_identity
    binding = bootstrap_identity(prefix(root)) if installation is None else installation
    return {"schema": 2, "receiptDigest": _digest(value), "installation": binding,
            "qualification": {**checked, "consumerBundle": value["delivery"],
                              "version": value["version"], "revision": value["revision"]}}


def audit(root):
    from .consumer_updates import qualify_runtime
    from .deployment import write_private
    root, value = installation(root)
    selected = runtime(root, value)
    checked = asyncio.run(qualify_runtime(selected))
    proof = build_qualification_proof(root, value, checked)
    write_private(root / QUALIFICATION, json.dumps(proof), owned_root=root)
    return {"ok": True, "version": value["version"], "revision": value["revision"],
            "packageCount": len(checked["componentGraph"]), "modelRequests": 0}


def record(home):
    home = Path(home)
    root = locations.from_home(home)
    value = read(root)
    proof = qualification(root, value)
    return {**proof["qualification"], "root": str(root), "home": str(home),
            "payload": str(root / "host"),
            "bootstrap": str(prefix(root)), "launcher": str(root / "bin/amplifier-unified.exe"),
            "delivery": value["delivery"], "target": value["delivery"]["target"],
            "installation": proof["installation"]}


def installed_target(home):
    from . import windows_service, application_generations as generations
    value = record(home)
    owned = windows_service.installed_target(home)
    if owned != (Path(value["bootstrap"]), Path(value["launcher"])):
        raise ValueError("This process is not the owned packaged background host.")
    if Path(sys.prefix) == Path(value["bootstrap"]):
        python = runtime(Path(value["root"])).python
    else:
        active = generations.active(home)
        if (active is None or active["prefix"] != Path(sys.prefix)
                or active["bootstrap"] != value["installation"]):
            raise ValueError("This process differs from the native host selection.")
        python = generations.executable(active)
    if not Path(__file__).resolve().is_relative_to(Path(sys.prefix).resolve()):
        raise ValueError("A source checkout cannot claim an installed native host.")
    return {"bootstrap": Path(value["bootstrap"]), "launcher": Path(value["launcher"]),
            "python": python, "identity": value["installation"], "record": value}


def bootstrap(python, home):
    """Resolve a task's prefix, retaining the earlier venv layout unchanged."""
    python, home = Path(python), Path(home)
    root = python.parent.parent.parent
    if python.parent == prefix(root):
        if locations.from_home(home) != root or python.name.lower() not in {"python.exe", "pythonw.exe"}:
            raise ValueError("The task differs from the native payload entry.")
        read(root)
        return prefix(root)
    return python.parent.parent


def bootstrap_python(bootstrap, home):
    bootstrap = Path(bootstrap)
    root = bootstrap.parent.parent
    if bootstrap == prefix(root):
        record(home)
        return bootstrap / "python.exe"
    return bootstrap / "Scripts/python.exe"


def apply_environment(home, verified_runtime, *, verify_files=True):
    """Use this launch's verified selection, or verify its installed baseline."""
    import os
    selected = {}
    if verified_runtime is not None:
        selected = verified_runtime.environment()
    elif Path(sys.prefix) == prefix(Path(sys.prefix).parent.parent):
        value = record(home)
        loaded = runtime(Path(value["root"])) if verify_files else runtime(Path(value["root"]), verify_files=False)
        selected = loaded.environment()
    for name in ("AMPLIFIER_CONSUMER_BUNDLE", "AMPLIFIER_CONSUMER_BUNDLE_SHA256", "AMPLIFIER_RUNTIME_IMMUTABLE"):
        os.environ.pop(name, None)
    os.environ.update(selected)
    if selected:
        # Packaged launchers never acquire registry packages. GitHub delivery
        # and real providers stay available; this is package-client policy.
        os.environ.update(UV_NO_INDEX="1", PIP_NO_INDEX="1")
        sys.dont_write_bytecode = True


def _observe_active(active):
    """Check active-generation binding and interpreter presence without full payload hashing."""
    from .application_generations import bootstrap_identity
    from .consumer_bundles import _regular
    validated = json.loads((Path(active["folder"]) / "validated.json").read_text())
    if "consumerBundle" in validated:
        from .consumer_updates import selected_runtime
        runtime = selected_runtime(active["folder"], validated, verify_files=False)
        if (Path(active["prefix"]) != runtime.folder / "python"
                or active["componentDigest"] != validated["componentDigest"]):
            raise ValueError("Consumer launch target differs from its qualified receipt")
        pythonw = runtime.python.with_name("pythonw.exe")
    else:
        artifact = validated.get("artifact")
        active_prefix = Path(active["prefix"])
        if artifact is not None and bootstrap_identity(active_prefix) != validated.get("installation"):
            raise ValueError("Active app installation changed; its generation was preserved")
        pythonw = active_prefix / "Scripts/pythonw.exe"
    _regular(pythonw)


async def observe_installed(root, *, verify_files=False):
    """Native-client observation from the qualified stable command, read only."""
    from . import windows_service, application_generations as generations
    from .installation_health import status
    root, _ = installation(root)
    home = locations.home(root)
    value = record(home)
    _, spec = await asyncio.to_thread(windows_service._read, home)
    if spec is not None and bootstrap(spec.python, home) != prefix(root):
        raise ValueError("This background task belongs to another installation.")
    active = generations.active(home)
    if active is not None:
        if active["bootstrap"] != value["installation"]:
            raise ValueError("This active app belongs to another native installation.")
        if verify_files:
            generations.verify_candidate(active)
        else:
            _observe_active(active)
    # Read current state; explicit Start/Restart owns the readiness wait.
    health = await status(home, wait=0)
    registered = spec is not None
    ready = registered and health.get("ok") is True and generations.active(home) == active
    from .consumer_network import existing_network
    network = existing_network(home)
    selected = active or value
    return {"schemaVersion": 1, "ok": ready, "status": "current", "root": str(root), "home": str(home),
            "version": selected["version"], "revision": selected["revision"], "launcher": value["launcher"],
            "service": {"requested": True, "registered": registered, "ready": ready,
                        "health": health, "message": health.get("message")},
            "network": network, "browserTrustVerified": False}


async def start_installed(root):
    """Keep native setup/service ownership when a companion resumes setup."""
    from .windows_consumer import launch
    await launch(root, open_browser=False)
    return await observe_installed(root, verify_files=True)


_CLI_SUBCOMMANDS = frozenset({
    "serve", "open", "acp", "run", "continue", "tool", "access", "tui",
    "config", "service", "update", "channel", "runtime", "browsers",
    "setup-tls", "repair", "uninstall", "reset", "doctor", "completion",
    "linked-instances",
})
_CLI_CONFIG_SUBCOMMANDS = frozenset({"list", "get", "set", "reset"})


def _strip_leading_data_dir(arguments):
    items = list(arguments)
    index = 0
    while index < len(items):
        if items[index] == "--data-dir":
            if index + 1 >= len(items):
                return None
            index += 2
        elif items[index].startswith("--data-dir="):
            index += 1
        else:
            break
    return items[index:]


def _parse_wait(raw_wait):
    if not (raw_wait.isascii() and raw_wait.isdigit()) or len(raw_wait) > 4:
        return None
    wait = int(raw_wait)
    return wait if 0 <= wait <= 120 else None


def _parse_readonly_service_status(arguments):
    """Parse exact read-only `service status` invocations for the fast path, else return None.

    Mirrors cli.py's argparse grammar: `--data-dir` is accepted only before
    `service`, and only `--json`, `--verbose`, and `--wait <0..120>` are accepted
    after `service status`. Any `--workspace`, unknown flag, or other command
    returns None so it takes the full verification + delegation path.
    """
    tail = _strip_leading_data_dir(arguments)
    if tail is None or tail[:2] != ["service", "status"]:
        return None
    as_json, verbose, wait = False, False, 0
    rest = iter(tail[2:])
    for arg in rest:
        if arg == "--json":
            as_json = True
        elif arg == "--verbose":
            verbose = True
        elif arg == "--wait" or arg.startswith("--wait="):
            raw = next(rest, None) if arg == "--wait" else arg.partition("=")[2]
            parsed = _parse_wait(raw) if raw is not None else None
            if parsed is None:
                return None
            wait = parsed
        else:
            return None
    return {"as_json": as_json, "verbose": verbose, "wait": wait}


def _parse_service_stop(arguments):
    """Return True for exact `service stop` invocations that can skip full file hashing.

    Mirrors cli.py's argparse grammar: `--data-dir` is accepted only before
    `service`, and only `--json`, `--verbose`, and `--wait <0..120>` are accepted
    after `service stop`. Any `--replace`, `--workspace`, unknown flag, or other
    command returns False so it takes the full verification + delegation path.
    """
    tail = _strip_leading_data_dir(arguments)
    if tail is None or tail[:2] != ["service", "stop"]:
        return False
    rest = iter(tail[2:])
    for arg in rest:
        if arg in ("--json", "--verbose"):
            continue
        if arg == "--wait" or arg.startswith("--wait="):
            raw = next(rest, None) if arg == "--wait" else arg.partition("=")[2]
            if raw is None or _parse_wait(raw) is None:
                return False
        else:
            return False
    return True


def _parse_metadata_command(arguments):
    """Return a tagged metadata command for exact `--version` / `-h` / `--help` invocations.

    Mirrors cli.py's argparse grammar: optional leading `--data-dir` followed by
    either `--version`, `-h`/`--help`, `<subcommand> -h|--help`, or
    `config <subcommand> -h|--help`. Any other option, extra argument, or unknown
    subcommand returns None so it takes the full verification + delegation path.
    """
    tail = _strip_leading_data_dir(arguments)
    if not tail:
        return None
    if tail == ["--version"]:
        return ("version",)
    if tail in (["-h"], ["--help"]):
        return ("help", tail)
    if len(tail) == 2 and tail[0] in _CLI_SUBCOMMANDS and tail[1] in ("-h", "--help"):
        return ("help", tail)
    if (len(tail) == 3 and tail[0] == "config"
            and tail[1] in _CLI_CONFIG_SUBCOMMANDS and tail[2] in ("-h", "--help")):
        return ("help", tail)
    return None


def _observed_active_version(home, value, installed_record):
    """Validate an active generation (when newer or equal) without full payload hashing."""
    from . import application_generations as generations
    from .app_updates import version_tuple
    active = generations.active(home)
    if (active is not None
            and active.get("bootstrap") == installed_record["installation"]
            and version_tuple(value["version"]) <= version_tuple(active["version"])):
        _observe_active(active)
        return active["version"]
    return value["version"]


def main(argv=None):
    """The native command entry delegates to the ordinary app CLI and updater."""
    import argparse
    import os
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("arguments", nargs=argparse.REMAINDER)
    args = parser.parse_args(argv)
    root, value = installation(args.root)
    home = locations.home(root)
    installed_record = record(home)
    arguments = args.arguments[1:] if args.arguments[:1] == ["--"] else args.arguments
    readonly_service_status = _parse_readonly_service_status(arguments)
    service_stop = _parse_service_stop(arguments)
    metadata_command = _parse_metadata_command(arguments)
    verify_files = (
        arguments != ["--consumer-setup-observe"]
        and readonly_service_status is None
        and not service_stop
        and metadata_command is None
    )
    from .windows_consumer import environment
    os.environ.update(environment(root, value, verify_files=verify_files))
    if arguments in (["--consumer-setup-observe"], ["--consumer-setup-service"]):
        operation = observe_installed if arguments == ["--consumer-setup-observe"] else start_installed
        print(json.dumps(asyncio.run(operation(root)), sort_keys=True))
        return
    for index, argument in enumerate(arguments):
        if argument == "--data-dir" and (index + 1 >= len(arguments) or Path(arguments[index + 1]) != home):
            raise ValueError("This command belongs to another data folder.")
        if argument.startswith("--data-dir=") and Path(argument.partition("=")[2]) != home:
            raise ValueError("This command belongs to another data folder.")
    if metadata_command is not None:
        if metadata_command[0] == "version":
            version = _observed_active_version(home, value, installed_record)
            print(f"amplifier {version}")
            return
        sys.argv = [str(root / "bin/amplifier-unified.exe"), *metadata_command[1]]
        from .cli import _parse
        _parse()
        raise RuntimeError("Metadata help command did not exit as expected.")
    if readonly_service_status is not None:
        _observed_active_version(home, value, installed_record)
        from .host_dependencies import prepare_environment
        prepare_environment()
        from .cli import run_service_status
        run_service_status(home, **readonly_service_status)
        return
    if service_stop:
        from .host_dependencies import prepare_environment
        prepare_environment()
        from .cli import run_service_stop
        run_service_stop(home)
        return
    sys.argv = [str(root / "bin/amplifier-unified.exe"), *arguments]
    from .application_generations import delegate
    delegate()
    from .cli import main as cli_main
    cli_main()


if __name__ == "__main__":
    main()
