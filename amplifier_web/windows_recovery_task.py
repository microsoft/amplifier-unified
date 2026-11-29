"""Independent scheduled request for the unchanged main task. Selection is off.

No tick installs a task, creates storage, clears Stop or launches an app child.
The main launch gate alone spends automatic start reservations.
"""
from __future__ import annotations

import base64
from contextlib import contextmanager, ExitStack
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path, PureWindowsPath
import re
import subprocess
import sys
import time
import uuid
import xml.etree.ElementTree as ET

from . import windows_service as service, windows_service_lifetime as lifetime

SOURCE = "amplifier-unified recovery v1"
CAPABILITY = ("windows_service.py", "windows_service_lifetime.py", "windows_recovery_task.py",
              "windows_launcher_refresh.py", "windows_uninstall.py", "windows_consumer.py")
UNAVAILABLE = "Automatic recovery is not available. Start Amplifier on this PC."


def task_name(sid):
    return "AmplifierUnifiedRecovery-" + service._sid(sid)


@dataclass(frozen=True)
class RecoverySpec:
    main: str
    revision: str
    generation: str
    python: str
    registered: str

    def __post_init__(self):
        main = service.TaskSpec.decode(self.main)
        if not main.supervised:
            raise ValueError("Recovery requires the supervised launcher.")
        if (not re.fullmatch("[a-f0-9]{40}", self.revision)
                or not re.fullmatch("[a-f0-9]{32}", self.generation)):
            raise ValueError("Invalid recovery generation.")
        service._path(self.python)
        if "%" in self.python or PureWindowsPath(self.python).name.lower() != "pythonw.exe":
            raise ValueError("Recovery requires windowless Python.")
        if (not re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d[+-]\d\d:\d\d", self.registered)
                or datetime.fromisoformat(self.registered).utcoffset() is None):
            raise ValueError("Invalid recovery boundary.")
        expected = PureWindowsPath(main.data_dir) / "updates"
        if expected not in PureWindowsPath(self.python).parents:
            raise ValueError("Recovery Python is outside this installation.")

    def encoded(self):
        return base64.b64encode(json.dumps(asdict(self), sort_keys=True).encode()).decode()

    @classmethod
    def decode(cls, value):
        if not isinstance(value, str) or len(value) > service.LIMIT:
            raise ValueError("Invalid recovery action.")
        return cls(**json.loads(base64.b64decode(value, validate=True)))


def task_xml(spec):
    main = service.TaskSpec.decode(spec.main)
    # Reuse the exact principal/settings policy, never its registration slot.
    root = ET.fromstring(service.task_xml(main))
    info = root.find(service._q("RegistrationInfo"))
    for name, text in (("Description", SOURCE + ":" + spec.encoded()),
                       ("URI", "\\" + task_name(main.sid)), ("Source", SOURCE)):
        info.find(service._q(name)).text = text
    triggers = root.find(service._q("Triggers"))
    triggers.clear()
    timer = ET.SubElement(triggers, service._q("TimeTrigger"))
    repeat = ET.SubElement(timer, service._q("Repetition"))
    ET.SubElement(repeat, service._q("Interval")).text = "PT5M"
    ET.SubElement(repeat, service._q("StopAtDurationEnd")).text = "false"
    ET.SubElement(timer, service._q("StartBoundary")).text = spec.registered
    ET.SubElement(timer, service._q("Enabled")).text = "true"
    settings = root.find(service._q("Settings"))
    settings.remove(settings.find(service._q("RestartOnFailure")))
    settings.find(service._q("ExecutionTimeLimit")).text = "PT1M"
    action = root.find(f"{service._q('Actions')}/{service._q('Exec')}")
    action.find(service._q("Command")).text = spec.python
    action.find(service._q("Arguments")).text = subprocess.list2cmdline(
        ["-I", "-B", "-m", "amplifier_web.windows_recovery_task", spec.encoded()])
    action.find(service._q("WorkingDirectory")).text = str(PureWindowsPath(spec.python).parent)
    return ET.tostring(root, encoding="unicode")


def owned(xml, main):
    if not isinstance(xml, str) or len(xml.encode()) > service.LIMIT or "<!" in xml:
        raise ValueError("Invalid recovery definition.")
    root = ET.fromstring(xml)
    info = root.find(service._q("RegistrationInfo"))
    description = info.findtext(service._q("Description"), "")
    if not description.startswith(SOURCE + ":"):
        raise ValueError("The recovery task belongs to another program.")
    spec = RecoverySpec.decode(description[len(SOURCE) + 1:])
    if spec.main != main.encoded():
        raise ValueError("The recovery task belongs to another installation.")
    for date in list(info.findall(service._q("Date"))):
        info.remove(date)
    service._scheduler_defaults(root, main.sid)
    for path, name, text in (
        ("Triggers/TimeTrigger", "Enabled", "true"),
        ("Triggers/TimeTrigger/Repetition", "StopAtDurationEnd", "false"),
    ):
        node = root.find("/".join(service._q(part) for part in path.split("/")))
        if node is not None and node.find(service._q(name)) is None:
            ET.SubElement(node, service._q(name)).text = text
    if service._tree(root) != service._tree(ET.fromstring(task_xml(spec))):
        raise ValueError("The recovery definition was changed.")
    return spec


def query(main):
    value = service._scheduler("query", main.sid, name=task_name(main.sid))
    return value, owned(value["xml"], main) if value["exists"] else None


def capable(main, app_prefix):
    """Compare actual installed control code, not a claimed version number."""
    from .windows_launcher_files import _site
    stable, _ = _site(Path(main.python).parent.parent)
    app, _ = _site(app_prefix)
    for name in CAPABILITY:
        left, right = stable / "amplifier_web" / name, app / "amplifier_web" / name
        if not left.is_file() or left.read_bytes() != right.read_bytes():
            return False
    return True


def binding(spec, *, executing=False):
    from .application_generations import active
    from .windows_app_recovery import read as recovery
    main = service.TaskSpec.decode(spec.main)
    target = active(main.data_dir)
    if not target or (target["revision"], target["generation"]) != (spec.revision, spec.generation):
        return None
    python = Path(target["prefix"]) / "Scripts/pythonw.exe"
    if PureWindowsPath(str(python)) != PureWindowsPath(spec.python) or not python.is_file():
        return None
    if executing and not Path(sys.executable).samefile(python):
        return None
    accepted = recovery(main) or {}
    if (accepted.get("status") != "acknowledged"
            or any(accepted.get("restart", {}).get("target", {}).get(k) != getattr(spec, k)
                   for k in ("revision", "generation"))
            or not capable(main, target["prefix"])):
        return None
    return target


def live_host(main):
    """Starting/listening/stopping all suppress another start. No health claim."""
    from .windows_task_runtime import observe
    return observe(main) is not None


def tick(spec):
    """Read-only when healthy. All failed/unknown observations return silently."""
    if not lifetime.SELECTED:
        return "off"
    main = service.TaskSpec.decode(spec.main)
    try:
        if live_host(main):
            return "running"  # No PowerShell, generation import, child or write.
        if not binding(spec, executing=True):
            return "unavailable"
        helper, installed = query(main)
        if installed != spec:
            return "unavailable"
        intent = lifetime.admit(main, reserve=False)
        if intent is None:
            return "unavailable"
        value, current = service._read(main.data_dir)
        if current != main or value.get("state") != 3 or value.get("instances") != 0:
            return "no-request"
        if not lifetime.allowed(main, intent, exact=True) or lifetime.hold_reason(main):
            return "held"
        service._scheduler("start", main.sid, previous=value["xml"])
        return "requested"  # Main entry rechecks and owns the reservation.
    except lifetime.Paused:
        return "paused"
    except Exception:
        return "unavailable"


def ensure(main, spec):
    """One reconciled enrollment/retarget. Unknown outcomes are never replayed."""
    value, previous = query(main)
    if previous == spec:
        return
    if previous is not None and value["instances"] != 0:
        raise ValueError("Recovery is still running. Its task was not replaced.")
    service._scheduler("replace" if previous else "create", main.sid, previous=value.get("xml"),
                       xml=task_xml(spec), name=task_name(main.sid))
    _, actual = query(main)
    if actual != spec:
        raise ValueError("Recovery registration could not be confirmed.")


def enroll(home):
    """After an acknowledged accepted host start. Failure never fails the host."""
    if not lifetime.SELECTED or os.name != "nt":
        return "off"
    try:
        from .application_generations import active
        from .windows_task_runtime import read
        main = service.update_owner(home)
        if main is None or not capable(main, sys.prefix):
            return "unavailable"
        if lifetime.hold_reason(main):
            return "unavailable"  # A copied launcher is not a settled refresh.
        run = read(main)
        if not run or run["pid"] != os.getpid() or run["phase"] != "listening":
            return "unavailable"
        target = active(home)
        if not target:
            return "unavailable"
        value, previous = query(main)  # Collision refusal precedes new state.
        spec = RecoverySpec(main.encoded(), target["revision"], target["generation"],
                            str(Path(target["prefix"]) / "Scripts/pythonw.exe"),
                            previous.registered if previous else
                            (datetime.now(timezone.utc) + timedelta(minutes=5)).isoformat(timespec="seconds"))
        if not binding(spec):
            return "unavailable"
        with lifetime.store(main, create=False) as pinned:
            # Uninstall may have completed after the acceptance checks above
            # while this operation waited for the same choice lock.
            current, current_main = service._read(home)
            current_run = read(main)
            if (current_main != main or current.get("state") != 4 or current.get("instances") != 1
                    or not current_run or current_run["pid"] != os.getpid()
                    or current_run["phase"] != "listening" or lifetime.hold_reason(main)):
                return "unavailable"
            initialize = False
            try:
                choice = lifetime.read(pinned, main)
            except FileNotFoundError:
                if previous is not None:
                    return "unavailable"  # Losing state cannot clear Stop.
                now = int(time.time())
                choice = {"schema": 1, "registration": main.registration_id, "ownerSid": main.sid,
                          "enrolled": True, "intent": uuid.uuid4().hex, "stopped": False,
                          "manual": False, "starts": [], "lastTime": now}
                initialize = True
            if choice["stopped"]:
                return "stopped"
            ensure(main, spec)
            if initialize:
                lifetime.write(pinned, main, choice)
        return "available"
    except Exception:
        return "unavailable"


async def consider(manager):
    if not lifetime.SELECTED or os.name != "nt" or getattr(manager, "_recovery_enrolled", False):
        return
    import asyncio
    result = await asyncio.to_thread(enroll, manager.home)
    manager._recovery_enrolled = result in {"available", "stopped"}
    manager.service.state["updates"]["recoveryStatus"] = result


def remove(main):
    value, spec = query(main)
    if spec is not None:
        result = service._scheduler("retire", main.sid, previous=value["xml"], name=task_name(main.sid))
        if result["exists"] or query(main)[1] is not None:
            raise ValueError("The recovery task could not be removed.")


def _removal_main(home, main):
    """Also reconcile our orphan helper after an earlier main-task removal."""
    if main is not None:
        return main
    sid = service._owner()
    value = service._scheduler("query", sid, name=task_name(sid))
    if not value["exists"]:
        return None
    root = ET.fromstring(value["xml"])
    description = root.findtext(f"{service._q('RegistrationInfo')}/{service._q('Description')}", "")
    if not description.startswith(SOURCE + ":"):
        raise ValueError("The recovery task belongs to another program.")
    candidate = service.TaskSpec.decode(RecoverySpec.decode(description[len(SOURCE) + 1:]).main)
    if (candidate.sid != sid
            or PureWindowsPath(candidate.data_dir) != PureWindowsPath(str(home))):
        raise ValueError("The recovery task belongs to another installation.")
    owned(value["xml"], candidate)  # Complete definition, not description alone.
    return candidate


@contextmanager
def uninstalling(home, main):
    """Suppress and retire recovery before main Stop/removal. Never force exit.

    The choice lock also serializes enrollment and explicit Start. A tick
    already past its last check can only request the now-stopped main gate.
    Keep the private Stop on a failed normal shutdown; preserve native entries.
    """
    if not lifetime.SELECTED:
        yield
        return
    actual = _removal_main(home, main)
    if actual is None:
        yield
        return
    value, helper = query(actual)  # Reject a collision before any choice change.
    if helper is None and not lifetime.enrolled(actual):
        yield
        return
    with ExitStack() as stack:
        try:
            pinned = stack.enter_context(lifetime.store(actual, create=False))
        except FileNotFoundError:
            if main is not None or service._read(home)[1] is not None:
                raise
            # An earlier delete already removed data and main. No state is
            # recreated just to remove our exact orphan registration.
            remove(actual)
            yield
            return
        try:
            previous = lifetime.read(pinned, actual)
        except Exception:
            previous = None
        now = int(time.time())
        lifetime.write(pinned, actual, {
            "schema": 1, "registration": actual.registration_id, "ownerSid": actual.sid,
            "enrolled": True, "intent": uuid.uuid4().hex, "stopped": True, "manual": False,
            "starts": previous["starts"] if previous else [],
            "lastTime": max(now, previous["lastTime"] if previous else 0),
        })
        remove(actual)
        yield


if __name__ == "__main__":
    if len(sys.argv) != 2:
        raise SystemExit(0)
    try:
        tick(RecoverySpec.decode(sys.argv[1]))
    except Exception:
        pass  # No dialog, exception text, failure rewrite or automatic repair.