"""One bounded owner choice and rolling start limit. No sign-in tracking.

The main task XML is unchanged. Only selected, enrolled registrations use this
gate. Stop is persistent. Only explicit Start clears it. Paused ticks are reads.
"""
from __future__ import annotations

from contextlib import contextmanager
import json
from pathlib import Path
import re
import time
import uuid

RECORD = "task-lifetime.json"
LOCK = "task-lifetime.lock"
LIMIT = 4096
WINDOW = 6 * 60 * 60
STARTS = 3
MAINTENANCE_PROTOCOL = 1
SELECTED = False  # Only controlled fixtures select D+ until native acceptance.
STOPPED = "Amplifier is stopped by you. Use Amplifier's Start to start it again."
BUDGET = "Amplifier paused after three automatic starts in six hours. Use Amplifier's Start to try again."
UNREADABLE = "Amplifier could not read its saved start choice. Use Amplifier's Start to try again."


class Paused(RuntimeError):
    """An automatic entry cannot start. This is not a new app failure."""


def supported(spec):
    """Do not add a new state requirement to an unrecognised launcher."""
    if not spec.supervised:
        return False
    from .application_generations import supports
    return supports(Path(spec.python).parent.parent)


def enrolled(spec):
    """An absent helper cannot erase saved intent; a present helper needs state.

    Creation of enrollment is a later owner. This reader writes nothing and is
    inert with selection off. A colliding task is not adopted or changed.
    """
    if not SELECTED or not supported(spec):
        return False
    try:
        with store(spec, writing=False) as pinned:
            value = json.loads(pinned.read_private(RECORD, limit=LIMIT), object_pairs_hook=_closed)
        if not isinstance(value, dict):
            return True  # Unreadable required state is not legacy permission.
        if value.get("registration") == spec.registration_id and value.get("enrolled") is True:
            return True
    except FileNotFoundError:
        pass
    except Exception:
        return True
    from .windows_service import _scheduler
    try:
        observed = _scheduler("query", spec.sid, name="AmplifierUnifiedRecovery-" + spec.sid)
        return observed["exists"]  # No mutation, even for a collision.
    except Exception:
        return True  # Unknown enrollment needs state; it cannot grant a start.


def validate(value, spec):
    fields = {"schema", "registration", "ownerSid", "enrolled", "intent", "stopped", "manual", "starts", "lastTime"}
    if (not isinstance(value, dict) or set(value) != fields or type(value["schema"]) is not int
            or value["schema"] != 1 or value["registration"] != spec.registration_id
            or value["ownerSid"] != spec.sid or not isinstance(value["intent"], str)
            or value["enrolled"] is not True
            or not re.fullmatch(r"[0-9a-f]{32}", value["intent"])
            or type(value["stopped"]) is not bool or type(value["manual"]) is not bool
            or value["stopped"] and value["manual"]
            or type(value["lastTime"]) is not int or not 0 <= value["lastTime"] < 2**53
            or not isinstance(value["starts"], list) or len(value["starts"]) > STARTS
            or any(type(n) is not int or not 0 <= n <= value["lastTime"] for n in value["starts"])
            or value["starts"] != sorted(value["starts"])):
        raise ValueError(UNREADABLE)
    return value


@contextmanager
def store(spec, *, writing=True, create=True):
    from .windows_files import address, directory
    root = address(spec.data_dir)
    with directory(root / "config/services", owned_root=root, create=writing and create) as pinned:
        if writing:
            from filelock import FileLock
            with FileLock(pinned.path / LOCK, timeout=5, mode=0o600):
                yield pinned
        else:
            yield pinned


def _closed(pairs):
    value = {}
    for key, item in pairs:
        if key in value:
            raise ValueError("The saved start choice has a repeated field.")
        value[key] = item
    return value


def read(pinned, spec):
    return validate(json.loads(pinned.read_private(RECORD, limit=LIMIT), object_pairs_hook=_closed), spec)


def write(pinned, spec, value):
    raw = json.dumps(validate(value, spec), sort_keys=True).encode("utf-8")
    if len(raw) > LIMIT:
        raise ValueError("The saved start choice is too large.")
    pinned.publish_private(RECORD, raw, replace=True)


def owner_choice(spec, *, stop, manual=True):
    """An explicit Start need not accept the old record's content."""
    if not enrolled(spec):
        return None
    with store(spec) as pinned:
        try:
            previous = read(pinned, spec)
        except Exception:
            previous = None
        now = int(time.time())
        value = {
            "schema": 1, "registration": spec.registration_id, "ownerSid": spec.sid,
            "enrolled": True,
            "intent": uuid.uuid4().hex, "stopped": stop,
            "manual": bool(manual and not stop), "starts": previous["starts"] if previous else [],
            "lastTime": max(now, previous["lastTime"] if previous else 0),
        }
        write(pinned, spec, value)
        return value["intent"]


def pause_reason(value, now):
    if value["stopped"]:
        return STOPPED
    if not value["manual"]:
        if now < value["lastTime"]:
            return UNREADABLE
        if len([at for at in value["starts"] if at > now - WINDOW]) >= STARTS:
            return BUDGET
    return None


def status(spec):
    """Read-only status. Recovery choice is not authenticated host health."""
    try:
        if not enrolled(spec):
            return None
        with store(spec, writing=False) as pinned:
            return pause_reason(read(pinned, spec), int(time.time()))
    except Exception:
        return UNREADABLE


def capture(spec):
    """Capture current choice, never turn maintenance into owner Start."""
    if not enrolled(spec):
        return None
    with store(spec, writing=False) as pinned:
        value = read(pinned, spec)
        return value["intent"] if not value["stopped"] else ""


def protocol(prefix):
    """Read a capability without importing code from another installation."""
    import ast
    from .windows_launcher_files import _site
    site, _ = _site(prefix)
    tree = ast.parse((site / "amplifier_web/windows_service_lifetime.py").read_text(encoding="utf-8"))
    return any(isinstance(n, ast.Assign) and any(isinstance(t, ast.Name)
        and t.id == "MAINTENANCE_PROTOCOL" for t in n.targets)
        and isinstance(n.value, ast.Constant) and n.value.value == MAINTENANCE_PROTOCOL for n in tree.body)


def hold_reason(spec, *, handoff=None, refresh=None):
    """Existing owners keep repair authority. A fresh launcher cannot replay it."""
    from .windows_app_recovery import read as app_recovery
    recovery = app_recovery(spec)
    if recovery and recovery["status"] in {"prepared", "restoring", "restored"}:
        # Only the same supervisor's exact handoff may finish its own restore.
        if (handoff is None or recovery["restart"] != handoff or recovery["status"] == "restoring"
                or recovery.get("ownerIntent") != capture(spec)):
            return "Amplifier is finishing an update."
    from .windows_launcher_refresh import unfinished, read_json, REQUEST, resume_current
    journal = unfinished(spec.data_dir)
    request = read_json(spec.data_dir, REQUEST)
    permitted = refresh is not None and resume_current(spec, refresh)
    if journal is not None and not permitted:
        return "Amplifier is finishing a launcher update."
    if request and request.get("status") == "open" and not permitted:
        return "Amplifier is finishing a launcher update."
    from .windows_files import address, directory
    from .windows_uninstall import JOURNAL
    root = address(Path(spec.data_dir).parent)
    try:
        with directory(root, owned_root=root, create=False) as pinned:
            pinned.read_private(JOURNAL, limit=256 * 1024)
    except FileNotFoundError:
        return None
    return "Amplifier is being removed."


def admit(spec, *, reserve=True, expected=None, handoff=None, refresh=None):
    """Read a paused tick without a lock write. Recheck under lock before reserve."""
    try:
        if not enrolled(spec):
            return None
        held = hold_reason(spec, **({"handoff": handoff, "refresh": refresh}
                                  if refresh is not None else {"handoff": handoff}))
        if held:
            raise Paused(held)
        with store(spec, writing=False) as pinned:
            value = read(pinned, spec)
            reason = pause_reason(value, int(time.time()))
            if reason:
                raise Paused(reason)
            if expected is not None and value["intent"] != expected:
                raise Paused(STOPPED)
            if not reserve:
                return value["intent"]
        with store(spec) as pinned:
            value, now = read(pinned, spec), int(time.time())
            reason = pause_reason(value, now)
            if reason:
                raise Paused(reason)
            if expected is not None and value["intent"] != expected:
                raise Paused(STOPPED)
            if value["manual"]:
                value = {**value, "manual": False}
            else:
                starts = [at for at in value["starts"] if at > now - WINDOW]
                value = {**value, "starts": [*starts, now], "lastTime": now}
            write(pinned, spec, value)
            return value["intent"]
    except Paused:
        raise
    except Exception as error:
        raise Paused(UNREADABLE) from error


def allowed(spec, intent, *, exact=False):
    """Only at launcher transitions, never in the host's quarter-second watch."""
    if intent is None:
        return True
    try:
        with store(spec, writing=False) as pinned:
            value = read(pinned, spec)
            return not value["stopped"] and (not exact or value["intent"] == intent)
    except Exception:
        return False
