"""Durable setup commands composing the installation and service owners.

An operation receipt records intent before effects. Observing an interrupted
command never repeats it, starts a host, or replaces an uncertain registration.
"""
from __future__ import annotations

import hashlib
import asyncio
import copy
from contextlib import ExitStack
import json
import os
from pathlib import Path
import re
import stat
import sys
import time
import uuid

from filelock import FileLock

from . import consumer_installation as installation

RECORD = "consumer-setup-operation.json"
# Repair keeps two installation identities plus the original bytes in hex
# (four record budgets), current saved-work/worker evidence, a hex application
# pointer and operation metadata. All readers and writers share this bound.
MAX_RECORD_BYTES = 8 * installation.MAX_RECORD_BYTES


def read(path):
    """Read the current or retained Setup journal with its evidence budget."""
    return installation._read(path, max_bytes=MAX_RECORD_BYTES)


def _fingerprint(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def _handle(value):
    if (not isinstance(value, dict) or set(value) != {"id", "root"}
            or not isinstance(value["id"], str) or not re.fullmatch("[a-f0-9]{32}", value["id"])):
        raise ValueError("Choose the saved setup operation.")
    root = installation._root(value["root"])
    saved = read(root / RECORD)
    if (saved.get("schemaVersion") != 1 or saved.get("id") != value["id"]
            or saved.get("root") != str(root)):
        raise ValueError("This setup operation belongs to another installation.")
    return root, saved


def _save(root, saved):
    installation._write(root / RECORD, saved, max_bytes=MAX_RECORD_BYTES)


def _create_root(root, *, fresh_parent=None):
    """Create missing private parents after selection, refusing redirected paths."""
    missing, current = [], root
    while not current.exists():
        missing.append(current)
        current = current.parent
    installation._root(current)
    info = current.stat()
    if fresh_parent is not None and [str(current), info.st_dev, info.st_ino] != fresh_parent:
        raise ValueError("The installation folder changed before setup. Check it again.")
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o022:
        raise ValueError("Choose an installation folder owned by this account.")
    for path in reversed(missing):
        try:
            path.mkdir(mode=0o700)
        except FileExistsError:
            if fresh_parent is not None:
                raise ValueError("The installation folder changed before setup. Its files were kept.")
            installation._root(path)
            info = path.stat()
            if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o022:
                raise ValueError("The installation folder changed before setup.")
    if any(root.iterdir()):
        raise ValueError("The installation folder changed before setup. Its files were kept.")
    info = root.stat()
    return [info.st_dev, info.st_ino]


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


def _finished(saved):
    return (saved.get("operationType") == "remove" and saved.get("phase") == "removed") or saved.get("phase") in {"ready", "installed", "rolled-back"} or (
        saved.get("kind") == "consumer" and saved.get("phase") == "failed" and not saved.get("repair"))


def _preparation_retry(root, saved):
    """Find the old script again only when preparation never created a payload."""
    from . import consumer_setup_discovery as discovery
    privacy = saved.get("sharedFolderPrivacy")
    if (saved.get("kind") != "script" or saved.get("phase") != "failed"
            or ("sharedFolderPrivacy" in saved
                and (not isinstance(privacy, dict) or privacy.get("status") != "completed"))
            or any(key in saved for key in ("home", "launcher", "network", "service", "repair"))):
        raise ValueError("This setup operation needs its original recovery; its files were kept.")
    _handle({"id": saved["id"], "root": str(root)})
    discovery._directory(root)
    previous = saved.get("priorPreparations", [])
    if (not isinstance(previous, list)
            or any(not isinstance(item, str) or not re.fullmatch("[a-f0-9]{32}", item)
                   or item == saved["id"] for item in previous)
            or len(set(previous)) != len(previous)):
        raise ValueError("The earlier preparation evidence changed; its files were kept.")
    evidence = {installation.repair_folder(root, item) for item in previous}
    expected = {root / name for name in (RECORD, installation.RECORD, ".consumer-setup-operation.lock")}
    if set(root.iterdir()) != expected | evidence:
        raise ValueError("Setup has additional or partially prepared files. Keep them for recovery.")
    # Prior failures are inert evidence, never payloads or execution authority.
    # Check only their private shape, without rereading historical contents.
    for folder in evidence:
        discovery._directory(folder)
        if {path.name for path in folder.iterdir()} != {"previous-operation.json", "previous-installation.json"}:
            raise ValueError("The earlier preparation evidence changed; its files were kept.")
        for path in folder.iterdir():
            info = installation._root(path).stat()
            if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_uid != os.getuid()
                    or stat.S_IMODE(info.st_mode) & 0o077):
                raise ValueError("The earlier preparation evidence is not private to this account.")
    if discovery._read(root / ".consumer-setup-operation.lock"):
        raise ValueError("The preparation lock changed; its files were kept.")
    value = installation._read(root / installation.RECORD)
    original = installation._identity(root, value["delivery"], saved["version"], saved["revision"],
                                      installation._target(), existing=value.get("paths"),
                                      launcher=value.get("launcher"))
    if not value.get("paths") or value != {**original, "phase": "preparing"}:
        raise ValueError("Setup passed initial preparation or its identity changed. Keep its recovery evidence.")
    if privacy and privacy.get("path") != value["paths"]["shared"]:
        raise ValueError("The folder privacy result belongs to another installation.")
    found, identity, locations = discovery._discover(root, reserved=True)
    if (found.get("kind") != "script" or locations is None
            or {key: str(locations[key]) for key in value["paths"]} != value["paths"]):
        raise ValueError("The existing installation changed; its files were kept.")
    found = {"schemaVersion": 1, "ok": True, **found, "selection": discovery._selection(identity),
             "operation": None, "message": "Ready to retry setup. Your existing installation was kept."}
    raw = {name: discovery._read(root / name) for name in (RECORD, installation.RECORD)}
    if json.loads(raw[RECORD]) != saved or json.loads(raw[installation.RECORD]) != value:
        raise ValueError("The saved preparation changed. Check setup again.")
    return found, locations, identity["ownershipDirectory"], raw


async def _settled_thread(function, *args, on_cancel=None, **kwargs):
    """A cancelled maintenance owner waits for its filesystem work to end."""
    task = asyncio.create_task(asyncio.to_thread(function, *args, **kwargs))
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        if on_cancel is not None:
            on_cancel()
        while not task.done():
            try:
                await asyncio.shield(task)
            except asyncio.CancelledError:
                pass
            except Exception:
                break
        # Retrieve any worker exception while preserving the caller's cancellation.
        if not task.cancelled():
            task.exception()
        raise


def owns_settlement_restart(current, expected):
    """The existing restart owner may change only its request acknowledgement."""
    from .app_replacement import qualified
    if not isinstance(current, dict) or not isinstance(expected, dict) or not qualified(expected):
        return False
    actual = dict(current)
    status = actual.pop("requestStatus", None)
    return status in {None, "requesting", "accepted", "rejected", "uncertain"} and actual == expected


class _SettlementDeferred(ValueError):
    """A known pre-effect wait can use the same prepared operation later."""


async def settle_running(manager):
    """After acknowledged B boot, settle its program into the unused stable slot.

    This is ordinary update maintenance, not an external repair permission.
    Preparation copies the verified current payload. Final admission keeps the
    existing runtime/update locks, records the ordinary restart fence, and uses
    the same Setup journal and byte swap as stopped external repair.
    """
    from . import application_generations as generations, update_retention as retention
    from .runtime_environment_retention import references_unchanged
    from . import app_updates, consumer_adoption as adoption
    from .update_blockers import operation_holds, retain_operation_holds
    if (sys.platform not in {"linux", "darwin"} or not os.path.lexists(manager.home / installation.BINDING)
            or not os.path.lexists(manager.home / "updates/application-active.json")
            or retention.maintenance_blocked(manager) or manager.app_blockers()):
        return False
    identity = dict(manager.running_identity)
    result = manager.service.state["updates"].get("applicationResult") or {}
    if (result.get("phase") != "restart-ack"
            or any(result.get(key) != identity.get(key) for key in ("version", "revision"))):
        return False
    admitted, saved, root = False, None, None
    try:
        async with manager.service.lock:
            if manager.app_blockers():
                return False
            held_configuration = operation_holds(manager.service)
        original, selected, _, _ = await _settled_thread(installation.running_selection, manager.home, identity)
        root = Path(original["root"])
        prior = read(root / RECORD) if os.path.lexists(root / RECORD) else None
        waiting = bool(prior and prior.get("phase") == "waiting" and not (prior.get("repair") or {}).get("expectedRestart")
                       and (prior.get("settlement") or {}).get("generation") == selected["generation"])
        if prior and not waiting and (not _finished(prior) or (prior.get("settlement") or {}).get("generation") == selected["generation"]):
            return False
        workspaces = retention.workspace_paths(manager)
        query = {"home": str(manager.home), "workspaces": workspaces,
                 "paths": [str(root / "bootstrap")]}
        references = await retention._probe("application-references", query, timeout=45)
        if references["protected"]:
            return False
        with ExitStack() as holds, FileLock(root / ".consumer-setup-operation.lock", timeout=0, mode=0o600):
            current = read(root / RECORD) if os.path.lexists(root / RECORD) else None
            if current != prior:
                return False
            saved = {"schemaVersion": 1, "id": prior["id"] if waiting else uuid.uuid4().hex, "root": str(root),
                     "kind": "consumer", "phase": "preparing", "startup": True,
                     "home": str(manager.home), "launcher": original["launcher"],
                     "version": identity["version"], "revision": identity["revision"],
                     "settlement": {"generation": selected["generation"], "sourceInstanceId": identity["instanceId"]}}
            folder = installation.repair_folder(root, saved["id"])
            if not waiting:
                folder.mkdir(mode=0o700)
            if prior and not waiting:
                installation._write(folder / "previous-operation.json", prior, max_bytes=MAX_RECORD_BYTES)
            _save(root, saved)
            repair, captured, admission = await _settled_thread(installation.prepare_settlement, manager.home, saved["id"], identity)
            if captured != selected:
                raise ValueError("The selected application changed during preparation.")
            prepared = {**saved, "phase": "prepared", "repair": repair, "network": repair["network"]}
            _save(root, prepared)
            saved = prepared
            async with manager.service.runtime_lifecycle():
                async with manager.lock:
                    if retention.maintenance_blocked(manager, owned_lock=True) or manager.app_blockers():
                        raise _SettlementDeferred("Work or another update started during preparation.")
                    if not references_unchanged(references) or retention.workspace_paths(manager) != workspaces:
                        raise _SettlementDeferred("The old program is still referenced; its files were kept.")
                    if not references_unchanged(admission):
                        raise _SettlementDeferred("Retained work changed; the update will finish when it is idle.")
                    graph = repair["replacement"]["componentGraph"]
                    marker = {"version": identity["version"], "revision": identity["revision"],
                        "attemptId": saved["id"], "sourceInstanceId": identity["instanceId"], "requestedAt": time.time(),
                        "qualification": {"app": next(row for row in graph if row["name"] == "amplifier-unified"),
                            "extras": repair["replacement"]["extras"], "consumerBundle": repair["replacement"]["delivery"],
                            "dependencyDigest": app_updates.components.digest([row for row in graph if row["name"] != "amplifier-unified"])}}
                    with FileLock(root / ".consumer-install.lock", timeout=0, mode=0o600):
                        async with manager.service.lock:
                            if not references_unchanged(admission["database"]):
                                current = await _settled_thread(adoption._snapshot_existing, manager.home,
                                    locations=installation.paths(root, repair["original"]), allow_idle_workers=True)
                                if current != repair["snapshot"]:
                                    raise _SettlementDeferred("Work, Stop or settings changed; the existing data was kept.")
                            # The conditional read can yield. Repeat all small
                            # current-owner checks before recording restart intent.
                            processes = await retention._probe("application-processes", {"paths": query["paths"]}, timeout=15)
                            if processes or retention.workspace_paths(manager) != workspaces:
                                raise _SettlementDeferred("The old program is still referenced; its files were kept.")
                            installation.settlement_unchanged(root, repair, selected, identity)
                            if (retention.maintenance_blocked(manager, owned_lock=True) or manager.app_blockers()
                                    or manager.running_identity != identity or not references_unchanged(references)
                                    or not references_unchanged(admission)
                                    or generations.binding_bytes(manager.home) != bytes.fromhex(repair["pointerBytes"])):
                                raise _SettlementDeferred("The installation changed before restart admission.")
                            try:
                                retain_operation_holds(manager.service, held_configuration, holds)
                            except (OSError, ValueError, KeyError, TypeError, AttributeError, RuntimeError):
                                raise _SettlementDeferred("Earlier work has not confirmed its native writer boundary.") from None
                            repair["expectedRestart"] = copy.deepcopy(marker)
                            saved.update(phase="activating", message="Finishing the application update.")
                            _save(root, saved)
                            manager.diagnostics.begin("application", identity["revision"], saved["id"],
                                application_extras=marker["qualification"]["extras"])
                            # Synchronous publication under the ordinary service lock:
                            # no work can enter between the final gate and its fence.
                            manager.service.state["updates"].update(phase="activating", pendingRestart=marker,
                                error=None, detail="Finishing the application update, then restarting Amplifier.")
                            admitted = True
                            manager._derive_state()
                            manager.service._publish_changes(globals={"updates"})
                        await _settled_thread(installation._replace_payload, root, saved["id"], repair, manager.home)
                        await app_updates.request_managed_restart(manager)
        return True
    except (OSError, ValueError, KeyError, TypeError, RuntimeError, TimeoutError, asyncio.CancelledError) as error:
        if saved is not None:
            saved.update(phase="unknown" if admitted else "waiting" if isinstance(error, _SettlementDeferred) else "failed",
                         message=str(error) or "Maintenance was interrupted; no operation will be replayed.")
            _save(root, saved)
        if isinstance(error, asyncio.CancelledError):
            raise
        return admitted


async def acknowledge_settlement(manager, health, target):
    """Persist stable-B completion only at the ordinary authenticated restart ack.

    True also means this is an unrelated ordinary restart. A matching unfinished
    settlement must prove its stable bytes and exact successor before admission.
    """
    from . import application_generations as generations, deployment_service as services
    from .auth import data_identity
    if sys.platform not in {"linux", "darwin"} or not os.path.lexists(manager.home / installation.BINDING):
        return True
    try:
        current = installation.record(manager.home)
        root = Path(current["root"])
        if not os.path.lexists(root / RECORD):
            return True
        saved = read(root / RECORD)
        if not saved.get("settlement") or saved.get("id") != target.get("attemptId"):
            return True
        repair = saved["repair"]
        if (saved["phase"] not in {"activating", "unknown", "ready"}
                or not owns_settlement_restart(target, repair.get("expectedRestart"))
                or current != repair["replacement"] or Path(sys.prefix).resolve() != Path(current["bootstrap"])
                or not Path(installation.__file__).resolve().is_relative_to(Path(sys.prefix).resolve())
                or generations.binding_bytes(manager.home) is not None
                or health.get("ok") is not True or health.get("app") != "amplifier-unified"
                or health.get("dataIdentity") != data_identity(manager.home)
                or any(health.get(key) != manager.running_identity.get(key) for key in ("version", "revision", "instanceId"))
                or any(current[key] != target.get(key) for key in ("version", "revision"))
                or target.get("sourceInstanceId") == manager.running_identity.get("instanceId")
                or not services.current_process_is_unit_managed(manager.home)):
            return False
        await _settled_thread(installation.baseline_runtime, manager.home)
        path, registration = services.registration(manager.home)
        if str(path) != repair["servicePath"] or hashlib.sha256(registration).hexdigest() != repair["serviceSha256"]:
            return False
        with FileLock(root / ".consumer-setup-operation.lock", timeout=0, mode=0o600):
            if (read(root / RECORD) != saved or installation.record(manager.home) != current
                    or generations.binding_bytes(manager.home) is not None
                    or not owns_settlement_restart(manager.service.state["updates"].get("pendingRestart"), repair["expectedRestart"])
                    or any(health.get(key) != manager.running_identity.get(key) for key in ("version", "revision", "instanceId"))):
                return False
            saved.update(phase="ready", message="Amplifier is ready.",
                service={"requested": True, "registered": True, "ready": True, "health": copy.deepcopy(health)})
            _save(root, saved)
        return True
    except (OSError, ValueError, KeyError, TypeError, RuntimeError, TimeoutError):
        return False


async def discover(destination):
    from . import consumer_setup_discovery as discovery
    root = installation._root(destination)
    if os.path.lexists(root / RECORD):
        saved = read(root / RECORD)
        if not _finished(saved):
            if saved.get("kind") == "script" and saved.get("phase") == "failed":
                try:
                    return _preparation_retry(root, saved)[0]
                except (OSError, ValueError, KeyError, TypeError):
                    pass
            return await observe({"id": saved.get("id"), "root": str(root)})
    found = discovery.discover(root)
    if found.get("kind") == "consumer":
        current_root = installation._root(found["root"])
        if os.path.lexists(current_root / RECORD):
            saved = read(current_root / RECORD)
            if not _finished(saved):
                return await observe({"id": saved.get("id"), "root": str(current_root)})
        found["canRepair"] = True
        if found.get("removed") is True:
            return found  # No removed program may be executed as health proof.
        # Discovery runs in the separately verified installer. Do not execute
        # the old launcher merely to decide whether its program needs repair.
        from . import installation_health, deployment_service as services
        from .consumer_network import existing_network
        try:
            value = installation.record(Path(found["home"]), repair=True)
            expected = installation_health.started_identity(Path(found["home"]),
                {key: value[key] for key in ("version", "revision")})
            health = await installation_health.status(Path(found["home"]), expected=expected)
            registered = services.managed(Path(found["home"]))
            ready = registered is True and health.get("ok") is True
            found.update(**expected, network=existing_network(Path(found["home"])),
                         service={**found["service"], "registered": registered, "ready": ready, "health": health})
            found["status"] = "ready" if ready else "installed"
        except (OSError, ValueError, RuntimeError, TimeoutError):
            found["status"] = "installed"
    return found


def online_confirmation(found):
    """Stable settings/journal witness beside discovery's installation identity."""
    from .release_channel_settings import read_saved
    from .release_channels import DEFAULT
    root = installation._root(found["root"])
    saved = read(root / RECORD) if os.path.lexists(root / RECORD) else None
    home = found.get("home")
    if found.get("removed") is True:
        from .consumer_uninstall import retained
        channel = retained(root)["removal"].get("releaseChannel") or DEFAULT
    else:
        channel = read_saved(Path(home)) or DEFAULT if home else DEFAULT
    if saved and not _finished(saved) and saved.get("releaseChannel"):
        channel = saved["releaseChannel"]
    return {"channel": channel, "operation": _fingerprint(saved) if saved is not None else None}


def repair_info(home):
    """Assess this serving host's external Repair entry, without running it.

    An unfinished operation must not cause the web host to execute an old
    launcher or retry a command. The external installer retains all final
    admission and confirmation checks.
    """
    from . import consumer_setup_discovery as discovery
    from .consumer_online import default_destination, _repair_target, _check_repair_target
    platform = {"win32": "windows", "linux": "linux", "darwin": "macos"}.get(sys.platform, "other")
    result = {"schemaVersion": 1, "platform": platform, "status": "unverified",
              "guideUrl": "https://github.com/microsoft/amplifier-unified/blob/main/docs/RESET.md",
              "message": "Open the installer on this computer to check its installation. Your files have not been changed."}
    if platform == "windows":
        # Native Setup owns task, payload and private-folder admission. Do not
        # project a POSIX command or an executable web action.
        try:
            value = installation.record(home)
            result.update(status="available", installation={key: value[key] for key in ("root", "home", "version")},
                          message="Open Amplifier Setup on this computer and choose Repair. Keep your existing data.")
        except (OSError, ValueError, KeyError, TypeError, RuntimeError):
            pass
        return result
    if platform not in {"linux", "macos"}:
        return result
    try:
        with _repair_target(home) as target:
            root = (Path(installation.record(home, repair=True)["root"])
                    if os.path.lexists(Path(home) / installation.BINDING) else default_destination())
            found = discovery.discover(root)
            _check_repair_target(target, found)
            root = installation._root(found["root"])
            saved = read(root / RECORD) if os.path.lexists(root / RECORD) else None
            if saved is not None:
                _, same = _handle({"id": saved.get("id"), "root": str(root)})
                if same != saved:
                    raise ValueError("The setup operation changed during assessment.")
            confirmation = online_confirmation(found)
            command = _repair_command(Path(home)) if saved is None or _finished(saved) else None
            repeated = discovery.discover(root)
            _check_repair_target(target, repeated, found)
            if online_confirmation(repeated) != confirmation:
                raise ValueError("The setup operation or channel changed during assessment.")
            result.update(status="available", channel=confirmation["channel"],
                          installation={"root": str(root), "home": str(home), "kind": found["kind"]},
                          message="Run the installer on this computer to repair Amplifier, keeping your chats and settings.")
            if saved is not None and not _finished(saved):
                result.update(status="unfinished", operation={"id": saved["id"], "status": "unfinished"},
                              message="An earlier setup has not finished. Reopen the same installer to check it before starting another repair.")
            elif command:
                result["command"] = command
    except (OSError, ValueError, KeyError, TypeError, RuntimeError):
        # No raw exception, private receipt or environment enters a client view.
        pass
    return result


def _repair_command(home):
    """An exact installed CLI route; source checkouts offer installer guidance."""
    from importlib.metadata import distribution
    from .consumer_setup_discovery import _bootstrap
    import shlex
    try:
        prefix = Path(sys.prefix).resolve(strict=True)
        module = Path(__file__).resolve(strict=True).parent
        selected = Path(distribution("amplifier-unified").locate_file("amplifier_web")).resolve(strict=True)
        if module != selected or not module.is_relative_to(prefix):
            return None
        executable = Path(sys.executable)
        owner, _ = _bootstrap([str(executable)])
        if owner != prefix:
            return None
        return shlex.join([str(executable), "-B", "-I", "-m", "amplifier_web.cli",
                           "--data-dir", str(home), "repair"])
    except (OSError, ValueError, KeyError, TypeError, RuntimeError, ImportError):
        return None


def _require_online(expected, found):
    if expected is not None and expected != online_confirmation(found):
        raise ValueError("The saved setup operation or update channel changed. Check it again before continuing.")


async def prepare(value):
    from . import consumer_adoption as adoption, consumer_setup_discovery as discovery
    from .consumer_setup import request as payload_request
    allowed = {"schemaVersion", "action", "archive", "destination", "delivery", "revision",
               "version", "target", "selection", "startup", "port", "makeSharedPrivate", "releaseChannel", "onlineConfirmation"}
    if set(value) - allowed or "selection" not in value:
        raise ValueError("Choose the installation that Setup found before continuing.")
    if "releaseChannel" in value:
        from .release_channels import channel
        channel(value["releaseChannel"])
    if "makeSharedPrivate" in value and type(value["makeSharedPrivate"]) is not bool:
        raise ValueError("The folder privacy choice must be true or false.")
    payload = payload_request({k: v for k, v in value.items()
                               if k not in {"action", "selection", "makeSharedPrivate", "releaseChannel", "onlineConfirmation"}})
    root = installation._root(payload["destination"])
    fingerprint = _fingerprint(value)
    retry = None
    if os.path.lexists(root / RECORD):
        previous = read(root / RECORD)
        if previous.get("kind") == "script" and previous.get("phase") == "failed":
            retry = _preparation_retry(root, previous)
        elif previous.get("requestSha256") == fingerprint and not _finished(previous):
            return await observe({"id": previous.get("id"), "root": str(root)})
        elif not _finished(previous):
            raise ValueError("Another setup operation is saved here. Check its progress first.")
    found = retry[0] if retry else discovery.discover(root)
    if found.get("kind") not in {"fresh", "script", "consumer"}:
        raise ValueError(found.get("message") or "Use this installation's normal updater.")
    if found.get("selection") != value["selection"]:
        raise ValueError("The installation changed. Check it again before continuing.")
    _require_online(value.get("onlineConfirmation"), found)
    if found["kind"] == "consumer":
        if "port" in value or value.get("makeSharedPrivate"):
            raise ValueError("Repair keeps the existing address and folder permissions.")
        root = installation._root(found["root"])
        with FileLock(root / ".consumer-setup-operation.lock", timeout=0, mode=0o600):
            discovery.resolve(value["selection"], payload["destination"])
            _require_online(value.get("onlineConfirmation"), found)
            prior = read(root / RECORD) if os.path.lexists(root / RECORD) else None
            if prior and not _finished(prior):
                raise ValueError("An earlier setup operation needs observation or recovery first.")
            # The original operation remains finite rollback evidence, never
            # another live operation or an instruction to replay old effects.
            saved = {"schemaVersion": 1, "id": uuid.uuid4().hex, "root": str(root),
                     "requestSha256": fingerprint, "kind": "consumer", "phase": "preparing",
                     "startup": value.get("startup", found.get("service", {}).get("state") == "running"),
                     "version": payload["version"], "revision": payload["revision"],
                     "home": found["home"], "launcher": found["launcher"],
                     **({"releaseChannel": value["releaseChannel"]} if "releaseChannel" in value else {})}
            if found.get("removed") is True:
                saved["reinstall"] = True
            folder = installation.repair_folder(root, saved["id"])
            folder.mkdir(mode=0o700)
            if prior:
                installation._write(folder / "previous-operation.json", prior, max_bytes=MAX_RECORD_BYTES)
            _save(root, saved)
            try:
                repair = await installation.prepare_repair(payload["archive"], root, saved["id"],
                    **{key: payload[key] for key in ("delivery", "revision", "version", "target")},
                    **({"removed": prior} if saved.get("reinstall") else {}))
                prepared = {**saved, "phase": "prepared", "repair": repair, "network": repair["network"],
                            "message": "Ready to replace Amplifier's program files and keep your chats."}
                _save(root, prepared)
                saved = prepared
            except Exception as error:
                saved.update(phase="failed", message=str(error))
                _save(root, saved)
        return _result(saved)
    privacy = found.get("sharedFolderPrivacy")
    if privacy and value.get("makeSharedPrivate") is not True:
        raise ValueError("Confirm making this Amplifier folder private before continuing. Its files were kept.")
    if value.get("makeSharedPrivate") is True and not privacy:
        raise ValueError("The folder privacy choice no longer matches this installation. Check it again.")
    locations, selected_ownership = (retry[1:3] if retry else
        discovery.resolve(value["selection"], root, allow_private_folder=bool(privacy), with_ownership=True)
        if found["kind"] == "script" else (None, None))
    if locations:
        from . import application_generations as generations
        from .app_updates import version_tuple
        selected = generations.active(locations['home'])
        current = selected['version'] if selected else discovery.legacy_version(locations['bootstrap'])
        if version_tuple(payload['version']) < version_tuple(current):
            raise ValueError('This channel has an older release. The existing installation was kept.')
    if locations and "port" in value:
        raise ValueError("Keep the existing installation's address and port when updating it.")
    # Reserve the software folder with the same identity prepare validates.
    # Existing data is never inside this new folder or copied into it.
    if locations and any(root == locations[key] or root.is_relative_to(locations[key])
                         for key in ("home", "shared", "ownership")):
        raise ValueError("Keep the application outside the existing data folders.")
    fresh = None
    if value.get("onlineConfirmation") is not None and found["kind"] == "fresh":
        _, current_identity, _ = discovery._discover(root)
        if discovery._selection(current_identity) != value["selection"]:
            raise ValueError("The installation changed while setup was preparing. Check it again.")
        fresh = {"parent": current_identity["parent"]}
    if not retry:
        if fresh is not None:
            fresh["root"] = _create_root(root, fresh_parent=fresh["parent"])
        else:
            _create_root(root)
    startup = (value.get("startup", found.get("service", {}).get("state") == "running")
               if locations else payload["startup"])
    saved = {"schemaVersion": 1, "id": uuid.uuid4().hex, "root": str(root),
             "requestSha256": fingerprint, "kind": found["kind"], "phase": "preparing",
             "startup": startup, "version": payload["version"],
             "revision": payload["revision"],
             **({"releaseChannel": value["releaseChannel"]} if "releaseChannel" in value else {})}
    identity = installation._identity(root, payload["delivery"], payload["version"],
        payload["revision"], payload["target"],
        existing={k: str(locations[k]) for k in ("home", "shared", "ownership", "workspace")}
            if locations else None)
    if retry:
        previous_installation = json.loads(retry[3][installation.RECORD])
        identity["launcher"] = str(installation._launcher_path(root, previous_installation.get("launcher")))
    with FileLock(root / ".consumer-setup-operation.lock", timeout=0, mode=0o600) as lock:
        _require_online(value.get("onlineConfirmation"), found)
        if value.get("onlineConfirmation") is not None and not retry:
            if fresh is not None:
                # Bind the allowlisted empty file to the descriptor FileLock
                # actually locked, not a replacement at its pathname.
                fd = getattr(getattr(lock, "_context", None), "lock_file_fd", None)
                if fd is None:
                    raise ValueError("The fresh setup reservation could not be confirmed.")
                fresh["lock"] = discovery._identity(os.fstat(fd))
            _, current_identity, _ = discovery._discover(root, reserved=fresh if fresh is not None else True)
            if discovery._selection(current_identity) != value["selection"]:
                raise ValueError("The installation changed while setup was preparing. Check it again.")
        if retry:
            if _preparation_retry(root, previous) != retry:
                raise ValueError("The installation changed before retry. Check setup again.")
            from .deployment import write_private
            folder = installation.repair_folder(root, previous["id"])
            folder.mkdir(mode=0o700)
            for name, raw in retry[3].items():
                name = "previous-operation.json" if name == RECORD else "previous-installation.json"
                write_private(folder / name, raw.decode("utf-8"))
            saved["priorPreparations"] = [*previous.get("priorPreparations", []), previous["id"]]
        _save(root, saved)
        installation._write(root / installation.RECORD, {**identity, "phase": "preparing"})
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


async def activate(operation, *, expected=None):
    from . import consumer_adoption as adoption, installation_health
    from .consumer_setup import _start
    root, saved = _handle(operation)
    with FileLock(root / ".consumer-setup-operation.lock", timeout=0, mode=0o600):
        root, saved = _handle(operation)
        _require_online(expected, saved)
        if saved["phase"] not in {"prepared", "waiting"}:
            return await observe(operation)
        if saved["kind"] in {"script", "consumer"} and not saved.get("reinstall"):
            state = installation_health.service_state(Path(saved["home"]))
            if state == "running":
                # This explicit Update action can pause the selected idle host
                # through its original normal owner. Record intent before the
                # manager call, and never replay an unconfirmed stop.
                saved.update(phase="stopping", message="Pausing Amplifier to finish the update.")
                _save(root, saved)
                try:
                    if saved["kind"] == "consumer":
                        await installation.pause_repair(root, saved["repair"], save=lambda: _save(root, saved))
                    else:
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
            if saved["kind"] == "consumer":
                installation.replace_prepared(root, saved["id"], saved["repair"])
                service = (await _start(saved["launcher"]) if saved["startup"] else
                           {"requested": False, "registered": not saved.get("reinstall", False), "ready": False})
            elif saved["kind"] == "script":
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
    if saved.get("operationType") == "remove":
        from .consumer_uninstall import result, retained
        if saved["phase"] == "removed":
            retained(root, saved=saved)
        return result(saved)
    privacy = saved.get("sharedFolderPrivacy", {})
    if (saved["phase"] in {"preparing", "stopping", "activating", "starting", "securing-shared-folder"}
            or not isinstance(privacy, dict) or privacy.get("status") in {"started", "unknown"}):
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
        if saved["kind"] == "consumer":
            if not saved.get("repair"):
                raise ValueError("Repair did not replace any program files. Keep its preparation evidence.")
            result = installation.restore_repair(root, saved["id"], saved["repair"])
        elif saved["kind"] == "script":
            result = adoption.rollback_existing(root)
        else:
            raise ValueError("A new installation has no earlier installation to restore.")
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


def read_computer_request(path):
    """Read only the native caller's one private, bounded request file."""
    from .consumer_bundles import _object
    try:
        if not isinstance(path, str) or not Path(path).is_absolute():
            raise ValueError
        path = installation._root(path)
        parent = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            directory = os.fstat(parent)
            if directory.st_uid != os.getuid() or stat.S_IMODE(directory.st_mode) != 0o700:
                raise ValueError
            descriptor = os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=parent)
            with os.fdopen(descriptor, "rb") as stream:
                before = os.fstat(stream.fileno())
                if (not stat.S_ISREG(before.st_mode) or before.st_uid != os.getuid()
                        or before.st_nlink != 1 or stat.S_IMODE(before.st_mode) != 0o600
                        or before.st_size > 16384):
                    raise ValueError
                raw = stream.read(16385)
                after = os.fstat(stream.fileno())
                named = os.stat(path.name, dir_fd=parent, follow_symlinks=False)
                named_parent = path.parent.lstat()
                installation._root(path)
                fields = ("st_dev", "st_ino", "st_uid", "st_mode", "st_nlink", "st_size", "st_mtime_ns", "st_ctime_ns")
                if (len(raw) != before.st_size or any(getattr(info, key) != getattr(before, key)
                        for info in (after, named) for key in fields)
                        or not stat.S_ISDIR(named_parent.st_mode)
                        or (named_parent.st_dev, named_parent.st_ino, named_parent.st_uid, named_parent.st_mode)
                        != (directory.st_dev, directory.st_ino, directory.st_uid, directory.st_mode)):
                    raise ValueError
            return json.loads(raw, object_pairs_hook=_object)
        finally:
            os.close(parent)
    except (OSError, ValueError, TypeError):
        raise ValueError("The private local computer request could not be verified.") from None


def _computer_request(root, value):
    from .deployment import validate_origin
    if (sys.platform != "darwin" or not isinstance(value, dict)
            or set(value) != {"schemaVersion", "action", "operation", "home", "origin", "requestId", "mode"}
            or type(value["schemaVersion"]) is not int or value["schemaVersion"] != 1
            or value["action"] != "local-computer" or not isinstance(value["mode"], str)
            or value["mode"] not in {"connect", "observe"}
            or not isinstance(value["requestId"], str)
            or not re.fullmatch("[a-f0-9]{8}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{12}", value["requestId"])
            or not isinstance(value["operation"], dict) or set(value["operation"]) != {"id", "root"}
            or not isinstance(value["operation"]["id"], str)
            or not re.fullmatch("[a-f0-9]{32}", value["operation"]["id"])
            or value["operation"]["root"] != str(root)
            or not isinstance(value["home"], str) or not Path(value["home"]).is_absolute()
            or str(installation._root(value["home"])) != value["home"]
            or not isinstance(value["origin"], str) or len(value["origin"]) > 2048
            or not value["origin"].startswith("https://")):
        raise ValueError("Choose this installation's saved local computer request.")
    try:
        if validate_origin(value["origin"]) != value["origin"]:
            raise ValueError
    except (ValueError, TypeError):
        raise ValueError("Choose this installation's saved local computer request.") from None


def _computer_selection(root, value, *, admitted=False):
    from . import deployment, deployment_service as services, installation_health
    from .consumer_network import existing_network
    home = installation.installation_home(root)
    # Prove the executing installed owner once. Subsequent checks keep the
    # exact record/selection witnesses without rescanning the sealed payload
    # after every awaited request. They never admit a different installation.
    current = installation.record(home) if admitted else installation.installed_target(home)["record"]
    saved = read(root / RECORD)
    if (not isinstance(saved, dict) or saved.get("schemaVersion") != 1
            or not re.fullmatch("[a-f0-9]{32}", str(saved.get("id")))
            or saved.get("phase") not in {"ready", "installed"}
            or saved.get("kind") not in {"fresh", "script", "consumer"}
            or any(saved.get(key) != current.get(key) for key in ("root", "home", "launcher", "version", "revision"))
            or str(home) != value["home"] or current.get("root") != str(root)
            or (value["mode"] == "connect" and (saved["id"] != value["operation"]["id"]
                or saved["kind"] != "fresh" or saved.get("repair") or saved.get("settlement")))):
        raise ValueError("The completed installation no longer matches this setup request.")
    network = existing_network(home)
    if (not network["origin"].startswith("https://") or network["origin"] != value["origin"]
            or not isinstance(saved.get("network"), dict) or not isinstance(current.get("network"), dict)
            or any(saved["network"].get(key) != network.get(key)
                   or current["network"].get(key) != network.get(key)
                   for key in ("origin", "caFingerprint", "caCertificate"))):
        raise ValueError("The installed local connection changed.")
    locations = installation.paths(root, current)
    registration = services.registration(home)
    if not services.registration_targets(registration[1], home=home, launcher=current["launcher"],
            workspace=locations["workspace"], ownership=locations["ownership"]):
        raise ValueError("The service belongs to another installation.")
    expected = installation_health.started_identity(home,
        {key: current[key] for key in ("version", "revision")})
    if value["mode"] == "connect" and expected != {key: saved[key] for key in ("version", "revision")}:
        raise ValueError("The application changed after fresh setup.")
    return {"installed": current, "operation": saved, "network": network,
            "registration": registration, "expected": expected,
            "config": deployment.load_server_config(home, create=False),
            "directories": {key: installation._directory_identity(path)
                            for key, path in {"root": root, **locations}.items()}}


async def local_computer(root, value):
    """Continue one explicit native choice through the verified installed owner.

    Setup and authentication are not repeated. The host's original command
    receipt is the effect authority; an absent reply never authorizes Connect.
    """
    from . import installation_health
    import yaml
    root = installation._root(root)
    _computer_request(root, value)
    import fcntl
    result = {"schemaVersion": 1, "action": "local-computer", "requestId": value["requestId"],
              "installation": {"root": str(root), "home": value["home"], "origin": value["origin"]},
              "status": "unavailable", "ready": False,
              "message": "Open Amplifier on this Mac and check its local computer setup."}
    try:
        installation._directory_identity(root)
        lock_path = root / ".consumer-setup-operation.lock"
        before = lock_path.lstat()
        if (not stat.S_ISREG(before.st_mode) or before.st_uid != os.getuid()
                or before.st_nlink != 1 or stat.S_IMODE(before.st_mode) != 0o600 or before.st_size):
            raise ValueError("The setup lock is not this installation's private lock.")
        # Acquire the existing setup lock without FileLock's create/truncate.
        # A raced pathname must not create or truncate an unrelated file.
        descriptor = os.open(lock_path, os.O_RDWR | os.O_NOFOLLOW)
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
            held = os.fstat(descriptor)
            fields = ("st_dev", "st_ino", "st_uid", "st_mode", "st_nlink", "st_size")
            if any(getattr(held, key) != getattr(before, key) for key in fields):
                raise ValueError("The setup lock changed.")
            selected = _computer_selection(root, value)
            def revalidate():
                named = lock_path.lstat()
                if (any(getattr(named, key) != getattr(held, key) for key in fields)
                        or _computer_selection(root, value, admitted=True) != selected):
                    raise ValueError("The installed setup changed while it was being checked.")
            observed = await installation_health.local_computer(
                Path(value["home"]), expected=selected["expected"], origin=value["origin"],
                request_id=value["requestId"], mode=value["mode"], revalidate=revalidate)
            return {**result, **observed}
        finally:
            os.close(descriptor)
    except (OSError, ValueError, TypeError, KeyError, RuntimeError, TimeoutError, yaml.YAMLError):
        return result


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
    if action in {"remove-plan", "remove", "remove-observe"}:
        from . import consumer_uninstall
        if action == "remove-plan" and set(value) == {"schemaVersion", "action", "root"}:
            return consumer_uninstall.plan(value["root"])
        if action == "remove-observe" and set(value) == {"schemaVersion", "action", "root", "plan"}:
            return await consumer_uninstall.observe_plan(value["root"], value["plan"])
        required = {"schemaVersion", "action", "root", "plan", "deleteData"}
        if action == "remove" and required <= set(value) <= required | {"deleteDataConfirmation"}:
            return await consumer_uninstall.remove(value["root"], value["plan"],
                delete_data=value["deleteData"], confirmation=value.get("deleteDataConfirmation"))
        raise ValueError("Choose the exact offered removal plan and data option.")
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
