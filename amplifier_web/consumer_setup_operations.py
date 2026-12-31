"""Durable setup commands composing the installation and service owners.

An operation receipt records intent before effects. Observing an interrupted
command never repeats it, starts a host, or replaces an uncertain registration.
"""
from __future__ import annotations

import hashlib
import asyncio
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, closing, contextmanager, nullcontext, suppress
import copy
import errno
from functools import partial
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import sqlite3
import stat
import subprocess
import sys
import uuid

from filelock import FileLock, Timeout

from . import consumer_installation as installation

RECORD = "consumer-setup-operation.json"
# Repair keeps two installation identities plus the original bytes in hex
# (four record budgets), current saved-work/worker evidence, a hex application
# pointer and operation metadata. All readers and writers share this bound.
MAX_RECORD_BYTES = 8 * installation.MAX_RECORD_BYTES
# How long an observation waits for the operation lock to save a confirmed completion.
_COMPLETION_WAIT_SECONDS = 5.0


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


def _save_durably(root, saved):
    """For facts which limit later deletion: the renamed journal must survive a crash."""
    _save(root, saved)
    _fsync_directory(root)


def _fsync_directory(path):
    descriptor = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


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
    directory = discovery._identity(discovery._directory(root).stat())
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
    raw = {name: discovery._read(root / name) for name in (RECORD, installation.RECORD)}
    if (json.loads(raw[RECORD]) != saved or json.loads(raw[installation.RECORD]) != value
            or discovery._identity(discovery._directory(root).stat()) != directory):
        raise ValueError("The saved preparation changed. Check setup again.")
    # The retry's opaque selection binds the retained preparation as well as
    # the old service. An identical copy in a replaced folder is not that offer.
    retry_identity = {**identity, "preparationDirectory": directory,
                      "records": {name: discovery._hash(data) for name, data in raw.items()}}
    found = {"schemaVersion": 1, "ok": True, **found, "selection": discovery._selection(retry_identity),
             "operation": None, "message": "Ready to retry setup. Your existing installation was kept."}
    # Keep discovery's canonical identity beside the retry witness. Its owner
    # revalidates that identity before and after the explicit permission change.
    return found, locations, identity, raw


def resolve_selection(selection, destination, *, allow_private_folder=False):
    """Resolve an offered retry through its owner, never a nonempty-root bypass."""
    from . import consumer_setup_discovery as discovery
    root = installation._root(destination)
    if os.path.lexists(root / RECORD):
        saved = read(root / RECORD)
        if saved.get("kind") == "script" and saved.get("phase") == "failed":
            found, locations, _, _ = _preparation_retry(root, saved)
            if selection != found["selection"]:
                raise ValueError("The installation changed after it was selected. Check again before continuing.")
            if found.get("sharedFolderPrivacy") and not allow_private_folder:
                raise ValueError("Confirm making the Amplifier folder private before continuing.")
            return locations
    return discovery.resolve(selection, destination, allow_private_folder=allow_private_folder)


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


async def acknowledge_settlement(manager, health, target):
    """Acknowledge an unfinished historical stable-copy transaction.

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
            current = await _current_after_unknown(root, saved)
            return current if current is not None else await observe({"id": saved.get("id"), "root": str(root)})
    found = discovery.discover(root)
    if found.get("kind") == "consumer":
        current_root = installation._root(found["root"])
        if os.path.lexists(current_root / RECORD):
            saved = read(current_root / RECORD)
            if not _finished(saved):
                current = await _current_after_unknown(current_root, saved)
                return current if current is not None else await observe({"id": saved.get("id"), "root": str(current_root)})
    return await _current_discovery(found)


async def _current_discovery(found):
    """Add the existing authenticated health result to ordinary discovery."""
    if found.get("kind") == "consumer":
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


async def _current_after_unknown(root, saved):
    """An idle healthy installation can outlive an unknown historical result."""
    if (saved.get("kind") != "consumer" or saved.get("phase") != "unknown"
            or "operationType" in saved):
        return None
    from . import consumer_adoption as adoption, consumer_setup_discovery as discovery
    try:
        if _handle({"id": saved.get("id"), "root": str(root)})[1] != saved:
            return None
        found = await _current_discovery(discovery.discover(root))
        if (found.get("kind") != "consumer" or found.get("status") != "ready"
                or found.get("root") != saved["root"] or found.get("home") != saved["home"]):
            return None
        home = Path(found["home"])
        adoption._snapshot_existing(home, locations=installation.paths(root, installation.record(home)),
                                    allow_idle_workers=True)
        discovery.resolve(found["selection"], root)
        if read(root / RECORD) == saved:
            return found
    except (OSError, ValueError, KeyError, TypeError, RuntimeError, TimeoutError):
        pass
    return None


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
    if (saved and not _finished(saved) and saved.get("releaseChannel")
            and (saved.get("phase") != "unknown" or found.get("operation"))):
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


def ensure_linger():
    """Keep systemd user services running after a headless (SSH) sign-out.

    Only an explicitly headless Linux setup asks for this. It makes one
    unprivileged enable attempt, never uses sudo, and believes only the saved
    state read back from loginctl.
    """
    if sys.platform != "linux":
        return
    import pwd
    instead = "run setup with --foreground or --no-start"
    try:
        user = pwd.getpwuid(os.getuid()).pw_name
    except KeyError:
        uid = os.getuid()
        raise ValueError(f"This account (user id {uid}) has no user record, so setup cannot keep Amplifier "
                         f"running after you disconnect. Instead, {instead}, or ask an administrator to run: "
                         f"sudo loginctl enable-linger {uid}") from None
    executable = shutil.which("loginctl")
    if not executable:
        raise ValueError("Headless setup needs systemd's loginctl to keep Amplifier running after you "
                         f"disconnect, and it was not found. Instead, {instead}. On a computer with systemd, "
                         f"run: sudo loginctl enable-linger {shlex.quote(user)}")

    def run(*args):
        try:
            return subprocess.run([executable, *args], capture_output=True, text=True,
                                  timeout=10, check=False)
        except (OSError, subprocess.SubprocessError):
            return None

    def lingering():
        result = run("show-user", user, "-p", "Linger")
        return result is not None and result.returncode == 0 and result.stdout.strip() == "Linger=yes"

    if lingering():
        return
    # --no-ask-password: a remote install must never wait on a polkit prompt.
    run("--no-ask-password", "enable-linger", user)
    if not lingering():
        raise ValueError("Amplifier would stop when you disconnect. Without systemd (for example in a "
                         f"container), {instead}. Otherwise run this, then run setup again: "
                         f"sudo loginctl enable-linger {shlex.quote(user)}")


async def prepare(value):
    from . import consumer_adoption as adoption, consumer_setup_discovery as discovery
    from .consumer_setup import request as payload_request
    allowed = {"schemaVersion", "action", "archive", "destination", "delivery", "revision",
               "version", "target", "selection", "startup", "port", "makeSharedPrivate", "releaseChannel", "onlineConfirmation",
               "headless"}
    if set(value) - allowed or "selection" not in value:
        raise ValueError("Choose the installation that Setup found before continuing.")
    if "releaseChannel" in value:
        from .release_channels import channel
        channel(value["releaseChannel"])
    if "makeSharedPrivate" in value and type(value["makeSharedPrivate"]) is not bool:
        raise ValueError("The folder privacy choice must be true or false.")
    if "headless" in value and type(value["headless"]) is not bool:
        raise ValueError("The headless selection must be true or false.")
    payload = payload_request({k: v for k, v in value.items()
                               if k not in {"action", "selection", "makeSharedPrivate", "releaseChannel", "onlineConfirmation",
                                            "headless"}})
    root = installation._root(payload["destination"])
    fingerprint = _fingerprint(value)
    retry = current = None
    if os.path.lexists(root / RECORD):
        previous = read(root / RECORD)
        if previous.get("kind") == "script" and previous.get("phase") == "failed":
            retry = _preparation_retry(root, previous)
        elif previous.get("requestSha256") == fingerprint and not _finished(previous):
            return await observe({"id": previous.get("id"), "root": str(root)})
        elif not _finished(previous):
            current = await _current_after_unknown(root, previous)
            if current is None:
                raise ValueError("Another setup operation is saved here. Check its progress first.")
    found = current if current is not None else retry[0] if retry else discovery.discover(root)
    if found.get("kind") not in {"fresh", "script", "consumer"}:
        raise ValueError(found.get("message") or "Use this installation's normal updater.")
    if found.get("selection") != value["selection"]:
        raise ValueError("The installation changed. Check it again before continuing.")
    _require_online(value.get("onlineConfirmation"), found)
    # The choice activation will use: a new installation starts by default; an
    # existing one keeps its running or stopped state unless asked otherwise.
    startup = (payload["startup"] if found["kind"] == "fresh"
               else value.get("startup", found.get("service", {}).get("state") == "running"))
    if value.get("headless") and startup:
        # Before any installation write: a refusal leaves nothing to clean up.
        await _settled_thread(ensure_linger)
    if found["kind"] == "consumer":
        if "port" in value or value.get("makeSharedPrivate"):
            raise ValueError("Repair keeps the existing address and folder permissions.")
        root = installation._root(found["root"])
        with FileLock(root / ".consumer-setup-operation.lock", timeout=0, mode=0o600):
            discovery.resolve(value["selection"], payload["destination"])
            _require_online(value.get("onlineConfirmation"), found)
            prior = read(root / RECORD) if os.path.lexists(root / RECORD) else None
            if prior and not _finished(prior):
                current = await _current_after_unknown(root, prior)
                if current is None or current["selection"] != value["selection"]:
                    raise ValueError("An earlier setup operation needs observation or recovery first.")
            # The original operation remains finite rollback evidence, never
            # another live operation or an instruction to replay old effects.
            saved = {"schemaVersion": 1, "id": uuid.uuid4().hex, "root": str(root),
                     "requestSha256": fingerprint, "kind": "consumer", "phase": "preparing",
                     "startup": startup,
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
    locations, selected_ownership = ((retry[1], retry[2]["ownershipDirectory"]) if retry else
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
                # The full retry was revalidated under this lock before its
                # journals changed. Privacy recovery uses only discovery's
                # canonical selection and checks the resulting private identity.
                selection = discovery._selection(retry[2]) if retry else value["selection"]
                proof = discovery.make_shared_private(selection, root)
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


async def activate(operation, *, expected=None, headless=False):
    from . import consumer_adoption as adoption, installation_health
    from .consumer_setup import _start
    root, saved = _handle(operation)
    with FileLock(root / ".consumer-setup-operation.lock", timeout=0, mode=0o600):
        root, saved = _handle(operation)
        _require_online(expected, saved)
        if saved.get("rollbackStarted") or saved["phase"] not in {"prepared", "waiting"}:
            return await observe(operation, locked=True)
        if headless and saved["startup"]:
            # A continued headless setup may be hours after its preparation.
            await _settled_thread(ensure_linger)
        if saved["kind"] in {"script", "consumer"} and not saved.get("reinstall"):
            state = installation_health.service_state(Path(saved["home"]))
            if state == "running" or (saved["kind"] == "consumer" and state == "starting"):
                # This explicit setup action can pause the selected idle host
                # or a consumer service which cannot finish starting through
                # its normal owner. Record intent before the manager call,
                # and never replay an unconfirmed stop.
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
            if saved["kind"] == "fresh" and saved["phase"] in {"ready", "installed"}:
                saved["installCompleted"] = True
        except Exception as error:
            saved.update(phase="unknown", message=f"Setup could not confirm the result: {error} Check progress before recovery.")
        if not saved.get("installCompleted"):
            _save(root, saved)
        else:
            try:
                _save_durably(root, saved)
            except OSError as error:
                return _result(saved, status="unknown", message="Amplifier setup finished, but could not "
                               f"save that durably. Check progress again. {error}")
    return _result(saved)


def _observed_status(saved, service, ready):
    health = service.get("health", {})
    if ready or health.get("ok") is True:
        return "ready"
    return "installed" if health.get("service") == "stopped" or not saved["startup"] else "unknown"


async def _observe_launcher(saved):
    from .consumer_setup import _observe
    installed = installation.record(Path(saved["home"]))
    current = await _observe(installed["launcher"])
    return current["service"], current["ok"]


def _mark_completed(root, saved):
    """Save observed success over the current journal. Caller holds the operation lock."""
    current = read(root / RECORD)
    if current.get("id") != saved["id"] or current.get("rollbackStarted"):
        raise ValueError("The saved setup changed while it was being checked.")
    if current.get("installCompleted"):
        _fsync_directory(root)  # An earlier rename may not have been flushed.
    else:
        _save_durably(root, {**current, "installCompleted": True})


async def _record_completion(root, saved, *, locked):
    """Success is reported only once saved: a later restore must never delete it."""
    if locked:
        return _mark_completed(root, saved)
    loop = asyncio.get_running_loop()
    deadline = loop.time() + _COMPLETION_WAIT_SECONDS
    while True:
        try:
            with FileLock(root / ".consumer-setup-operation.lock", timeout=0, mode=0o600):
                return _mark_completed(root, saved)
        except Timeout:
            if loop.time() >= deadline:
                raise
        await asyncio.sleep(.1)  # Never block the loop which may hold the lock.


async def observe(operation, *, locked=False):
    from . import consumer_adoption as adoption
    root, saved = _handle(operation)
    if saved.get("operationType") == "remove":
        from .consumer_uninstall import result, retained
        if saved["phase"] == "removed":
            retained(root, saved=saved)
        return result(saved)
    if saved.get("rollbackStarted"):
        # A service stopped by rollback must never read as a finished installation.
        return _result(saved, status="unknown", message="Removing this unfinished installation has started but not "
                       "finished. Run Setup with --restore-previous to finish removing it.")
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
            service, ready = await _observe_launcher(saved)
        status = _observed_status(saved, service, ready)
        if saved["kind"] == "fresh" and status != "unknown":
            try:
                await _record_completion(root, saved, locked=locked)
            except (OSError, ValueError) as error:  # A lock timeout is an OSError.
                return _result(saved, status="unknown", service=service, message="Amplifier answered, but setup "
                               f"could not save that it finished. Check progress again. {error}")
        return _result(saved, status=status, service=service)
    except (OSError, ValueError, RuntimeError) as error:
        return _result(saved, status="unknown", message=f"Could not confirm the installation: {error}")


# Fresh-install rollback is deny-by-default. These are the only files recognized
# in the folders it deletes: what setup writes, and the empty records of a host
# which stopped before provisioning anything. Anything else is kept, including
# what a longer-running host installs for itself. Empty folders hold no data.
_GENERATED_FILES = re.compile(
    r"app/config/(\.consumer-network\.lock|\.shared-settings-migration\.lock|shared-settings-[a-f0-9]{16}\.json"
    r"|consumer-installation\.json|consumer-network\.json|linked-instances/v1\.lock"
    r"|auth/(control-token|session-secret)(\.lock)?|tls/(ca|leaf)\.(crt|key))"
    r"|app/\.reset\.lock|app/portability/(\.lock|identity\.json)|app/publishing/owner\.lock"
    r"|shared/projects/[^/]+/sessions/unified-[^/]+/context-intelligence/"
    r"(\.unified-append\.lock|events\.jsonl|metadata\.json)")
# Database -> tables which may hold rows before any use. Rows in the native
# catalog's and diagnostics' cache tables are checked further below.
_DATABASES = {
    "app/app.sqlite3": {"state", "state_records", "shell_records", "client_presentation_revision",
                        "history_directory_layout", "history_local_epoch", "history_directory_order",
                        "history_observation_revisions", "navigation_fact_versions", "storage_layout"},
    "app/native-catalog.sqlite3": {"native_cache_version", "native_revisions", "native_rows_epoch",
                                   "native_query_epochs", "native_row_facts", "native_projects",
                                   "native_files", "native_file_sources"},
    "app/diagnostics/events.sqlite3": {"records", "sqlite_sequence"},
    "app/observations.sqlite3": {"observation_lease"},
    "app/operations.sqlite3": set(),
    "app/recall.sqlite3": {"message_fts_data", "message_fts_config", "sqlite_sequence"},
    "app/schedules.sqlite3": {"scheduler_lease"},
    "app/publishing/state.sqlite3": set(),
    "app/portability/receipts.sqlite3": {"metadata"},
    "app/workspace-resources/reservations.sqlite3": set(),
}
# What the native catalog keeps about a host's own capture folder; no chat name or body.
_CAPTURE_FACTS = {"parent_id", "started_at", "last_event_at", "working_dir", "workspace", "status",
                  "_nativeFieldsVersion"}


def _pristine_server(root, path):
    """Whether the server settings are still exactly the ones setup generated."""
    import yaml
    from .consumer_network import _TLS
    from .deployment import validate_server
    allowed = [validate_server({})]  # Saved before an interrupted first TLS preparation.
    source = path.with_name("consumer-network.json")
    record = root / installation.RECORD
    # An interrupted teardown may have removed either copy of the identity.
    network = (installation._read(source) if os.path.lexists(source) else
               installation._read(record).get("network") if os.path.lexists(record) else None)
    if network:
        port = network["port"]
        allowed.append(validate_server({"bind": ["0.0.0.0", "::"], "port": port, "tls": _TLS,
            "public_origins": [f"https://localhost:{port}", f"https://{network['stableName']}:{port}"]}))
    return yaml.safe_load(path.read_text()) in allowed


def _pristine_global(root, saved, name, value):
    """Whether one application record still holds only what a new host writes."""
    workspace = str(root / "workspace")
    if name in {"schemaVersion", "releaseNoticeStartVersion", "updates", "runtime", "voice", "events",
                "diagnostics", "sharedHistory", "sharedVoiceMigration", "defaultBundleMigration",
                "canvasLibraryMigration", "selectedWorkspaceId"}:
        return True  # Runtime observations and migration markers, not saved work.
    if name == "selectedSessionId":
        return value is None
    if name in {"canvasArtifacts", "pinnedSessionIds", "devices"}:
        return not value
    if name == "conversationOrganization":
        return not any(value.values())
    if name == "smartTools":
        return not any(value.values())
    if name == "canvas":
        return value.get("open") is False and not value.get("events") and set(value) <= {"open", "events", "id"}
    if name == "feedback":
        return not value.get("requests") and not value.get("followups")
    if name == "portability":
        return not value.get("receipts")
    if name == "instanceBranding":
        return (value.get("customIcon") is False and value.get("name") == value.get("defaultName")
                and value.get("color") == value.get("defaultColor"))
    if name in {"newChatDefaults", "bundleDefaults"}:
        return all(value.get(key) is None for key in ("app", "workspace"))
    if name == "workspaceDefaults":
        return value.get("root") == str(root / "app/workspaces")
    if name == "workspaces":
        return len(value) <= 1 and all(row.get("path") == workspace and row.get("name") == "workspace"
                                       for row in value)
    if name == "theme":
        from .service import AppService
        return value == {"name": "Amplifier", "css": AppService.default_theme(None)}
    if name == "view":
        return value.items() <= {"setupJourney": "welcome", "mode": "chat", "panel": None, "draft": "",
                                 "scheme": "system", "layout": "balanced", "navChatScope": "workspace"}.items()
    if name == "notificationSettings":
        defaults = {"needsInput": False, "desktop": True, "preview": False, "completionBadge": False,
                    "enabled": False, "server": "https://ntfy.sh", "telegramEnabled": False,
                    "quietHoursEnabled": False, "quietHoursStart": "22:00", "quietHoursEnd": "07:00",
                    "quietHoursTimezone": "", "topicConfigured": False, "tokenConfigured": False,
                    "telegramBotTokenConfigured": False, "telegramChatIdConfigured": False}
        return value.items() <= defaults.items()
    if name == "settings":
        channels = {"recommended", saved.get("releaseChannel", "recommended")}
        updates = dict(value.get("updates", {}))
        if (updates.pop("channel", "recommended") not in channels
                or updates.pop("channelSetupOperation", saved["id"]) != saved["id"]
                or not updates.items() <= {"autoCheck": True, "autoInstall": True, "intervalHours": 4}.items()):
            return False
        helpers = value.get("chatHelpers", {})
        if any(helpers.get(key, default) != default for key, default in
               (("autoName", True), ("continuousRenaming", False), ("suggestedMessages", True), ("mode", "auto"),
                ("provider", None), ("model", None), ("effort", None), ("suggestionPrompt", None))):
            return False
        rest = {key: item for key, item in value.items() if key not in {"updates", "chatHelpers"}}
        return rest.items() <= {"preferredVoice": "gpt-live-1", "fallbackVoice": "gpt-realtime-2.1",
            "bundle": "work", "workspace": workspace, "workspaces": {}, "newChatDefault": None,
            "fallbackVoiceName": "", "voiceName": "marin", "voiceInterruptions": True,
            "voiceLanguage": "en"}.items()
    return False


def _rows(db, table):
    """Every column of every row, so a column setup never wrote cannot be missed."""
    cursor = db.execute(f"SELECT * FROM {table}")
    columns = [column[0] for column in cursor.description]
    return (dict(zip(columns, values)) for values in cursor)


def _only_start_markers(root, db):
    """Whether diagnostics holds only what a host writes when it starts.

    A marker names the host's own capture and the default workspace, never
    nothing; its payload lives in that capture and must hold no other field.
    """
    from .session_files import project_slug, read_event
    workspace = str(root / "workspace")
    project = project_slug(workspace)
    for row in _rows(db, "records"):
        session = row.get("session")
        if (set(row) != {"seq", "id", "at", "stream", "session", "workspace", "event", "data"}
                or row["stream"] != "app" or row["event"] != "app:started" or row["workspace"] != workspace
                or not re.fullmatch(
                    r"unified-[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}",
                    session or "",
                )):
            return False
        reference = json.loads(row["data"])
        capture = root / "shared/projects" / project / "sessions" / session / "context-intelligence/events.jsonl"
        if (set(reference) != {"$event", "offset", "bytes", "eventId", "sha256"}
                or reference["$event"] != str(capture) or reference["eventId"] != row["id"]):
            return False
        try:
            record = read_event(reference)
        except (OSError, ValueError):
            return False
        data = record["data"]
        if (set(record) != {"event", "workspace", "timestamp", "data"}
                or record["event"] != "app:started" or record["workspace"] != project
                or set(data) != {"app", "event_id", "session_id", "stream", "timestamp", "version"}
                or (data["app"], data["stream"], data["session_id"]) != ("amplifier-unified", "app", session)):
            return False
    return True


def _only_default_project(root, db):
    """Whether the catalog knows only the empty default workspace, as scanned."""
    from .session_files import project_slug
    workspace = str(root / "workspace")
    project = project_slug(workspace)
    key = {"namespace": hashlib.sha256(str(root / "shared").encode()).hexdigest(), "project": project}
    expected = {"id": uuid.uuid5(uuid.NAMESPACE_URL, workspace).hex, "nativeProject": project,
                "path": workspace, "name": "workspace",
                "sessionCount": 0, "workerSessionCount": 0, "internalSessionCount": 0}
    for row in _rows(db, "native_projects"):
        value = json.loads(row.pop("value"))
        if row != key or set(value) != {"workspace"}:
            return False
        metadata = dict(value["workspace"])
        # Availability is observed, not chosen; everything else is fixed.
        if type(metadata.pop("available", None)) is not bool or metadata != expected:
            return False
    return True


def _pristine_cache(root, db, relative, tables):
    """Whether cache rows only describe a new host which nobody has used."""
    capture = re.compile(re.escape(str(root)) + r"/shared/projects/[^/]+/sessions/unified-[^/]+/.+").fullmatch
    if relative == "app/diagnostics/events.sqlite3":
        return "records" not in tables or _only_start_markers(root, db)
    if "native_projects" in tables and not _only_default_project(root, db):
        return False
    if "native_files" in tables:  # Host captures carry no chat metadata.
        for path, raw in db.execute("SELECT path, value FROM native_files"):
            facts = json.loads(raw)[1]
            if not capture(path) or facts and (set(facts) - _CAPTURE_FACTS or facts.get("parent_id")
                                               or facts.get("working_dir") != str(root / "workspace")):
                return False
    if "native_file_sources" in tables:
        return all(capture(path) for (path,) in db.execute("SELECT path FROM native_file_sources"))
    return True


def _pristine_database(root, saved, relative, path):
    from . import consumer_adoption as adoption
    from .cold_display import load
    allowed = _DATABASES[relative]
    application = relative == "app/app.sqlite3"
    with closing(adoption._database(path.parent) if application else
                 sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
        tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
        for table in tables - allowed:
            quoted = '"' + table.replace('"', '""') + '"'
            if db.execute(f"SELECT 1 FROM {quoted} LIMIT 1").fetchone():
                return False
        if relative in {"app/native-catalog.sqlite3", "app/diagnostics/events.sqlite3"}:
            return _pristine_cache(root, db, relative, tables)
        if not application:
            return True
        if "shell_records" in tables and db.execute(
                "SELECT 1 FROM shell_records WHERE kind!='appearance-identity' LIMIT 1").fetchone():
            return False
        if "state" in tables:
            for (raw,) in db.execute("SELECT value FROM state").fetchall():
                value = json.loads(raw)
                if (set(value) - {"revision", "sessions", "runtimeControl"}
                        or value.get("sessions") or value.get("runtimeControl")):
                    return False
        if "state_records" in tables:
            for kind, name, raw in db.execute("SELECT kind, id, value FROM state_records").fetchall():
                if kind == "revision":
                    continue
                if kind != "global":
                    return False  # Chats and every other saved object.
                value = json.loads(raw)
                if isinstance(value, dict) and "$resource" in value:
                    value = load(db, value)
                if isinstance(value, dict) and value.get("present") is True:
                    value = value["value"]
                if not _pristine_global(root, saved, name, value):
                    return False
    return True


_SIDECAR = re.compile(r"-(wal|shm|journal)$")


def _generated(root, saved, relative, path):
    """Whether one file beneath a deletable folder is provably not user data.

    ``relative`` names the file in the installation; ``path`` is where to read it.
    """
    if not stat.S_ISREG(path.lstat().st_mode):
        return False  # No link or special file is ever setup's own here.
    if relative == "bin/amplifier":
        return path.read_bytes() == installation._launcher(root)
    if relative == "app/config/server.yaml":
        return _pristine_server(root, path)
    if relative == "app/config/linked-instances/v1.json":
        ledger = installation._read(path)
        return not ledger.get("links") and not ledger.get("commands")
    if _GENERATED_FILES.fullmatch(relative):
        return True
    database = _SIDECAR.sub("", relative)
    if database not in _DATABASES:
        return False
    owner = path.with_name(database.rsplit("/", 1)[1])
    # A sidecar is only ever part of a present database which passes inspection.
    if database != relative and not (os.path.lexists(owner) and stat.S_ISREG(owner.lstat().st_mode)):
        return False
    return _pristine_database(root, saved, database, owner)


def _require_generated(root, saved, relative, path):
    import yaml
    try:
        generated = _generated(root, saved, relative, path)
    except (sqlite3.Error, yaml.YAMLError, KeyError, IndexError, TypeError, AttributeError) as error:
        raise ValueError("The installation's saved records could not be checked. Its files were kept.") from error
    if not generated:
        raise ValueError("This installation holds saved work or settings, or other files setup did not create. "
                         f"Its files were kept. Found: {relative}")


def _require_no_user_data(root, saved):
    """A fresh journal can outlive a used install; saved work always wins.

    The program slot (``bootstrap``) is setup's own. Every file or link in the
    other deletable folders must be positively recognized, or nothing is removed.
    """
    from .consumer_ownership import require_unused
    require_unused(root / "app", root / "shared")

    def fail(error):
        raise error

    for name in ("bin", "app", "shared", "ownership", "workspace"):
        if not os.path.lexists(root / name):
            continue
        for current, folders, files in os.walk(root / name, onerror=fail):
            links = [item for item in folders if os.path.islink(os.path.join(current, item))]
            for item in (*files, *links):
                path = Path(current, item)
                _require_generated(root, saved, path.relative_to(root).as_posix(), path)


def _fresh_service(root):
    """The digest of this fresh installation's own user unit, or None."""
    from . import deployment_service as services
    locations = installation.paths(root)
    home = locations["home"]
    path = services.unit_path()
    if not os.path.lexists(path) or str(home) not in path.read_text(errors="replace"):
        return None  # Another installation's service is never touched.
    _, raw = services.registration(home)
    if not services.registration_targets(raw, home=home, launcher=installation._launcher_path(root),
            workspace=locations["workspace"], ownership=locations["ownership"]):
        raise ValueError("The service was changed after setup. It and the installation were kept.")
    return hashlib.sha256(raw).hexdigest()


def _require_unfinished(root, saved):
    """Delete only on affirmative evidence that the installation never finished.

    The journal proves activation was never reached, or that preparation failed;
    an earlier rollback already decided. After an activation attempt, only the
    service manager reporting a failed service is evidence of failure.
    """
    if saved.get("rollbackStarted") or saved["phase"] in {"preparing", "prepared", "waiting", "failed"}:
        return
    inconclusive = "Could not confirm whether this installation finished setup. Its files were kept."
    record = root / installation.RECORD
    if not os.path.lexists(record) or installation._read(record).get("phase") != "complete":
        raise ValueError(inconclusive)
    try:
        # A thread of its own: rollback is synchronous but has async callers.
        with ThreadPoolExecutor(max_workers=1) as worker:
            service, ready = worker.submit(asyncio.run, _observe_launcher(saved)).result()
        status = _observed_status(saved, service, ready)
        failed = service.get("health", {}).get("service") == "failed"
    except (OSError, ValueError, KeyError, TypeError, AttributeError, RuntimeError, TimeoutError) as error:
        raise ValueError(inconclusive) from error
    if status != "unknown":
        _mark_completed(root, saved)
        raise ValueError("This installation finished setup and will not be rolled back. Its files were kept.")
    if not failed:
        raise ValueError(inconclusive)


def _require_one_filesystem(path, mount):
    """Recursive deletion must not descend into a mounted folder."""
    from .consumer_uninstall import _mount

    def fail(error):
        raise error

    for current, _, _ in os.walk(path, onerror=fail):
        descriptor = os.open(current, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            if _mount(descriptor) != mount:
                raise ValueError("The installation contains a mounted folder. Its files were kept.")
        finally:
            os.close(descriptor)


@contextmanager
def _directory_fd(name, expected, *, parent=None):
    """Open a folder only while it is still the exact one that was validated."""
    from .consumer_uninstall import _identity
    descriptor = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
    try:
        if expected is not None and _identity(os.fstat(descriptor)) != expected:
            raise ValueError("A folder changed during rollback. The replacement was kept.")
        yield descriptor
    finally:
        os.close(descriptor)


def _entry_identity(descriptor, name, check):
    from .consumer_uninstall import _identity
    info = os.stat(name, dir_fd=descriptor, follow_symlinks=False)
    identity = _identity(info)
    # Files must also be unchanged. Readers of checked databases rewrite -shm.
    if not stat.S_ISDIR(info.st_mode) and not (check and name.endswith("-shm")):
        identity += [info.st_size, info.st_mtime_ns]
    return identity


def _checked_entries(descriptor, relative, check):
    """List one pinned folder after checking every data file in it."""
    checked = set()
    while True:
        names = os.listdir(descriptor)
        unchecked = [name for name in names if name not in checked] if check else []
        if not unchecked:
            return {name: _entry_identity(descriptor, name, check) for name in names}
        folder = Path(os.readlink(f"/proc/self/fd/{descriptor}"))
        for name in unchecked:  # Checking a database can create its sidecars.
            if not stat.S_ISDIR(os.stat(name, dir_fd=descriptor, follow_symlinks=False).st_mode):
                check(f"{relative}/{name}", folder / name)
            checked.add(name)


def _inventory(descriptor, relative, mount, check):
    """Validate and record every entry beneath one pinned folder before any removal."""
    from .consumer_uninstall import _mount
    if _mount(descriptor) != mount:
        raise ValueError("The installation contains a mounted folder. Its files were kept.")
    entries = {}
    for name, identity in _checked_entries(descriptor, relative, check).items():
        children = None
        if stat.S_ISDIR(identity[3]):
            with _directory_fd(name, identity, parent=descriptor) as child:
                children = _inventory(child, f"{relative}/{name}", mount, check)
        entries[name] = (identity, children)
    return entries


def _remove_empty(parent, name):
    try:
        os.rmdir(name, dir_fd=parent)
    except OSError as error:
        if error.errno != errno.ENOTEMPTY:
            raise
        raise ValueError("A folder changed during rollback. Its new files were kept.") from error


def _remove_inventoried(descriptor, relative, mount, check, inventory):
    """Unlink only validated entries through pinned folders; links are never followed."""
    from .consumer_uninstall import _mount
    changed = "A folder changed during rollback. The new or changed files were kept."
    if _mount(descriptor) != mount:
        raise ValueError("The installation contains a mounted folder. Its files were kept.")
    present = _checked_entries(descriptor, relative, check)
    if any(name not in inventory or inventory[name][0] != identity for name, identity in present.items()):
        raise ValueError(changed)
    # Sidecars go before their database, so an interrupted removal orphans none.
    for name in sorted(present, key=lambda item: (not _SIDECAR.search(item), item)):
        identity, children = inventory[name]
        if _entry_identity(descriptor, name, check) != identity:
            raise ValueError(changed)
        if children is None:
            os.unlink(name, dir_fd=descriptor)  # Shared hardlinks (package caches) stay intact.
            continue
        with _directory_fd(name, identity, parent=descriptor) as child:
            _remove_inventoried(child, f"{relative}/{name}", mount, check, children)
        _remove_empty(descriptor, name)


def _teardown_fresh(root, saved):
    """Remove an unfinished new Linux installation. Caller holds the operation lock.

    Only the journal's preflight-confirmed `fresh` kind grants this authority.
    Upgrades, repairs, adoptions, completed installations and installations
    holding saved work are never deleted here.
    """
    from . import consumer_setup_discovery as discovery, deployment_service as services
    from .consumer_ownership import require_unused
    from .consumer_uninstall import _mount, _stamp
    from .reset import assert_no_processes, repair_lock
    if (sys.platform != "linux" or saved.get("kind") != "fresh" or "operationType" in saved
            or saved.get("installCompleted")
            or saved.get("phase") not in {"preparing", "prepared", "waiting", "failed", "activating", "unknown"}):
        raise ValueError("Only an unfinished new installation can be rolled back. Its files were kept.")
    changed = "This folder no longer matches the new installation. Its files were kept."
    record = root / installation.RECORD
    home = root / "app"

    def validate():
        """Check ownership, links and mounts; return the identities to delete."""
        identity = _stamp(root)
        if os.path.lexists(record):
            value = installation._read(record)
            if value.get("root") != str(root) or "paths" in value or "adoption" in value:
                raise ValueError(changed)
        if saved.get("home", str(home)) != str(home) or os.path.lexists(root / "wsl-startup.json"):
            raise ValueError(changed)
        with _directory_fd(root, identity) as descriptor:
            mount = _mount(descriptor)
        folders = {}
        for name in ("bootstrap", "bin", "app", "shared", "ownership", "workspace"):
            if os.path.lexists(root / name):
                folders[name] = _stamp(root / name)  # Refuses a redirected or foreign folder.
                if not (root / name).is_dir():
                    raise ValueError(changed)
                _require_one_filesystem(root / name, mount)
        return identity, mount, folders

    validated = validate()
    _require_no_user_data(root, saved)
    _require_unfinished(root, saved)
    try:
        registration = _fresh_service(root)
        state = discovery._manager(services.unit_path()) if registration else None
        # Every refusal above leaves no trace. From here teardown may be partial:
        # record that first, so a retry finishes it and never reads it as installed.
        if not saved.get("rollbackStarted"):
            saved = {**saved, "rollbackStarted": True}
            _save_durably(root, saved)
        if state not in {None, "stopped", "absent"}:
            services._systemctl("stop", services.UNIT_NAME, timeout=60)
            if discovery._manager(services.unit_path()) == "failed":
                services._systemctl("reset-failed", services.UNIT_NAME, timeout=30)
        with repair_lock(home) if home.is_dir() else nullcontext(), installation._install_lock(root):
            assert_no_processes(root / "bootstrap", home)
            # Again, now that the service is stopped and the locks are held.
            identity, mount, folders = validate()
            if ((identity, mount, folders) != validated or read(root / RECORD) != saved
                    or _fresh_service(root) != registration):
                raise ValueError(changed)
            require_unused(home, root / "shared")
            data = partial(_require_generated, root, saved)
            checks = {name: None if name == "bootstrap" else data for name in folders}
            with _directory_fd(root, identity) as descriptor, ExitStack() as held:
                # Pin and validate every folder before the first removal.
                pinned = {name: held.enter_context(_directory_fd(name, witness, parent=descriptor))
                          for name, witness in folders.items()}
                inventory = {name: _inventory(pinned[name], name, mount, checks[name]) for name in folders}
                if registration:
                    services.uninstall(home, expected_registration_sha256=registration)
                if any(_stamp(root / name) != witness for name, witness in folders.items()):
                    raise ValueError("A folder changed during rollback. The replacement was kept.")
                for name in folders:
                    _remove_inventoried(pinned[name], name, mount, checks[name], inventory[name])
                    _remove_empty(descriptor, name)
                # The journal goes last, so an interrupted teardown can be repeated.
                for name in (installation.RECORD, RECORD):
                    with suppress(FileNotFoundError):
                        os.unlink(name, dir_fd=descriptor)
    except subprocess.SubprocessError as error:
        raise RuntimeError("The background service could not be removed. Check it, then try again.") from error
    with _directory_fd(root, identity) as descriptor:
        for name in (".consumer-install.lock", ".consumer-setup-operation.lock"):
            with suppress(FileNotFoundError):
                os.unlink(name, dir_fd=descriptor)
        kept = sorted(os.listdir(descriptor))
    if not kept:
        root.rmdir()  # Only ever an empty folder.
    saved.update(phase="rolled-back", message="The unfinished installation was removed."
                 + (f" Other files in {root} were kept." if kept else ""))
    return _result(saved, serviceRemoved=bool(registration), rootRemoved=not kept)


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
        elif saved["kind"] == "fresh" and sys.platform == "linux":
            return _teardown_fresh(root, saved)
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
            return await observe(operation, locked=True)
        current = installation.record(Path(saved["home"]))
        # Only a completed install reaches Start; its rollback authority ends here.
        # Flush that before changing phase, so a failed flush leaves Start retryable.
        saved["installCompleted"] = True
        _save_durably(root, saved)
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
    if action == "activate" and set(value) == {"schemaVersion", "action", "operation", "headless"}:
        if type(value["headless"]) is not bool:
            raise ValueError("The headless selection must be true or false.")
        return await activate(value["operation"], headless=value["headless"])
    if action in {"activate", "observe", "rollback", "start"} and set(value) == {"schemaVersion", "action", "operation"}:
        if action == "rollback":
            return rollback(value["operation"])
        if action == "start":
            return await start(value["operation"])
        return await (activate(value["operation"]) if action == "activate" else observe(value["operation"]))
    raise ValueError("Choose a supported setup operation.")
