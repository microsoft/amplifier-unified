"""Structured native setup entrypoint for a selected complete host payload.

The native installer supplies its verified release selection. This request is
not a release signature. Payload qualification, installation receipts, service
registration and authenticated readiness stay with their existing owners.
Windows retains its native bootstrap/consumer/service ownership until that
owner accepts the complete-payload format; it is never routed through POSIX.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys

from .consumer_bundles import _object


def request(value):
    """Validate the small native-installer request before changing any files."""
    required = {"schemaVersion", "archive", "destination", "delivery", "revision", "version", "target"}
    if (not isinstance(value, dict) or not required <= set(value)
            or set(value) - required - {"startup", "port"}
            or type(value["schemaVersion"]) is not int or value["schemaVersion"] != 1):
        raise ValueError("The installer request is invalid.")
    if not isinstance(value["revision"], str) or not re.fullmatch(r"[0-9a-f]{40}", value["revision"]):
        raise ValueError("The installer must select an exact release revision.")
    if type(value.get("startup", True)) is not bool:
        raise ValueError("The background-start selection must be true or false.")
    if type(value.get("port", 8941)) is not int or not 1 <= value.get("port", 8941) <= 65535:
        raise ValueError("The installation address is invalid.")
    for name in ("archive", "destination"):
        path = value[name]
        if (not isinstance(path, str) or not Path(path).is_absolute()
                or any(ord(char) < 32 or ord(char) == 127 for char in path)):
            raise ValueError("Installer paths must be absolute ordinary paths.")
    from .consumer_updates import validate_delivery
    selected = validate_delivery(value["delivery"], version=value["version"], target=value["target"])
    return {**value, "delivery": selected, "startup": value.get("startup", True), "port": value.get("port", 8941)}


def _background_available():
    """Check the signed-in account's existing manager without registration."""
    if sys.platform == "linux":
        if not shutil.which("systemctl"):
            return False
        from .reset import user_service_environment
        command = ["systemctl", "--user", "show-environment"]
        environment = user_service_environment()
    elif sys.platform == "darwin":
        if not shutil.which("launchctl"):
            return False
        command = ["launchctl", "print", f"gui/{os.getuid()}"]
        environment = os.environ.copy()
    else:
        return False
    try:
        return subprocess.run(command, env=environment, capture_output=True, timeout=10,
                              check=False).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


async def start_installed(root):
    """Run only inside the installed launcher; never replace an existing service.

    Repeating setup starts an identical stopped service and leaves an already
    running service alone. The normal registration owner refuses changed or
    unrelated definitions. Windows setup remains with its native owner.
    """
    from . import consumer_installation as setup, deployment_service as services
    from .installation_health import status
    root = setup._root(root)
    home = setup.installation_home(root)
    installed = setup.installed_target(home)
    value = installed["record"]
    result = {"requested": True, "registered": False, "ready": False,
              "foregroundCommand": [value["launcher"], "--no-open", "serve"]}
    # systemd expands these characters even in shell-style quoted ExecStart.
    # Keep an unusual destination usable in the foreground without publishing
    # an ambiguous command. This does not change custom service ownership.
    if sys.platform == "linux" and any(char in str(root) for char in "$%\\\"'"):
        return {**result, "reason": "background-path-unsupported",
                "message": "This installation folder cannot be used for background startup."}
    if not await asyncio.to_thread(_background_available):
        return {**result, "reason": "background-unavailable",
                "message": "Amplifier is installed. Background startup is not available for this account.",
                "nextStep": "Use the foreground launch option. On WSL, background startup requires systemd in the distribution."}
    try:
        # Registration may write the service before its manager call fails.
        # Once attempted, absence is unknown until an observation proves it.
        result["registered"] = None
        locations = setup.paths(root, value)
        if await asyncio.to_thread(services.managed, home):
            path, current = services.registration(home)
            if not services.registration_targets(current, home=home, launcher=value["launcher"],
                    workspace=locations["workspace"], ownership=locations["ownership"]):
                raise ValueError("The installed service changed. Its registration was kept.")
            # The registered launcher already owns its environment. A new
            # Setup process's PATH is not authority to rewrite that service.
            await asyncio.to_thread(services.command, "start", home)
            registration = {"status": "current", "path": str(path)}
        else:
            registration = await asyncio.to_thread(services.install, home, locations["workspace"])
        result.update(registration=registration, registered=await asyncio.to_thread(services.managed, home))
        health = await status(home, wait=60)
        result.update(health=health, ready=health.get("ok") is True)
        if not result["ready"]:
            result.update(reason="host-not-ready", message=health.get("message", "Amplifier has not finished starting."))
        # Save observation only; this is not a new pointer, service owner or
        # startup acknowledgement. Browser/OS trust remains independently checked.
        from filelock import FileLock
        with FileLock(root / ".consumer-install.lock", timeout=0, mode=0o600):
            current = setup.record(home)
            setup._write(root / setup.RECORD, {**current, "startupRegistered": result["registered"]})
        return result
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
        return {**result, "reason": ("background-outcome-unknown" if result["registered"] is None
                                     else "background-setup-failed"),
                "message": "Amplifier is installed, but background startup needs attention.",
                "detail": str(error)}


async def _start(launcher):
    # Call the stable installed entry, rather than importing a source checkout
    # into the new host. Its final line is the structured result; preceding
    # service-manager output is diagnostic text, not proof of readiness.
    process = await asyncio.create_subprocess_exec(
        str(launcher), "--consumer-setup-service", stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE)
    try:
        output, error = await asyncio.wait_for(process.communicate(), timeout=180)
    except BaseException:
        if process.returncode is None:
            process.kill()
            await process.wait()
        raise
    if process.returncode:
        raise RuntimeError("The installed background setup did not complete: " + error.decode(errors="replace")[-2048:])
    try:
        result = json.loads(output.decode().splitlines()[-1], object_pairs_hook=_object)
        if (not isinstance(result, dict) or result.get("requested") is not True
                or type(result.get("ready")) is not bool
                or (type(result.get("registered")) is not bool and not (
                    result.get("registered") is None
                    and result.get("reason") == "background-outcome-unknown"))
                or (result["ready"] and result.get("registered") is not True)):
            raise ValueError
        return result
    except (ValueError, IndexError, UnicodeError) as error:
        raise RuntimeError("The installed setup did not return a valid readiness result.") from error


async def _observe(launcher):
    """Observe through the installed entry, not the setup process's prefix."""
    process = await asyncio.create_subprocess_exec(str(launcher), "--consumer-setup-observe",
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
    try:
        stdout, _ = await asyncio.wait_for(process.communicate(), timeout=30)
    except BaseException:
        if process.returncode is None:
            process.kill()
            await process.wait()
        raise
    if len(stdout) > 1024 * 1024 or process.returncode or not stdout.splitlines():
        raise ValueError("The installed launcher could not confirm Amplifier's state.")
    value = json.loads(stdout.splitlines()[-1], object_pairs_hook=_object)
    if (not isinstance(value, dict) or value.get("schemaVersion") != 1
            or type(value.get("ok")) is not bool or not isinstance(value.get("service"), dict)):
        raise ValueError("The installed launcher returned an unrecognized observation.")
    return value


async def observe_installed(root):
    """Reopen native setup without reinstalling, updating or restarting a host.

    The installed launcher has already validated its payload and binding. Use
    the ordinary service identity and authenticated health reader; a saved
    registration alone never establishes that this installation is ready.
    """
    from . import consumer_installation as setup
    root = setup._root(root)
    home = setup.installation_home(root)
    value = setup.installed_target(home)["record"]
    return await _observe_installed(root, home, value)


async def _observe_installed(root, home, value):
    """Observe after this invocation's launcher/payload admission, without repeating it."""
    from . import consumer_installation as setup, deployment_service as services
    from .installation_health import status, started_identity
    if setup.record(home) != value:
        raise ValueError("The installation changed while its status was being read. Check again.")
    baseline = {"version": value["version"], "revision": value["revision"]}
    selected = started_identity(home, baseline)
    registered = await asyncio.to_thread(services.managed, home)
    # Read current state; explicit Start/Restart owns the readiness wait.
    health = await status(home, wait=0)
    ready = (registered is True and health.get("ok") is True
             and started_identity(home, baseline) == selected)
    from .consumer_network import existing_network
    network = existing_network(home)
    return {"schemaVersion": 1, "ok": ready, "status": "current",
            "root": str(root), "home": str(home), "version": selected["version"],
            "revision": selected["revision"], "launcher": value["launcher"],
            "service": {"requested": True, "registered": registered, "ready": ready,
                        "health": health, "message": health.get("message")},
            "network": network,
            "browserTrustVerified": False}


async def install(value):
    """Shared headless/native-client setup API, with no browser or trust prompts."""
    selected = request(value)
    from .consumer_installation import prepare
    prepared = await prepare(selected["archive"], selected["destination"],
                             delivery=selected["delivery"], revision=selected["revision"],
                             version=selected["version"], target=selected["target"], port=selected["port"])
    service = {"requested": False, "registered": False, "ready": False}
    if selected["startup"]:
        try:
            service = await _start(prepared["launcher"])
        except (OSError, ValueError, RuntimeError, TimeoutError) as error:
            service = {"requested": True, "registered": None, "ready": False,
                       "reason": "background-outcome-unknown", "detail": str(error),
                       "message": "Amplifier is installed. Check its background status before trying again."}
    return {"schemaVersion": 1, "ok": not selected["startup"] or service["ready"] is True,
            "status": prepared["status"], "root": prepared["root"], "home": prepared["home"],
            "version": prepared["version"], "revision": prepared["revision"],
            "launcher": prepared["launcher"], "service": service, "network": prepared["network"],
            "browserTrustVerified": False}


def main(argv=None):
    parser = argparse.ArgumentParser(description="Install a selected packaged Amplifier host.")
    parser.add_argument("--request", type=Path, required=True, help="Native installer's selected local request JSON")
    args = parser.parse_args(argv)
    try:
        with args.request.open("rb") as stream:
            raw = stream.read(65537)
        if len(raw) > 65536:
            raise ValueError("The installer request is too large.")
        from .consumer_setup_operations import request as operation_request
        result = asyncio.run(operation_request(json.loads(raw, object_pairs_hook=_object)))
    except (OSError, ValueError, KeyError, TypeError, RuntimeError) as error:
        result = {"schemaVersion": 1, "ok": False, "status": "setup-failed", "message": str(error)}
    print(json.dumps(result, sort_keys=True))
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
