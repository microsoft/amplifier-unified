"""Installed backend for the small online bootstrap; lifecycle stays canonical."""
from __future__ import annotations

import argparse
import asyncio
import json
import hashlib
import os
from pathlib import Path
import sys

from . import release_channels
from .consumer_bundles import _object
from .update_diagnostics import exception_facts


def _digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def confirmation(value, found, authority):
    """One stable original offer, never a capability or a second saved intent."""
    inputs = {key: value.get(key) for key in (
        "destination", "delivery", "revision", "version", "target", "channel", "startup",
        "repair", "adoptExisting", "makeSharedPrivate", "nativeClient", "windowsDesktop", "noOpen")}
    return {"schemaVersion": 1, "identity": _digest({"input": inputs, "authority": authority,
            "root": found.get("root"), "kind": found.get("kind"), "selection": found.get("selection")})}


def require_confirmation(value, found, authority):
    if (value.get("selection") != found.get("selection")
            or value.get("confirmation") != confirmation(value, found, authority)):
        raise ValueError("The installation or setup choice changed. Check it again before continuing.")


def private_folder_consent(value, found):
    """A separate explicit decision, never a rewrite of the original offer."""
    if "privateFolderConsent" in value:
        if (value["privateFolderConsent"] is not True or value.get("confirmPlan") is not True
                or value.get("action") != "install" or found.get("kind") != "script"
                or not found.get("sharedFolderPrivacy")):
            raise ValueError("The private-folder choice no longer matches Setup's offer.")
        return True
    return value.get("makeSharedPrivate") is True


def selection_order(delivery, version, current):
    """One ordering rule for the offered plan and the locked install recheck."""
    from .app_updates import version_tuple
    if not current:
        return None
    if delivery.get("kind") == "composed":
        previous = (current.get("delivery") or current.get("consumerBundle") or {}).get("recipe")
        return release_channels.compare(delivery["recipe"], version=current.get("version"), installed_recipe=previous)
    desired, before = version_tuple(version), version_tuple(current.get("version"))
    if desired is None or before is None:
        raise ValueError("The installation version could not be confirmed.")
    return "ahead" if desired < before else "current" if desired == before else "update"


def plan_result(value, found, authority, current, *, pending_matches=True):
    """Project an owner-verified decision; no native UI interprets versions."""
    action, installed = None, current.get("version") if current else None
    allowed = (found.get("ok") is not False and found.get("kind") in {"fresh", "script", "legacy", "consumer"}
               and found.get("status") not in {"unknown", "failed", "blocked"})
    if found.get("operation") and found.get("status") not in {"ready", "installed", "rolled-back", "repair-available"}:
        allowed = allowed and found.get("canActivate") is True and pending_matches
    elif found.get("status") == "waiting":
        allowed = False
    if value.get("adoptExisting") and found.get("kind") == "fresh":
        raise ValueError("No existing Amplifier installation was found.")
    order = selection_order(value["delivery"], value["version"], current)
    if order == "ahead":
        raise ValueError("This installation is newer than the selected channel. Its files were kept.")
    if allowed:
        action = ("install" if found["kind"] == "fresh" else
                  "update" if found["kind"] in {"script", "legacy"} else
                  "repair" if order in {None, "current"} or found.get("status") == "repair-available" else "update")
    privacy = bool(allowed and found.get("kind") == "script" and found.get("sharedFolderPrivacy"))
    message = ("Check the earlier setup selection before choosing another release." if not pending_matches else
               "Make this Amplifier folder private to your account and continue. Your chats and settings will be kept." if privacy else
               f"{action.capitalize()} Amplifier and keep your chats and settings." if allowed else
               found.get("message") or "Check the saved setup operation before continuing.")
    return {**found, "plan": {"action": action, "channel": release_channels.channel(value["channel"]),
            "version": value["version"], "installedVersion": installed, "canConfirm": bool(allowed),
            "requiresPrivateFolder": privacy, "message": message},
            "confirmation": confirmation(value, found, authority)}


def _posix_current(found, value):
    from . import consumer_setup_discovery as discovery, consumer_installation as installation
    if found.get("kind") == "consumer":
        return installation.repair_selection(found["root"], delivery=value["delivery"],
            version=value["version"], target=value["target"])[2]
    if found.get("kind") == "script":
        from . import application_generations as generations
        locations = discovery.resolve(found["selection"], value["destination"],
                                      allow_private_folder=bool(found.get("sharedFolderPrivacy")))
        return generations.active(locations["home"]) or {"version": discovery.legacy_version(locations["bootstrap"])}
    return None


def _same_prepared(saved, value):
    from . import consumer_setup_operations as operations
    if saved.get("phase") not in {"prepared", "waiting"}:
        return False
    identity = operations.installation._read(Path(saved['root']) / operations.installation.RECORD)
    selected = (saved.get('repair') or {}).get('replacement', identity)
    return (selected.get('delivery') == value.get('delivery') and saved.get('releaseChannel') == value.get('channel')
            and saved.get('version') == value.get('version') and saved.get('revision') == value.get('revision'))


async def _remove(value):
    from .consumer_online import _remove_request_value
    _remove_request_value(value)
    if os.name != "posix" or sys.platform not in {"linux", "darwin"}:
        raise ValueError("Use this computer's native Amplifier removal entry.")
    from . import consumer_setup_operations as operations
    if value["action"] == "observe":
        _, saved = operations._handle(value["operation"])
        if saved.get("operationType") != "remove":
            raise ValueError("Choose the original saved removal operation.")
    return await operations.request(value)


async def _operation(value):
    from .consumer_online import _operation_request_value
    _operation_request_value(value)
    if os.name != "posix" or sys.platform not in {"linux", "darwin"}:
        raise ValueError("Use this computer's native Amplifier setup entry.")
    from . import consumer_setup_operations as operations
    _, saved = operations._handle(value["operation"])
    if "operationType" in saved:
        raise ValueError("Choose the original saved installation operation, not a removal operation.")
    return await operations.request(value)


async def run(value, *, remove_mode=False, operation_mode=False):
    if remove_mode and operation_mode:
        raise ValueError("Choose one setup request mode.")
    if operation_mode:
        return await _operation(value)
    if remove_mode:
        return await _remove(value)
    if not isinstance(value, dict) or value.get("schemaVersion") != 1 or value.get("action") not in {"discover", "plan", "install"}:
        raise ValueError("The setup request is invalid.")
    if 'nativeOnly' in value and (value['nativeOnly'] is not True or os.name != 'nt'
                                  or value['action'] != 'install'):
        raise ValueError('Native app maintenance requires its Windows installation request.')
    if "confirmPlan" in value and type(value["confirmPlan"]) is not bool:
        raise ValueError("The setup confirmation mode must be true or false.")
    if "makeSharedPrivate" in value and type(value["makeSharedPrivate"]) is not bool:
        raise ValueError("The folder privacy choice must be true or false.")
    if "privateFolderConsent" in value and (
            value["privateFolderConsent"] is not True or value.get("action") != "install"
            or value.get("confirmPlan") is not True):
        raise ValueError("The private-folder choice must explicitly confirm Setup's offer.")
    if value["action"] == "plan" and value.get("confirmPlan") is not True:
        raise ValueError("Setup needs its original confirmed plan.")
    if "nativeClient" in value and (type(value["nativeClient"]) is not bool or sys.platform != "linux"):
        raise ValueError("The native setup request is invalid.")
    if os.name == "nt":
        from .consumer_online_windows import run as windows
        return await windows(value)
    from . import consumer_setup_operations as operations
    from .release_channel_settings import read_saved
    found = await operations.discover(value["destination"])
    if found.get("removed") is True:
        found["channel"] = operations.online_confirmation(found)["channel"]
    elif found.get("home"):
        found["channel"] = read_saved(Path(found["home"])) or release_channels.DEFAULT
    else:
        found["channel"] = release_channels.DEFAULT
    if found.get('operation') and found.get('status') not in {'ready', 'installed', 'rolled-back'}:
        _, saved = operations._handle(found['operation'])
        if saved.get('releaseChannel'):
            found['channel'] = release_channels.channel(saved['releaseChannel'])
    if value["action"] == "discover":
        return found
    chosen = release_channels.channel(value["channel"])
    bound = value.get("confirmPlan") is True
    authority = operations.online_confirmation(found) if bound else None
    if value["action"] == "plan":
        saved = operations._handle(found["operation"])[1] if found.get("operation") else None
        pending = saved is not None and not operations._finished(saved)
        # Prepared input already carries its qualified selection; do not read
        # a half-installed payload as a completed consumer installation.
        current = None if pending else _posix_current(found, value)
        return plan_result(value, found, authority, current,
                           pending_matches=not pending or _same_prepared(saved, value))
    if bound:
        require_confirmation(value, found, authority)
    private_consent = private_folder_consent(value, found)
    if found.get("operation") and found.get("status") not in {"ready", "installed", "rolled-back"}:
        if (found.get('canActivate') is True and value.get('yes') is True
                and found.get('version') == value.get('version') and found.get('revision') == value.get('revision')):
            # Continue the exact saved, known pre-effect operation. Never
            # replace its selection with the newly resolved recipe on a retry.
            _, saved = operations._handle(found['operation'])
            identity = operations.installation._read(Path(found['root']) / operations.installation.RECORD)
            selected = (saved.get('repair') or {}).get('replacement', identity)
            if selected.get('delivery') == value.get('delivery') and saved.get('releaseChannel') == chosen:
                result = await operations.activate(found['operation'],
                    expected=authority if bound else None)
                from .consumer_browser_setup import finish
                return await asyncio.to_thread(finish, result, no_open=value.get('noOpen', False),
                                               native_client=value.get('nativeClient', False))
        # Reopening Setup observes a saved uncertain effect; it is not new intent
        # to repeat activation or stop/start the installed service.
        return found
    if found.get("kind") not in {"fresh", "script", "consumer"}:
        return {**found, "ok": False, "status": "needs-attention"}
    if value.get("adoptExisting") and found["kind"] == "fresh":
        raise ValueError("No existing Amplifier installation was found.")
    if not value.get("yes"):
        return {**found, "status": "confirmation-required", "message":
                "Install Amplifier and keep any existing chats and settings?"}
    if found.get("sharedFolderPrivacy") and not private_consent:
        return {**found, "status": "confirmation-required", "message":
                "Make this Amplifier folder private to your account and continue?"}
    request = {"schemaVersion": 1, "action": "prepare", "destination": value["destination"],
               "archive": value["archive"], "delivery": value["delivery"],
               "revision": value["revision"], "version": value["version"], "target": value["target"],
               "selection": value["selection"] if bound else found["selection"], "releaseChannel": chosen}
    if bound:
        request["onlineConfirmation"] = authority
    if private_consent and found.get("sharedFolderPrivacy"):
        request["makeSharedPrivate"] = True
    if "startup" in value:
        request["startup"] = value["startup"]
    prepared = await operations.prepare(request)
    if prepared.get("status") != "prepared" or prepared.get("canActivate") is not True:
        return prepared
    result = await operations.activate(prepared["operation"])
    from .consumer_browser_setup import finish
    return await asyncio.to_thread(finish, result, no_open=value.get("noOpen", False),
                                   native_client=value.get("nativeClient", False))


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--request", type=Path, required=True)
    parser.add_argument("--native-client", action="store_true")
    parser.add_argument("--confirm-plan", action="store_true")
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--remove-mode", action="store_true")
    modes.add_argument("--operation-mode", action="store_true")
    args = parser.parse_args(argv)
    phase = "validate"
    try:
        if args.operation_mode:
            from .consumer_online import _operation_request_file
            if args.native_client or args.confirm_plan:
                raise ValueError("Operation requests cannot be combined with installation or repair modes.")
            with _operation_request_file(args.request) as (value, check):
                check()
                phase = value["action"]
                result = asyncio.run(run(value, operation_mode=True))
        elif args.remove_mode:
            from .consumer_online import _remove_request_file
            if args.native_client or args.confirm_plan:
                raise ValueError("Removal cannot be combined with installation or repair modes.")
            with _remove_request_file(args.request) as (value, check):
                check()
                phase = value["action"]
                result = asyncio.run(run(value, remove_mode=True))
        else:
            raw = args.request.read_bytes()
            if len(raw) > 128 * 1024:
                raise ValueError("The setup request is too large.")
            value = json.loads(raw, object_pairs_hook=_object)
            if not isinstance(value, dict) or args.native_client != value.get("nativeClient", False):
                raise ValueError("The native setup mode does not match its request.")
            if args.confirm_plan != value.get("confirmPlan", False):
                raise ValueError("The setup confirmation mode does not match its request.")
            if value.get("schemaVersion") == 1 and value.get("action") in ("discover", "plan", "install"):
                phase = value["action"]
            result = asyncio.run(run(value))
    except (OSError, ValueError, RuntimeError, KeyError, TypeError) as error:
        result = {"schemaVersion": 1, "ok": False, "status": "failed", "message": str(error),
                  "failurePhase": phase, **exception_facts(error)}
    print(json.dumps(result, sort_keys=True))
    return 1 if result.get("ok") is False else 0


if __name__ == "__main__":
    raise SystemExit(main())
