"""Public Pause/Resume over the current conversation and native execution owner.

The existing command receipt records admission before transport. An ambiguous
request is observed, never repeated; runtime events alone project turn state.
"""
from __future__ import annotations

import copy
import json
import uuid

from .errors import AppError
from .execution_working_set import current as current_execution


def _source(session):
    from .conversation_participants import native_execution_id
    return {"sessionId": session["id"], "workspace": session.get("workspace"),
            "nativeIdentity": native_execution_id(session) or session["id"],
            "workingDirectory": session.get("workingDirectory") or session.get("workspace"),
            "executionRevision": session.get("executionRevision", 0)}


def _turn(session):
    tree = current_execution(session)
    return next((row for row in tree.get("turns", ()) if row.get("id") == tree.get("currentTurnId")), {})


def _authority(service, action, session, origin, caller):
    from .participant_capabilities import capabilities_for
    if not capabilities_for(session).native_runtime or session.get("sessionKind", "root") != "root":
        raise AppError("Pause and Resume belong to this app's root conversations.", 409)
    if session.get("ownership", {}).get("status") in {"blocked", "yielding", "yielded", "yield-failed", "taking-over"}:
        raise AppError("This conversation is controlled elsewhere. Request ownership before continuing.", 409)
    if session.get("historyReadOnlyReason") or session.get("historyError"):
        raise AppError("This conversation's saved ownership cannot be verified.", 409)
    if origin == "acp":
        if caller != session["id"]:
            raise AppError("ACP continuation controls must target the bound conversation.", 403)
        return
    if origin not in {"ui", "user"}:
        source = session
        if caller != session["id"]:
            source = service.collaboration.source({}, origin, caller, hydrate=False)
            from .peer_recovery import authority
            if action != "conversation.resume" or not authority(service, source, session):
                raise AppError("Pause must target the calling conversation. Resuming another "
                               "conversation requires Full access for both, and another manager's "
                               "commissioned worker is resumed by its owner.", 403)
        else:
            service.collaboration.source({}, origin, caller, hydrate=False)
        service.collaboration.active_binding(source)


def _same_execution(session, target, boundary):
    from .conversation_participants import native_participant_status
    turn, active = _turn(session), session.get("collaborationGeneration") or {}
    if (_source(session) != target
            or session.get("interruptionRevision", 0) != boundary["interruptionRevision"]
            or native_participant_status(session) in {"stopped", "stopping"}):
        return False
    if boundary.get("boundaryKind") == "between-turns":
        # The parent finished normally; only the retained native work continues.
        marker = session.get("executionSuspension") or {}
        return (marker.get("epoch") == boundary["epoch"] and marker.get("generationId") is None
                and turn.get("id") == boundary["turnId"]
                and (not turn or bool(turn.get("endedAt"))
                     or active.get("terminal") is True and turn.get("generationId") == active.get("id"))
                and (not active or active.get("terminal") is True))
    return (turn.get("id") == boundary["turnId"] and not turn.get("endedAt")
        and turn.get("generationId") == boundary["generationId"]
        and active.get("id") == boundary["generationId"] and not active.get("terminal")
        and active.get("interruptionRevision", 0) == boundary["interruptionRevision"])


def _between_pause(service, session):
    from .execution_suspension import between_turns, digest, read
    record = read(service.data_dir, _source(session)["nativeIdentity"])
    if (not record or record.get("kind", "root") != "root"
            or not between_turns(record.get("envelope"))
            or not (record["children"] or record["envelope"].get("jobs"))):
        raise ValueError("No retained delegated continuation")
    # Native claim changes disposition, not these original execution inputs.
    # Keep only their digest in the existing public command receipt.
    identity = digest({key: record[key] for key in (
        "sessionId", "epoch", "interruptionRevision", "runtime", "envelope", "children")})
    return record, identity


def _observe(service, receipt):
    """Project only proved facts for this already-admitted command."""
    result = receipt["result"]
    if result.get("completed") or result.get("state") == "superseded":
        return receipt
    observed = {**result, "state": "unknown", "completed": False}
    try:
        session = service._session(result["sessionId"], hydrate=False)
        if not _same_execution(session, receipt["target"], result):
            return {**receipt, "result": {**observed, "state": "superseded"}}
        runtime = service.runtime
        if runtime is None:
            return {**receipt, "result": observed}
        native = runtime.execution_status(session)
        if (runtime is not service.runtime or not _same_execution(session, receipt["target"], result)
                or native.get("epoch") != result["epoch"]
                or native.get("generationId") != result["generationId"]
                or native.get("interruptionRevision") != result["interruptionRevision"]):
            return {**receipt, "result": observed}
        if result.get("boundaryKind") == "between-turns":
            record, identity = _between_pause(service, session)
            if (identity != result["pauseDigest"] or record["state"] != native.get("state")
                    or record["revision"] != native.get("revision")
                    or record["revision"] != result["pauseRevision"] + (record["state"] == "claimed")):
                return {**receipt, "result": observed}
        marker = session.get("executionSuspension") or {}
        same_marker = (marker.get("epoch") == result["epoch"]
                       and marker.get("generationId") == result["generationId"]
                       and marker.get("interruptionRevision") == result["interruptionRevision"])
        if receipt["commandAction"] == "conversation.pause":
            if native.get("state") == "paused" and same_marker and marker.get("state") == "paused":
                observed.update(state="paused", completed=True)
            elif native.get("state") in {"requested", "checkpointed"}:
                observed["state"] = "pausing"
        elif native.get("state") == "claimed" and same_marker and marker.get("state") == "working":
            observed.update(state="working", completed=True)
        elif native.get("state") in {"paused", "claimed"}:
            observed["state"] = "resuming" if result.get("acknowledged") else "unknown"
    except (AppError, ValueError, OSError, RuntimeError, KeyError, AttributeError):
        pass  # Missing/uncertain native evidence never authorizes replay.
    return {**receipt, "result": observed}


def _save_receipt(service, identity, receipt):
    service.db.execute("UPDATE commands SET receipt=? WHERE id=?", (json.dumps(receipt), identity))
    service.db.commit()


async def dispatch(service, action, args, origin, command_id, caller, *, include_state, admission_check=None):
    from .service import command_fingerprint
    from .action_save_scope import scope
    from .updates import work_paused
    from .update_drain import held as update_held
    from .workspace_work_effects import guard as work_guard

    command_id = command_id or str(uuid.uuid4())
    fingerprint = command_fingerprint(action, args, origin, service.clients.current.get(), caller_session_id=caller)
    sid = args["sessionId"]
    # Capture placement before waiting for the existing mutation lock.
    session = service._session(sid, hydrate=False)
    _authority(service, action, session, origin, caller)
    target = _source(session)
    try:
        placement = service.portability.write_context(sid)
    except ValueError as exc:
        raise AppError(str(exc), 409) from None

    async with service.lock:
        session = service._session(sid, hydrate=False)
        _authority(service, action, session, origin, caller)
        if admission_check:
            admission_check()
        previous = service.db.execute("SELECT fingerprint,receipt FROM commands WHERE id=?", (command_id,)).fetchone()
        if previous:
            if previous[0] != fingerprint:
                raise AppError("This command ID was already used with different contents.", 409)
            receipt = _observe(service, json.loads(previous[1]))
            _save_receipt(service, command_id, receipt)
            return {**receipt, "duplicate": True, **({"state": service.browser_state()} if include_state else {})}
        from .update_drain import wait_admission
        wait_admission(service, action, args, origin, caller)
        work_guard(service, action, args, origin, caller, final=True)
        if _source(session) != target or service.portability.write_context(sid) != placement:
            raise AppError("The conversation moved before this request was accepted.", 409)
        if type(args["interruptionRevision"]) is not int or session.get("interruptionRevision", 0) != args["interruptionRevision"]:
            raise AppError("This response was canceled. Read the current conversation before continuing.", 409)
        runtime = service.runtime
        if runtime is None:
            raise AppError("The execution runtime is unavailable.", 409)
        turn = _turn(session)
        generation = args.get("generationId") or (session.get("executionSuspension") or {}).get("generationId")
        boundary = {"sessionId": sid, "generationId": generation, "turnId": turn.get("id"),
                    "interruptionRevision": args["interruptionRevision"]}
        between = action == "conversation.resume" and generation is None
        if between:
            try:
                record, identity = _between_pause(service, session)
            except (ValueError, OSError):
                raise AppError("The saved pause cannot be confirmed. Nothing was resumed.", 409) from None
            if record["state"] != "paused" or record.get("resumeAfterHandoff") is not True:
                raise AppError("The saved pause cannot be confirmed. Nothing was resumed.", 409)
            boundary.update(boundaryKind="between-turns", pauseDigest=identity,
                            pauseRevision=record["revision"], epoch=args["epoch"])
        if (not between and (not generation or not turn.get("runtimeOwnerId"))
                or not _same_execution(session, target, boundary)):
            raise AppError("The original run has ended or changed. Nothing was restarted.", 409)
        worker = getattr(runtime, "workers", {}).get(sid)
        worker_owner = worker.get("runtimeOwnerId") if worker else None
        turn_owner = turn.get("runtimeOwnerId")
        marker = session.get("executionSuspension") or {}
        if action == "conversation.pause":
            from .conversation_participants import native_participant_status
            if (session.get("executionSuspensionSupported") is not True
                    or native_participant_status(session) not in {"working", "running", "starting"}
                    or not worker or worker.get("runtimeOwnerId") != turn["runtimeOwnerId"]):
                raise AppError("This run does not currently offer Pause.", 409)
            epoch = str(uuid.uuid4())
        else:
            if work_paused(service.state) or update_held(service):
                raise AppError("An update is holding execution. Resume after it finishes.", 409)
            if service.assignments.blocked(session):
                raise AppError("This assignment is stopped.", 409)
            epoch = args["epoch"]
            try:
                native = runtime.execution_status(session)
            except (ValueError, OSError, RuntimeError, AttributeError):
                raise AppError("The saved pause cannot be confirmed. Nothing was resumed.", 409) from None
            if (marker.get("state") != "paused" or marker.get("epoch") != epoch
                    or marker.get("interruptionRevision") != args["interruptionRevision"]
                    or native.get("state") != "paused" or native.get("epoch") != epoch
                    or native.get("generationId") != generation
                    or native.get("interruptionRevision") != args["interruptionRevision"]
                    or between and worker and marker.get("runtimeOwnerId") != worker_owner
                    or not worker and native.get("released") is not True):
                raise AppError("The saved pause cannot be confirmed. Nothing was resumed.", 409)
        result = {**boundary, "epoch": epoch, "state": "requested", "completed": False,
                  "requested": action.removeprefix("conversation.")}
        receipt = {"accepted": True, "commandAction": action, "commandId": command_id,
                   "revision": service.state["revision"] + 1, "effects": [], "target": target, "result": result}
        service.db.execute("INSERT INTO commands VALUES (?,?,?)", (command_id, fingerprint, json.dumps(receipt)))
        sessions, globals_ = scope(service, action, args)
        service._publish_changes(sessions=sessions, globals=globals_)
        snapshot = copy.deepcopy(session) if action == "conversation.resume" and worker is None else None

    def current():
        session = service._session(sid, hydrate=False)
        _authority(service, action, session, origin, caller)
        if admission_check:
            admission_check()
        work_guard(service, action, args, origin, caller, final=True)
        if (service.closed or service.runtime is not runtime or not _same_execution(session, target, boundary)
                or not between and _turn(session).get("runtimeOwnerId") != turn_owner
                or service.portability.write_context(sid) != placement):
            raise AppError("The original execution changed before this request could be applied.", 409)
        if between:
            try:
                record, identity = _between_pause(service, session)
            except (ValueError, OSError):
                raise AppError("The saved pause changed before Resume.", 409) from None
            if (record["state"] != "paused" or identity != boundary["pauseDigest"]
                    or record["revision"] != boundary["pauseRevision"]
                    or record.get("resumeAfterHandoff") is not True):
                raise AppError("The saved pause changed before Resume.", 409)
        marker = session.get("executionSuspension") or {}
        if action == "conversation.pause":
            if (getattr(runtime, "workers", {}).get(sid) is not worker
                    or worker.get("runtimeOwnerId") != worker_owner
                    or session.get("executionSuspensionSupported") is not True
                    or marker.get("state") in {"pausing", "paused", "resuming"} and marker.get("epoch") != epoch):
                raise AppError("The running owner changed before Pause.", 409)
        elif (marker.get("epoch") != epoch or marker.get("state") != "paused"
                or worker is not None and (getattr(runtime, "workers", {}).get(sid) is not worker
                                          or worker.get("runtimeOwnerId") != worker_owner
                                          or between and marker.get("runtimeOwnerId") != worker_owner)
                or work_paused(service.state) or update_held(service) or service.assignments.blocked(session)):
            raise AppError("The saved pause changed before Resume.", 409)

    # Runtime callbacks acquire service.lock. The admitted action executes only
    # after releasing it, with the original guards rechecked at native dispatch.
    try:
        current()
        if snapshot is not None:
            mounting = False

            def mount_guard():
                nonlocal mounting
                current()
                if not mounting and getattr(runtime, "workers", {}).get(sid) is not None:
                    raise AppError("The paused execution acquired another owner before Resume.", 409)
                mounting = True

            await runtime.start(snapshot, service.on_runtime_event, guard=mount_guard, preserve_configuration=True)
            worker = getattr(runtime, "workers", {}).get(sid)
            if worker is None:
                raise AppError("The saved pause has no confirmed runtime owner.", 409)
            worker_owner = worker.get("runtimeOwnerId")
        acknowledged = await runtime.control(sid, "execution." + result["requested"], {"epoch": epoch}, guard=current)
        receipt["result"] = {**result, "acknowledged": isinstance(acknowledged, dict)}
    except Exception as exc:
        receipt["result"] = {**result, "state": "superseded" if isinstance(exc, (AppError, ValueError)) else "unknown"}
    async with service.lock:
        # A passive check may already have proved completion while this reply
        # was delayed. A later Pause/Resume/Stop cannot erase that historical fact.
        saved = service.db.execute("SELECT receipt FROM commands WHERE id=?", (command_id,)).fetchone()
        observed = json.loads(saved[0]) if saved else None
        if observed and observed["result"].get("completed"):
            receipt = observed
        receipt = _observe(service, receipt)
        _save_receipt(service, command_id, receipt)
        return {**receipt, **({"state": service.browser_state()} if include_state else {})}
