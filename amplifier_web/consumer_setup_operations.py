"""Durable setup commands composing the installation and service owners.

An operation receipt records intent before effects. Observing an interrupted
command never repeats it, starts a host, or replaces an uncertain registration.
"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re
import stat
import uuid

from filelock import FileLock

from . import consumer_installation as installation

RECORD = "consumer-setup-operation.json"


def _fingerprint(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def _handle(value):
    if (not isinstance(value, dict) or set(value) != {"id", "root"}
            or not isinstance(value["id"], str) or not re.fullmatch("[a-f0-9]{32}", value["id"])):
        raise ValueError("Choose the saved setup operation.")
    root = installation._root(value["root"])
    saved = installation._read(root / RECORD)
    if (saved.get("schemaVersion") != 1 or saved.get("id") != value["id"]
            or saved.get("root") != str(root)):
        raise ValueError("This setup operation belongs to another installation.")
    return root, saved


def _save(root, saved):
    installation._write(root / RECORD, saved)


def _create_root(root):
    """Create missing private parents after selection, refusing redirected paths."""
    missing, current = [], root
    while not current.exists():
        missing.append(current)
        current = current.parent
    installation._root(current)
    info = current.stat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o022:
        raise ValueError("Choose an installation folder owned by this account.")
    for path in reversed(missing):
        try:
            path.mkdir(mode=0o700)
        except FileExistsError:
            installation._root(path)
            info = path.stat()
            if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o022:
                raise ValueError("The installation folder changed before setup.")
    if any(root.iterdir()):
        raise ValueError("The installation folder changed before setup. Its files were kept.")


def _result(saved, *, status=None, message=None, **extra):
    state = status or saved["phase"]
    return {"schemaVersion": 1, "ok": state != "failed", "kind": saved["kind"],
            "operation": {"id": saved["id"], "root": saved["root"]},
            "status": state, "message": message or saved.get("message", ""),
            "root": saved["root"],
            "canActivate": state in {"prepared", "waiting"},
            "canStart": state == "installed" and saved["phase"] in {"installed", "ready"},
            **{key: saved[key] for key in ("home", "launcher", "network", "service", "version", "revision")
               if key in saved}, **extra}


async def discover(destination):
    from . import consumer_setup_discovery as discovery
    root = installation._root(destination)
    if os.path.lexists(root / RECORD):
        saved = installation._read(root / RECORD)
        return await observe({"id": saved.get("id"), "root": str(root)})
    found = discovery.discover(root)
    if found.get("kind") == "consumer":
        from .consumer_setup import _observe
        try:
            current = await _observe(found["launcher"])
            found.update({k: current[k] for k in ("home", "launcher", "service", "network", "version", "revision")})
            found["status"] = "ready" if current["ok"] else "installed"
        except (OSError, ValueError, RuntimeError, TimeoutError):
            found["status"] = "installed"
    return found


async def prepare(value):
    from . import consumer_adoption as adoption, consumer_setup_discovery as discovery
    from .consumer_setup import request as payload_request
    allowed = {"schemaVersion", "action", "archive", "destination", "delivery", "revision",
               "version", "target", "selection", "startup", "port", "makeSharedPrivate"}
    if set(value) - allowed or "selection" not in value:
        raise ValueError("Choose the installation that Setup found before continuing.")
    if "makeSharedPrivate" in value and type(value["makeSharedPrivate"]) is not bool:
        raise ValueError("The folder privacy choice must be true or false.")
    payload = payload_request({k: v for k, v in value.items()
                               if k not in {"action", "selection", "makeSharedPrivate"}})
    root = installation._root(payload["destination"])
    fingerprint = _fingerprint(value)
    if os.path.lexists(root / RECORD):
        previous = installation._read(root / RECORD)
        if previous.get("requestSha256") != fingerprint:
            raise ValueError("Another setup operation is saved here. Check its progress first.")
        return await observe({"id": previous.get("id"), "root": str(root)})
    found = discovery.discover(root)
    if found.get("kind") not in {"fresh", "script"}:
        raise ValueError(found.get("message") or "Use this installation's normal updater.")
    if found.get("selection") != value["selection"]:
        raise ValueError("The installation changed. Check it again before continuing.")
    privacy = found.get("sharedFolderPrivacy")
    if privacy and value.get("makeSharedPrivate") is not True:
        raise ValueError("Confirm making this Amplifier folder private before continuing. Its files were kept.")
    if value.get("makeSharedPrivate") is True and not privacy:
        raise ValueError("The folder privacy choice no longer matches this installation. Check it again.")
    locations, selected_ownership = (discovery.resolve(value["selection"], root,
        allow_private_folder=bool(privacy), with_ownership=True) if found["kind"] == "script" else (None, None))
    if locations and "port" in value:
        raise ValueError("Keep the existing installation's address and port when updating it.")
    # Reserve the software folder with the same identity prepare validates.
    # Existing data is never inside this new folder or copied into it.
    if locations and any(root == locations[key] or root.is_relative_to(locations[key])
                         for key in ("home", "shared", "ownership")):
        raise ValueError("Keep the application outside the existing data folders.")
    _create_root(root)
    startup = (value.get("startup", found.get("service", {}).get("state") == "running")
               if locations else payload["startup"])
    saved = {"schemaVersion": 1, "id": uuid.uuid4().hex, "root": str(root),
             "requestSha256": fingerprint, "kind": found["kind"], "phase": "preparing",
             "startup": startup, "version": payload["version"],
             "revision": payload["revision"]}
    _save(root, saved)
    identity = installation._identity(root, payload["delivery"], payload["version"],
        payload["revision"], payload["target"],
        existing={k: str(locations[k]) for k in ("home", "shared", "ownership", "workspace")}
            if locations else None)
    installation._write(root / installation.RECORD, {**identity, "phase": "preparing"})
    with FileLock(root / ".consumer-setup-operation.lock", timeout=0, mode=0o600):
        securing = False
        try:
            if privacy:
                saved.update(phase="securing-shared-folder",
                             sharedFolderPrivacy={"status": "started", "path": privacy["path"]},
                             message="Making your Amplifier folder private.")
                _save(root, saved)
                securing = True
                proof = discovery.make_shared_private(value["selection"], root)
                saved.update(phase="preparing", sharedFolderPrivacy={"status": "completed", **proof})
                _save(root, saved)
                securing = False
            options = {k: payload[k] for k in ("delivery", "revision", "version", "target")}
            if locations:
                result = await adoption.prepare_existing(payload["archive"], root,
                    **{k: locations[k] for k in ("home", "shared", "ownership", "workspace", "bootstrap")},
                    expected_ownership=selected_ownership, **options)
            else:
                result = await installation.prepare(payload["archive"], root,
                    port=payload["port"], **options)
            saved.update({k: result[k] for k in ("home", "launcher", "network")})
            saved.update(phase="prepared", message="Amplifier is ready to finish setup.")
        except Exception as error:
            if securing:
                saved["sharedFolderPrivacy"]["status"] = "unknown"
            saved.update(phase="unknown" if securing else "failed", message=str(error))
        _save(root, saved)
    return _result(saved)


async def activate(operation):
    from . import consumer_adoption as adoption, installation_health
    from .consumer_setup import _start
    root, saved = _handle(operation)
    with FileLock(root / ".consumer-setup-operation.lock", timeout=0, mode=0o600):
        root, saved = _handle(operation)
        if saved["phase"] not in {"prepared", "waiting"}:
            return await observe(operation)
        if saved["kind"] == "script":
            state = installation_health.service_state(Path(saved["home"]))
            if state == "running":
                # This explicit Update action can pause the selected idle host
                # through its original normal owner. Record intent before the
                # manager call, and never replay an unconfirmed stop.
                saved.update(phase="stopping", message="Pausing Amplifier to finish the update.")
                _save(root, saved)
                try:
                    await adoption.pause_existing(root)
                except adoption.PauseRefused as error:
                    saved.update(phase="waiting", message=str(error))
                    _save(root, saved)
                    return _result(saved, service={"state": state, "ready": False})
                except Exception as error:
                    saved.update(phase="unknown", message=f"Could not confirm the pause: {error} Check progress before recovery.")
                    _save(root, saved)
                    return _result(saved)
            elif state != "stopped":
                saved.update(phase="waiting", message="Amplifier's background service could not be identified as running or stopped. Check its service status before continuing; your chats and settings are kept.")
                _save(root, saved)
                return _result(saved, service={"state": state, "ready": False})
        saved.update(phase="activating", message="Finishing Amplifier setup.")
        _save(root, saved)
        try:
            if saved["kind"] == "script":
                outcome = await adoption.activate_existing(root, startup=saved["startup"])
                service = {"requested": saved["startup"], "registered": True,
                           "ready": outcome["ready"], "health": outcome["health"]}
            elif saved["startup"]:
                service = await _start(saved["launcher"])
            else:
                service = {"requested": False, "registered": False, "ready": False}
            saved["service"] = service
            if service["ready"]:
                saved.update(phase="ready", message="Amplifier is ready.")
            elif not saved["startup"]:
                saved.update(phase="installed", message="Amplifier is installed. Start it when you are ready.")
            else:
                saved.update(phase="unknown", message="Check progress to see whether Amplifier started. Setup will not repeat the start.")
        except Exception as error:
            saved.update(phase="unknown", message=f"Setup could not confirm the result: {error} Check progress before recovery.")
        _save(root, saved)
    return _result(saved)


async def observe(operation):
    from . import consumer_adoption as adoption
    from .consumer_setup import _observe
    root, saved = _handle(operation)
    if (saved["phase"] in {"preparing", "stopping", "activating", "starting", "securing-shared-folder"}
            or saved.get("sharedFolderPrivacy", {}).get("status") in {"started", "unknown"}):
        return _result(saved, status="unknown", message="Setup may still be running or may have been interrupted. Check progress; do not start another installation.")
    if saved["phase"] in {"prepared", "waiting", "failed", "rolled-back"}:
        return _result(saved)
    try:
        if saved["kind"] == "script":
            current = await adoption.observe_existing(root)
            ready = current["ready"]
            service = {"requested": saved["startup"], "registered": True,
                       "ready": ready, "health": current["health"]}
        else:
            installed = installation.record(Path(saved["home"]))
            current = await _observe(installed["launcher"])
            service, ready = current["service"], current["ok"]
        stopped = service.get("health", {}).get("service") == "stopped"
        return _result(saved, status="ready" if ready else "installed" if stopped or not saved["startup"] else "unknown",
                       service=service)
    except (OSError, ValueError, RuntimeError) as error:
        return _result(saved, status="unknown", message=f"Could not confirm the installation: {error}")


def rollback(operation):
    from . import consumer_adoption as adoption
    root, saved = _handle(operation)
    with FileLock(root / ".consumer-setup-operation.lock", timeout=0, mode=0o600):
        root, saved = _handle(operation)
        if saved["kind"] != "script":
            raise ValueError("A new installation has no earlier installation to restore.")
        result = adoption.rollback_existing(root)
        saved.update(phase="rolled-back", message=result["message"])
        _save(root, saved)
    return _result(saved, serviceStarted=False, historyRestored=False)


async def start(operation):
    """An explicit Start click, distinct from reopening Setup or finishing migration."""
    from .consumer_setup import _start
    root, saved = _handle(operation)
    with FileLock(root / ".consumer-setup-operation.lock", timeout=0, mode=0o600):
        root, saved = _handle(operation)
        if saved["phase"] not in {"installed", "ready"}:
            return await observe(operation)
        current = installation.record(Path(saved["home"]))
        saved.update(phase="starting", startup=True)
        _save(root, saved)
        try:
            service = await _start(current["launcher"])
            saved["service"] = service
            saved.update(phase="ready" if service["ready"] else "unknown",
                         message="Amplifier is ready." if service["ready"] else "Check progress before trying again.")
        except Exception as error:
            saved.update(phase="unknown", message=f"The start result is not confirmed: {error} Check progress before trying again.")
        _save(root, saved)
    return _result(saved)


async def local_browser_trust(value):
    """Admit native trust consent only for the currently ready local identity."""
    from .consumer_network import local_browser_material
    from .consumer_setup import _observe

    if any(not isinstance(value[key], str) or not Path(value[key]).is_absolute() for key in ("root", "home")):
        raise ValueError("Choose the installed folder shown by Setup.")
    root = installation._root(value["root"])
    home = installation.installation_home(root)
    installed = installation.record(home)
    if (str(root) != value["root"] or str(home) != value["home"]
            or installed.get("root") != str(root) or installed.get("home") != str(home)):
        raise ValueError("The installed binding belongs to another folder.")
    proof, witness = local_browser_material(home, value["origin"], value["caFingerprint"], value["leafFingerprint"])
    # The extracted setup payload is not the installed process. Its verified
    # launcher owns service identity and authenticated health observation.
    current = await _observe(installed["launcher"])
    service, network = current.get("service"), current.get("network")
    if (not isinstance(service, dict) or not isinstance(network, dict)
            or not isinstance(service.get("health"), dict)
            or current.get("ok") is not True or current.get("root") != str(root)
            or current.get("home") != str(home) or current.get("launcher") != installed["launcher"]
            or service.get("registered") is not True or service.get("ready") is not True
            or service.get("health", {}).get("ok") is not True
            or network.get("origin") not in {f"https://localhost:{proof['port']}",
                                            f"https://{proof['stableName']}:{proof['port']}"}
            or network.get("caFingerprint") != proof["caFingerprint"]):
        raise ValueError("Amplifier has not confirmed the same ready local connection. Check progress first.")
    repeated = local_browser_material(home, value["origin"], value["caFingerprint"], value["leafFingerprint"])
    if repeated != (proof, witness) or installation.record(home) != installed:
        raise ValueError("The installed connection changed. Check Setup again before confirming browser access.")
    return {"schemaVersion": 1, "action": "local-browser-trust", "ok": True, "root": str(root), **proof}


async def request(value):
    if isinstance(value, dict) and value.get("action") == "local-browser-trust":
        # A recognized read-only request has a distinct failure shape. Native
        # packaging can distinguish an unavailable validator from a refusal.
        try:
            if (os.name == "nt" or type(value.get("schemaVersion")) is not int or value["schemaVersion"] != 1
                    or set(value) != {"schemaVersion", "action", "root", "home", "origin",
                                      "caFingerprint", "leafFingerprint"}):
                raise ValueError("Unsupported local browser request")
            return await local_browser_trust(value)
        except (OSError, ValueError, KeyError, TypeError, RuntimeError):
            return {"schemaVersion": 1, "action": "local-browser-trust", "ok": False,
                    "trust": "not_requested", "message": "Could not confirm this installation's ready local connection. Check progress before confirming browser access."}
    if (not isinstance(value, dict) or type(value.get("schemaVersion")) is not int
            or value["schemaVersion"] != 1):
        raise ValueError("This setup request is not supported.")
    action = value.get("action")
    if os.name == "nt":
        from .windows_consumer_adoption import request as windows_request
        return await windows_request(value)
    if action == "discover" and set(value) == {"schemaVersion", "action", "destination"}:
        return await discover(value["destination"])
    if action == "prepare":
        return await prepare(value)
    if action in {"activate", "observe", "rollback", "start"} and set(value) == {"schemaVersion", "action", "operation"}:
        if action == "rollback":
            return rollback(value["operation"])
        if action == "start":
            return await start(value["operation"])
        return await (activate(value["operation"]) if action == "activate" else observe(value["operation"]))
    raise ValueError("Choose a supported setup operation.")
