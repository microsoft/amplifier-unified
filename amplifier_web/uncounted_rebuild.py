"""Saved summary results; spending is bounded by each new ordinary message."""
import copy
import uuid

from .context_continuity import ContextRecoveryError, _guarded, _source_digest, digest
from .provider_catalog import require_mounted_binding


def validate(record):
    """Unknown or incompatible work is retained, never used as cached results."""
    if "uncountedVersion" not in record:
        return
    source = record.get("summarySource", {})
    calls = record.get("calls", [])
    admissions = record.get("admissions", {})
    if (type(record["uncountedVersion"]) is not int or record["uncountedVersion"] != 2
            or record.get("kind") != "uncounted-rebuild" or not isinstance(admissions, dict)
            or type(source.get("messages")) is not int or source["messages"] < 1
            or source["messages"] > record["sourceRevision"]["messages"]
            or not isinstance(source.get("sha256"), str) or len(source["sha256"]) != 64
            or not isinstance(record.get("summaryPolicy"), str) or len(record["summaryPolicy"]) != 64
            or not isinstance(calls, list)
            or record["completedParts"] != sum(call["state"] == "completed" for call in calls)):
        raise ValueError("Invalid uncounted rebuild record")
    for identity, admission in admissions.items():
        if (not isinstance(identity, str) or not identity
                or type(admission.get("maxCalls")) is not int or admission["maxCalls"] < 1):
            raise ValueError("Invalid message allowance")
    for index, call in enumerate(calls):
        report, attempts = call["report"], call["attempts"]
        if (report.get("sequence") != index or call["state"] not in {"reserved", "completed"}
                or any(not isinstance(report.get(key), str) or len(report[key]) != 64
                       for key in ("requestSha256", "optionsSha256"))
                or not attempts or any(attempt["inputId"] not in admissions for attempt in attempts)
                or len({attempt["inputId"] for attempt in attempts}) != len(attempts)
                or call["state"] == "reserved" and index != len(calls) - 1
                or call["state"] == "completed" and (
                    not isinstance(call.get("text"), str) or not call["text"].strip()
                    or call.get("resultSha256") != digest(call["text"]))):
            raise ValueError("Invalid uncounted summary result")
    for identity, admission in admissions.items():
        if sum(attempt["inputId"] == identity for call in calls for attempt in call["attempts"]) > admission["maxCalls"]:
            raise ValueError("Message allowance exceeded")


async def open_rebuild(host, *, provider, summarizer, through, policy):
    """Only a fresh admitted ordinary message may buy new summary work.

    Replay of cached note text is local. It does not replay canonical input,
    tools or a provider request. Unknown calls need a different human input ID.
    Incompatible records stay in the same journal, marked as set aside.
    """
    context = host.coordinator.get("context")
    if (host._transition is None or host._foreign_rejection or context.summary is not None
            or callable(getattr(provider, "request_budget", None)) or provider is not host._provider()):
        return None
    # Read the journal only for work that this path owns. An ordinary chat
    # must not fail because a journal that it never uses cannot be read.
    record = host._recovery_record()
    if summarizer is not provider:
        raise ContextRecoveryError("transition_persistence_required")
    if host._pending_busy or host._recovery_busy:
        raise ContextRecoveryError("recovery_unreconciled")
    check, contract = host._fresh_guard(transition=True)
    foreground = host._foreground()
    if not foreground.get("connection"):
        raise ContextRecoveryError("recovery_identity_unavailable")
    require_mounted_binding(host.coordinator, host._identity["provider"], foreground["connection"])
    messages = await _guarded(check, host.coordinator.get_capability("context.history"))
    epoch = await _guarded(check, host._interruption_revision)
    identity = foreground["inputId"]

    def admitted(own=None):
        # One allowance per message, across every saved rebuild of this chat.
        # A row whose admissions cannot be read refuses: no spending on unknown accounting.
        return any(row is not own and isinstance(row, dict) and "uncountedVersion" in row
                   and (not isinstance(row.get("admissions"), dict) or identity in row["admissions"])
                   for row in host._journal["attempts"].values())

    if record and "uncountedVersion" in record:
        try:
            validate(record)
            source = record["sourceRevision"]
            compatible = (not record.get("setAside") and not record.get("restartRequired")
                and record["identity"] == host._identity and record["contract"] == contract
                and record["summaryPolicy"] == policy
                and record["sourceCheckpointDigest"] == digest(host._accepted_record)
                and len(messages) >= source["messages"]
                and _source_digest(messages[:source["messages"]]) == source["sha256"]
                and through >= record["summarySource"]["messages"]
                and all(record["foreground"].get(key) == foreground.get(key)
                        for key in ("selection", "connection")))
        except (ValueError, TypeError, KeyError, AttributeError):
            compatible = False
        if not compatible:
            if admitted() or (record.get("foreground") or {}).get("inputId") == identity:
                raise ContextRecoveryError("uncounted_rebuild_changed")
            record["setAside"] = True
            record = None
    elif record and record["state"] != "committed":
        raise ContextRecoveryError("recovery_unreconciled")
    else:
        record = None
    host._check_other_recovery_ownership(record)
    if identity not in (record or {}).get("admissions", ()) and admitted(record):
        # A replaced or other record must not renew this message's allowance.
        raise ContextRecoveryError("uncounted_rebuild_changed")
    if record is None:
        if type(through) is not int or not 0 < through <= len(messages):
            raise ContextRecoveryError("recovery_source_changed")
        checkpoint = copy.deepcopy(host._accepted_record)
        command = "uncounted-rebuild-" + str(uuid.uuid4())
        record = {"commandId": command, "kind": "uncounted-rebuild", "uncountedVersion": 2,
            "state": "failed", "code": None, "interruptionRevision": epoch,
            "targetBytes": 1_500_000, "contract": contract, "identity": copy.deepcopy(host._identity),
            "foreground": foreground, "sourceRevision": {"messages": len(messages), "sha256": _source_digest(messages)},
            "sourceCheckpointDigest": digest(checkpoint), "sourceCheckpoint": checkpoint,
            "summarySource": {"messages": through, "sha256": _source_digest(messages[:through])},
            "summaryPolicy": policy, "progress": None, "completedParts": 0, "calls": [], "admissions": {}}
        host._journal["attempts"][command] = record
        host._journal["current"] = command
    maximum = context.config.get("summary_max_calls", 16)
    if type(maximum) is not int or maximum < 1:
        raise ContextRecoveryError("transition_budget_unavailable")
    record["admissions"].setdefault(identity, {"maxCalls": maximum})
    record.update(foreground=foreground, interruptionRevision=epoch, state="failed")
    host._check_transition_file(record)
    host._write_recovery()
    guard = host._transition_guard(record)
    guard()
    pinned_messages = digest(messages)
    owner = object()
    host._uncounted_owner = owner

    def current():
        guard()
        require_mounted_binding(host.coordinator, record["identity"]["provider"], foreground["connection"])
        if host._uncounted_owner is not owner or host._recovery_record() is not record:
            raise ContextRecoveryError("recovery_unreconciled")
        host._check_transition_file(record)

    async def current_source():
        current()
        latest = await _guarded(current, host.coordinator.get_capability("context.history"))
        if digest(latest) != pinned_messages:
            raise ContextRecoveryError("recovery_source_changed")
        if await _guarded(current, host._interruption_revision) != epoch:
            raise ContextRecoveryError("recovery_interrupted")
        current()

    def persist():
        try:
            host._write_recovery()
        except BaseException as error:
            host._journal = None
            if isinstance(error, Exception):
                raise ContextRecoveryError("uncounted_rebuild_save_unconfirmed") from error
            raise
        current()

    async def reserve(report):
        await current_source()
        if (not isinstance(report, dict) or set(report) != {"sequence", "requestSha256", "optionsSha256"}
                or type(report["sequence"]) is not int or report["sequence"] < 0
                or any(not isinstance(report[key], str) or len(report[key]) != 64
                       for key in ("requestSha256", "optionsSha256"))):
            raise ContextRecoveryError("transition_call_invalid")
        sequence, calls = report["sequence"], record["calls"]
        if sequence > len(calls):
            raise ContextRecoveryError("transition_call_invalid")
        saved = calls[sequence] if sequence < len(calls) else None
        if saved and saved["report"] != report:
            record["restartRequired"] = True
            persist()
            raise ContextRecoveryError("uncounted_rebuild_changed")
        if saved and saved["state"] == "completed":
            return saved["text"]  # Free reuse precedes the new-call limit.
        if saved and any(attempt["inputId"] == identity for attempt in saved["attempts"]):
            raise ContextRecoveryError("uncounted_rebuild_unknown")
        spent = sum(attempt["inputId"] == identity for call in calls for attempt in call["attempts"])
        if spent >= record["admissions"][identity]["maxCalls"]:
            raise ContextRecoveryError("uncounted_rebuild_paused")
        if saved is None:
            saved = {"state": "reserved", "report": copy.deepcopy(report), "attempts": []}
            calls.append(saved)
        saved["attempts"].append({"inputId": identity, "interruptionRevision": epoch})
        record.update(state="unknown", code="uncounted_rebuild_unknown")
        persist()  # The one attempt for this request/message is durable first.
        return None

    async def confirm(report, text):
        await current_source()
        call = record["calls"][-1]
        if (call["state"] != "reserved" or call["report"] != report
                or call["attempts"][-1]["inputId"] != identity
                or not isinstance(text, str) or not text.strip()):
            raise ContextRecoveryError("transition_call_unconfirmed")
        call.update(state="completed", text=text, resultSha256=digest(text))
        record["completedParts"] += 1
        record.update(state="failed", code=None)
        persist()

    return {"through": record["summarySource"]["messages"], "reserve": reserve, "confirm": confirm}
