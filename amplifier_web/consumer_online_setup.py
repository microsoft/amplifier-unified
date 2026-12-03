"""Installed backend for the small online bootstrap; lifecycle stays canonical."""
from __future__ import annotations

import argparse
import asyncio
import json
import os
from pathlib import Path
import sys

from . import release_channels
from .consumer_bundles import _object
from .update_diagnostics import exception_facts


async def run(value):
    if not isinstance(value, dict) or value.get("schemaVersion") != 1 or value.get("action") not in {"discover", "install"}:
        raise ValueError("The setup request is invalid.")
    if "nativeClient" in value and (type(value["nativeClient"]) is not bool or sys.platform != "linux"):
        raise ValueError("The native setup request is invalid.")
    if os.name == "nt":
        from .consumer_online_windows import run as windows
        return await windows(value)
    from . import consumer_setup_operations as operations
    from .release_channel_settings import read_saved
    found = await operations.discover(value["destination"])
    if found.get("home"):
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
    if found.get("operation") and found.get("status") not in {"ready", "installed", "rolled-back"}:
        if (found.get('canActivate') is True and value.get('yes') is True
                and found.get('version') == value.get('version') and found.get('revision') == value.get('revision')):
            # Continue the exact saved, known pre-effect operation. Never
            # replace its selection with the newly resolved recipe on a retry.
            _, saved = operations._handle(found['operation'])
            identity = operations.installation._read(Path(found['root']) / operations.installation.RECORD)
            selected = (saved.get('repair') or {}).get('replacement', identity)
            if selected.get('delivery') == value.get('delivery') and saved.get('releaseChannel') == chosen:
                result = await operations.activate(found['operation'])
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
    if found.get("sharedFolderPrivacy") and not value.get("makeSharedPrivate"):
        return {**found, "status": "confirmation-required", "message":
                "Make this Amplifier folder private to your account and continue?"}
    request = {"schemaVersion": 1, "action": "prepare", "destination": value["destination"],
               "archive": value["archive"], "delivery": value["delivery"],
               "revision": value["revision"], "version": value["version"], "target": value["target"],
               "selection": found["selection"], "releaseChannel": chosen}
    if value.get("makeSharedPrivate") and found.get("sharedFolderPrivacy"):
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
    args = parser.parse_args(argv)
    phase = "validate"
    try:
        raw = args.request.read_bytes()
        if len(raw) > 128 * 1024:
            raise ValueError("The setup request is too large.")
        value = json.loads(raw, object_pairs_hook=_object)
        if not isinstance(value, dict) or args.native_client != value.get("nativeClient", False):
            raise ValueError("The native setup mode does not match its request.")
        if value.get("schemaVersion") == 1 and value.get("action") in ("discover", "install"):
            phase = value["action"]
        result = asyncio.run(run(value))
    except (OSError, ValueError, RuntimeError, KeyError, TypeError) as error:
        result = {"schemaVersion": 1, "ok": False, "status": "failed", "message": str(error),
                  "failurePhase": phase, **exception_facts(error)}
    print(json.dumps(result, sort_keys=True))
    return 1 if result.get("ok") is False else 0


if __name__ == "__main__":
    raise SystemExit(main())
