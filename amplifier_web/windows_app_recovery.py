"""Exact old-install recovery for the owned Windows launcher.

The launcher never edits application state or invents a restart acknowledgement.
It can restore one unchanged promotion after the failed app has exited. Only a
healthy old host, through the canonical readiness owner, may reopen admission.
"""
from __future__ import annotations

import copy
import json
import os
from pathlib import Path
import sys
import time

FILE = "task-app-recovery.json"
LIMIT = 256 * 1024
FIELDS = {"schema", "registration", "restart", "promoted", "previous", "bootstrap",
          "installation", "identity", "graph", "extras", "artifact", "status"}


def pointer(value):
    return {key: copy.deepcopy(item) for key, item in value.items()
            if key not in {"folder", "prefix"}} if value is not None else None


def _validate(value, spec):
    from .app_component_graph import validate_graph
    from .app_updates import validated_extras
    from .windows_task_runtime import restart_record
    if (not isinstance(value, dict) or set(value) != FIELDS
            or type(value["schema"]) is not int or value["schema"] != 1
            or value["registration"] != spec.registration_id
            or not isinstance(value["status"], str)
            or value["status"] not in {"prepared", "restoring", "restored", "acknowledged"}
            or not isinstance(value["identity"], dict)
            or set(value["identity"]) != {"version", "revision", "instanceId"}
            or not isinstance(value["bootstrap"], dict)
            or set(value["bootstrap"]) != {"prefix", "digest"}
            or not isinstance(value["installation"], dict)
            or set(value["installation"]) != {"prefix", "digest"}):
        raise ValueError("Invalid Windows application recovery receipt.")
    restart_record(value["restart"], spec.registration_id)
    graph = validate_graph(value["graph"])
    from .update_readiness import valid_target
    import re
    identity = value["identity"]
    if (not valid_target({**identity, "attemptId": value["restart"]["target"]["attemptId"]})
            or not isinstance(identity["instanceId"], str) or not identity["instanceId"]
            or any(not isinstance(item["prefix"], str) or not item["prefix"]
                   or not isinstance(item["digest"], str) or not re.fullmatch("[a-f0-9]{64}", item["digest"])
                   for item in (value["bootstrap"], value["installation"]))
            or len([row for row in graph if row["name"] == "amplifier-unified"
                    and all(row.get(key) == identity[key] for key in ("version", "revision"))]) != 1):
        raise ValueError("Invalid old application recovery identity.")
    validated_extras(value["extras"])
    return copy.deepcopy(value)


def _write(spec, value):
    from .windows_files import address, directory
    value = _validate(value, spec)
    raw = json.dumps(value).encode()
    if len(raw) > LIMIT:
        raise ValueError("Windows application recovery receipt is too large.")
    home = address(spec.data_dir)
    with directory(home / "config/services", owned_root=home, create=False) as owned:
        owned.publish_private(FILE, raw, replace=True)
    return value


def read(spec):
    from .windows_files import address, directory
    home = address(spec.data_dir)
    try:
        with directory(home / "config/services", owned_root=home, create=False) as owned:
            raw = owned.read_private(FILE, limit=LIMIT)
    except FileNotFoundError:
        return None
    value = json.loads(raw)
    if isinstance(value, dict) and value.get("registration") != spec.registration_id:
        # A new registration never inherits rollback authority.
        return None
    return _validate(value, spec)


def prepare(spec, restart, recovery):
    from .application_generations import active, bootstrap_identity
    from .windows_task_runtime import validate
    validate(restart["run"], spec.registration_id)
    from .windows_consumer_payload import bootstrap as task_bootstrap
    bootstrap = task_bootstrap(spec.python, spec.data_dir)
    promoted = active(spec.data_dir)
    previous = pointer(recovery["pointer"]) if recovery is not None else None
    immediate_previous = {k: v for k, v in previous.items() if k != "previous"} if previous else None
    if (recovery is None or not promoted
            or any(promoted.get(key) != restart["target"][key] for key in ("revision", "generation"))
            or bootstrap_identity(bootstrap) != recovery["bootstrap"]
            or promoted["bootstrap"] != recovery["bootstrap"]
            or promoted.get("previous") != immediate_previous):
        raise ValueError("The old application recovery binding changed.")
    return _write(spec, {"schema": 1, "registration": spec.registration_id,
        "restart": restart, "promoted": pointer(promoted), "previous": pointer(recovery["pointer"]),
        **{key: recovery[key] for key in ("bootstrap", "installation", "identity", "graph", "extras", "artifact")},
        "status": "prepared"})


def _target(home, value):
    from .application_generations import directory
    if value is None:
        return None
    folder = directory(home, value["revision"], value["generation"])
    return {**value, "folder": folder,
            "prefix": folder / ("payload/python" if value.get("consumerBundle") else "tools/amplifier-unified")}


def restore(spec, restart, *, recheck=None, post_recheck=None, resume=False):
    """Restore the saved selection only after its owned hosts have exited."""
    from . import app_component_graph as components, application_generations as generations
    import subprocess
    value = read(spec)
    if (not value or value["restart"] != restart
            or value["status"] not in ({"prepared", "restoring"} if resume else {"prepared"})):
        raise ValueError("No exact unused Windows recovery binding exists.")
    from .windows_consumer_payload import bootstrap as task_bootstrap, prefix as payload_prefix
    bootstrap = task_bootstrap(spec.python, spec.data_dir)
    promoted = generations.active(spec.data_dir)
    restored = value["status"] == "restoring" and pointer(promoted) == value["previous"]
    if ((not restored and pointer(promoted) != value["promoted"])
            or generations.bootstrap_identity(bootstrap) != value["bootstrap"]):
        raise ValueError("Application launch target changed before recovery.")
    previous = _target(spec.data_dir, value["previous"])
    prefix = previous["prefix"] if previous else bootstrap
    if generations.bootstrap_identity(prefix) != value["installation"]:
        raise ValueError("The previous installation changed; no rollback was attempted.")
    if previous:
        generations.verify_candidate(previous)
    # Verify the actual old graph, including archive provenance, before selection.
    packaged = None
    if previous and previous.get("consumerBundle"):
        from .consumer_updates import selected_runtime
        packaged = selected_runtime(previous["folder"], json.loads((previous["folder"] / "validated.json").read_text()))
    elif previous is None and bootstrap == payload_prefix(bootstrap.parent.parent):
        from .windows_consumer_payload import runtime
        from .windows_consumer_paths import from_home
        root = from_home(spec.data_dir)
        if bootstrap != payload_prefix(root):
            raise ValueError('The previous payload belongs to another installation.')
        packaged = runtime(root)
    python = packaged.python if packaged else prefix / "Scripts/python.exe"
    result = subprocess.run([str(python), "-B", "-I", "-c", components.GRAPH_PROBE],
                            capture_output=True, text=True, timeout=30, check=False,
                            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    if result.returncode == 0 and packaged:
        from .consumer_updates import component_graph
        graph = component_graph(json.loads(result.stdout), packaged)
    else:
        graph = components.normalized(json.loads(result.stdout),
            **({"artifact": value["artifact"]} if value["artifact"] is not None else {})) if result.returncode == 0 else None
    if graph != value["graph"]:
        raise ValueError("The previous application graph changed; no rollback was attempted.")
    if recheck is not None:
        recheck()
    if read(spec) != value:
        raise ValueError("The application recovery record changed during qualification.")
    if value["status"] == "prepared":
        value = _write(spec, {**value, "status": "restoring"})
    if not restored:
        if recheck is not None:
            recheck()
        generations.restore(spec.data_dir, promoted, previous, bootstrap, expected_bootstrap=value["bootstrap"])
    if (pointer(generations.active(spec.data_dir)) != value["previous"]
            or generations.bootstrap_identity(bootstrap) != value["bootstrap"]):
        raise ValueError("The restored application binding changed before recovery completed.")
    if post_recheck is not None:
        post_recheck()
    elif recheck is not None:
        recheck()
    _write(spec, {**value, "status": "restored"})


def recover_stopped(spec, task_xml, *, before_effect=None, after_restore=None):
    """Explicit Setup recovery after the owned supervisor and hosts have ended.

    The caller holds the existing installation and launcher-refresh exclusions.
    No start, Stop, receipt deletion or retry of the failed application occurs.
    """
    from . import windows_service as service, windows_task_runtime as runtime
    value = read(spec)
    if not value or value["status"] not in {"prepared", "restoring"}:
        raise ValueError("No unfinished application handoff belongs to this repair.")
    current = runtime.read(spec)
    restart = runtime.read_restart(spec)
    if restart != value["restart"]:
        raise ValueError("The saved application restart changed before recovery.")
    target = _target(spec.data_dir, value["promoted"])
    expected_image = target["prefix"] / ("pythonw.exe" if target.get("consumerBundle") else "Scripts/pythonw.exe")
    from pathlib import PureWindowsPath
    if current is not None and not runtime.matches(current, restart["run"]) and (
            PureWindowsPath(current["image"]) != PureWindowsPath(expected_image)):
        raise ValueError("Another host run must be reconciled before this repair.")

    def stopped_core():
        observed, installed = service._read(spec.data_dir)
        # This exact supervised task owns a lifetime Job, including children
        # that exited before publishing identity. Its task must also be ended.
        if (not spec.supervised or installed != spec or observed.get("xml") != task_xml
                or observed.get("state") != 3 or observed.get("instances") != 0
                or runtime.read(spec) != current or runtime.read_restart(spec) != restart):
            raise ValueError("The original background task is not confirmed stopped.")
        for run in (restart["run"], current):
            if run is not None:
                with runtime.process(run["pid"]) as actual:
                    if runtime.matches(run, actual) and not actual["exited"]():
                        raise ValueError("An original application host is still running.")

    def stopped():
        if before_effect is not None:
            before_effect()
        stopped_core()

    def post_stopped():
        if after_restore is not None:
            after_restore()
        elif before_effect is not None:
            before_effect()
        stopped_core()

    stopped()
    restore(spec, restart, recheck=stopped, post_recheck=post_stopped, resume=True)
    return {"recovered": True, "started": False, "ready": False, "stopPreserved": True}


def _read_private_or_none(services, name, *, limit):
    try:
        return services.read_private(name, limit=limit)
    except FileNotFoundError:
        return None


def _parse_owned_recovery(raw, spec):
    if raw is None:
        return None
    value = json.loads(raw)
    if isinstance(value, dict) and value.get("registration") != spec.registration_id:
        return None
    return _validate(value, spec)


def _parse_owned_restart(raw, spec):
    from .windows_task_runtime import restart_record
    if raw is None:
        return None
    value = json.loads(raw)
    registration = (
        (value.get("run") or {}).get("registration")
        if isinstance(value, dict) and isinstance(value.get("run"), dict)
        else None
    )
    result = restart_record(value, registration)
    return result if registration == spec.registration_id else None


def reconcile_stopped(spec, task_xml, *, references=None, before_effect=None, on_restored=None):
    """Reconcile stale recovery/restart artifacts on a confirmed stopped task.

    Prefers exact `recover_stopped()` when the saved recovery binding is still
    intact. Only if the binding fails BEFORE any mutation (neither the receipt
    nor the active application pointer changed) AND the owned task, every
    recorded host PID, and any supplied process references are confirmed dead
    does explicit Repair remove the digest-verified stale artifacts.
    Foreign-registration records are never touched; malformed records belonging
    to this registration fail closed.
    """
    from contextlib import ExitStack
    import hashlib
    from . import (
        application_generations as generations,
        application_retention,
        windows_files as files,
        windows_service as service,
        windows_task_runtime as runtime,
    )

    home = files.address(spec.data_dir)
    with ExitStack() as pins:
        try:
            services = pins.enter_context(
                files.directory(home / "config/services", owned_root=home, create=False)
            )
        except FileNotFoundError:
            return {"reconciled": False, "restored": False, "removed": [], "pointerSha256": None}

        raw_recovery = _read_private_or_none(services, FILE, limit=LIMIT)
        raw_restart = _read_private_or_none(services, runtime.RESTART, limit=runtime.LIMIT)
        value = _parse_owned_recovery(raw_recovery, spec)
        restart = _parse_owned_restart(raw_restart, spec)
        stale_recovery = value is not None and value["status"] in {"prepared", "restoring"}
        stale_restart = restart is not None
        if not stale_recovery and not stale_restart:
            return {"reconciled": False, "restored": False, "removed": [], "pointerSha256": None}

        current = runtime.read(spec)
        observed_runs = [
            run
            for run in (
                value["restart"]["run"] if stale_recovery else None,
                restart["run"] if stale_restart else None,
                current,
            )
            if run is not None
        ]

        def stopped(*, expected_recovery=raw_recovery, expected_restart=raw_restart,
                    check_references=True, run_before_effect=False):
            # Run slower process scan and caller admission BEFORE the final
            # live task/runtime/receipt/PID checks so a task started during
            # either scan or caller admission can never slip past deletion.
            if check_references and references and application_retention.process_references(references):
                raise ValueError("The installation or earlier setup is still in use. Keep its files until it has stopped.")
            if run_before_effect and before_effect is not None:
                before_effect()
            observed, installed = service._read(spec.data_dir)
            if (not spec.supervised or installed != spec or observed.get("xml") != task_xml
                    or observed.get("state") != 3 or observed.get("instances") != 0
                    or runtime.read(spec) != current):
                raise ValueError("The original background task is not confirmed stopped.")
            if _read_private_or_none(services, FILE, limit=LIMIT) != expected_recovery:
                raise ValueError("The saved application recovery record changed before reconciliation.")
            if _read_private_or_none(services, runtime.RESTART, limit=runtime.LIMIT) != expected_restart:
                raise ValueError("The saved application restart changed before reconciliation.")
            for run in observed_runs:
                with runtime.process(run["pid"]) as actual:
                    if runtime.matches(run, actual) and not actual["exited"]():
                        raise ValueError("An original application host is still running.")

        def verified_restored_pointer(expected_previous):
            after_bytes = generations.binding_bytes(spec.data_dir)
            if expected_previous is None:
                if after_bytes is not None or generations.active(spec.data_dir) is not None:
                    raise ValueError("The restored application binding changed after recovery.")
                return None, None
            if after_bytes is None:
                raise ValueError("The restored application binding is missing after recovery.")
            try:
                parsed_pointer = json.loads(after_bytes)
            except ValueError as error:
                raise ValueError("The restored application binding is invalid after recovery.") from error
            if (pointer(parsed_pointer) != expected_previous
                    or pointer(generations.active(spec.data_dir)) != expected_previous):
                raise ValueError("The restored application binding changed after recovery.")
            return after_bytes, hashlib.sha256(after_bytes).hexdigest()

        stopped(run_before_effect=True)
        if stale_recovery:
            before_pointer = generations.binding_bytes(spec.data_dir)
            rebound_after_restore = {"done": False}

            def after_restore():
                _, sha = verified_restored_pointer(value["previous"])
                if on_restored is not None and not rebound_after_restore["done"]:
                    on_restored(sha)
                    rebound_after_restore["done"] = True
                if before_effect is not None:
                    before_effect()

            try:
                if before_effect is not None or on_restored is not None:
                    recover_stopped(spec, task_xml, before_effect=before_effect, after_restore=after_restore)
                else:
                    recover_stopped(spec, task_xml)
            except ValueError:
                # Never treat a restore that entered its mutation phase (receipt
                # status or active pointer changed) as stale state to delete.
                if (_read_private_or_none(services, FILE, limit=LIMIT) != raw_recovery
                        or generations.binding_bytes(spec.data_dir) != before_pointer):
                    raise
                stopped(expected_recovery=raw_recovery, expected_restart=raw_restart, run_before_effect=True)
            else:
                raw_restored = _read_private_or_none(services, FILE, limit=LIMIT)
                restored_value = _parse_owned_recovery(raw_restored, spec)
                if restored_value != {**value, "status": "restored"}:
                    raise ValueError("The restored application recovery record changed.")
                after_pointer, pointer_sha256 = verified_restored_pointer(value["previous"])
                if on_restored is not None and not rebound_after_restore["done"]:
                    on_restored(pointer_sha256)
                removed = []
                if stale_restart:
                    delete_restart = pins.enter_context(
                        services.removal_private(runtime.RESTART, hashlib.sha256(raw_restart).hexdigest())
                    )
                    stopped(expected_recovery=raw_restored, expected_restart=raw_restart, run_before_effect=True)
                    if generations.binding_bytes(spec.data_dir) != after_pointer:
                        raise ValueError("The restored application binding changed before reconciliation finished.")
                    delete_restart()
                    removed.append(runtime.RESTART)
                return {
                    "reconciled": True, "restored": True,
                    "removed": removed, "pointerSha256": pointer_sha256,
                }

        delete_recovery = (
            pins.enter_context(
                services.removal_private(FILE, hashlib.sha256(raw_recovery).hexdigest())
            )
            if stale_recovery
            else None
        )
        delete_restart = (
            pins.enter_context(
                services.removal_private(runtime.RESTART, hashlib.sha256(raw_restart).hexdigest())
            )
            if stale_restart
            else None
        )
        removed = []
        expected_recovery = raw_recovery
        if delete_recovery is not None:
            stopped(expected_recovery=expected_recovery, expected_restart=raw_restart, run_before_effect=True)
            delete_recovery()
            removed.append(FILE)
            expected_recovery = None
        if delete_restart is not None:
            stopped(expected_recovery=expected_recovery, expected_restart=raw_restart, run_before_effect=True)
            delete_restart()
            removed.append(runtime.RESTART)
        return {"reconciled": True, "restored": False, "removed": removed, "pointerSha256": None}


def acknowledge(spec, target):
    """Retire rollback authority only for the authenticated exact new host."""
    value = read(spec)
    if (value and value["status"] in {"prepared", "acknowledged"}
            and all(target.get(key) == value["restart"]["target"][key]
                    for key in ("revision", "generation", "attemptId"))):
        _write(spec, {**value, "status": "acknowledged"})
        return True
    return False


def automatic_retry_held(state):
    """A changed published revision or explicit install can try again."""
    result = state.get("applicationRecovery") or {}
    failed = result.get("failedTarget") or {}
    application = state.get("application") or {}
    return (result.get("phase") == "restart-rollback"
            and isinstance(failed.get("revision"), str)
            and application.get("revision") == failed["revision"])


async def confirm(manager, health):
    """Prove an old serving host after rollback, never credit the failed update."""
    import asyncio
    from . import app_component_graph as components, app_updates, application_generations as generations
    from . import consumer_updates, windows_service, windows_task_runtime
    from .auth import data_identity
    from .update_readiness import _observed_artifact
    # The owner question starts a PowerShell process that asks the Task
    # Scheduler: seconds on some PCs. In a thread, so that the host answers
    # meanwhile. Every value below is read after it.
    spec = await asyncio.to_thread(windows_service.update_owner, manager.home)
    if spec is None:
        return False
    value = read(spec)
    state = manager.service.state["updates"]
    pending = copy.deepcopy(state.get("pendingRestart"))
    if (not value or value["status"] != "restored" or not pending
            or state.get("phase") != "activating" or state.get("pendingReplacement") is not None
            or pending.get("sourceInstanceId") != value["identity"]["instanceId"]
            or any(pending.get(key) != value["restart"]["target"][key] for key in ("revision", "generation", "attemptId"))
            or any(manager.running_identity.get(key) != value["identity"][key] for key in ("version", "revision"))
            or manager.running_identity["instanceId"] == value["identity"]["instanceId"]
            or pointer(generations.active(manager.home)) != value["previous"]
            or generations.bootstrap_identity(sys.prefix) != value["installation"]
            or not isinstance(health, dict) or health.get("ok") is not True
            or health.get("app") != "amplifier-unified" or health.get("dataIdentity") != data_identity(manager.home)
            or any(health.get(key) != manager.running_identity[key] for key in ("version", "revision", "instanceId"))):
        return False
    run = windows_task_runtime.observe(spec)
    if (not run or run["pid"] != os.getpid() or run["phase"] != "listening"
            or run["run"] == value["restart"]["run"]["run"]):
        return False
    packaged = await asyncio.to_thread(consumer_updates.running_runtime, manager.home)
    if packaged is not None:
        graph = await consumer_updates.read_graph(app_updates.process, packaged)
    else:
        graph = await components.read_graph(app_updates.process, sys.executable,
            **({"artifact": value["artifact"]} if value["artifact"] is not None else {}))
    if graph != value["graph"] or app_updates.installed_extras() != value["extras"]:
        return False
    proof = {"app": next(row for row in graph if row["name"] == "amplifier-unified"),
             "extras": value["extras"], "dependencyDigest": components.digest(
                 [row for row in graph if row["name"] != "amplifier-unified"])}
    if value["artifact"] is not None:
        proof["artifact"] = value["artifact"]
    async with manager.lock:
        async with manager.service.lock:
            if (state.get("pendingRestart") != pending or read(spec) != value
                    or windows_task_runtime.observe(spec) != run
                    or pointer(generations.active(manager.home)) != value["previous"]
                    or generations.bootstrap_identity(sys.prefix) != value["installation"]):
                return False
            observed = _observed_artifact(manager, proof, value["installation"]) if value["artifact"] is not None else None
            if value["artifact"] is not None and observed is None:
                return False
            before = copy.deepcopy(state)
            state.update(phase="error", pendingRestart=None, pendingReplacement=None, pendingApp=None,
                appAvailable=True, error="The new application could not start. The verified previous application was restored.",
                detail="Your previous application is usable. The failed update and its evidence were retained; it will not be retried automatically.")
            state["applicationRecovery"] = {**manager.running_identity, "phase": "restart-rollback",
                "failedTarget": value["restart"]["target"], "verifiedAt": time.time(),
                "qualification": proof, "installation": value["installation"]}
            # Stop the failed whole-install continuation, without changing the
            # user's update preference or pretending the requested update ran.
            if state.get("sequence"):
                state["sequence"] = {**state["sequence"], "install": False}
                state["sequence"].pop("nextStage", None)
            try:
                manager.service._publish_changes(globals={"updates"})
            except BaseException:
                state.clear()
                state.update(before)
                raise
            manager._running_artifact = observed
    manager.diagnostics.record("replacement-recovery", "succeeded",
        observedVersion=manager.running_identity["version"], observedRevision=manager.running_identity["revision"])
    manager.wakeup.set()
    return True
