"""Passive, finite maintenance metadata from an already mounted context manager."""
from uuid import UUID

TIMEOUT = 5
_MODES = {"waiting", "settled"}
_PHASES = {"scheduled", "preparing", "counting", "generating", "saving", "superseded"}
_REASONS = {"accepted", "unsupported", "not_requested", "already_running", "context_locked",
            "revision_already_attempted", "transition_pending", "unconfirmed_paid_work", "stopped"}
_OUTCOMES = {"cancelled_or_superseded", "failed", "saved", "installed", "no_checkpoint"}
_KINDS = {"count_unavailable", "compaction_error", "TimeoutError", "ValueError", "TypeError", "RuntimeError", "other"}
_CATEGORIES = {"timeout", "connection", "rate_limit", "service", "request_error",
               "invalid_request", "invalid_response", "unavailable"}
_CODES = {"native_input_oversized", "native_measurement_unavailable", "native_checkpoint_invalid",
          "ordinary_compaction_deferred", "checkpoint_retention_incompatible", "checkpoint_persist_failed",
          "summary_failed", "previous_failure", "summary_provider_unavailable", "summary_progress_incompatible",
          "ordinary_pressure_unavailable", "native_no_reduction", "summary_no_fitting_prefix", "other"}


def definitions(schema, string):
    return {"context.maintenance.status": (
        "Read bounded in-memory context maintenance metadata from an already ready worker. "
        "Never starts, resumes, interrupts, counts tokens or requests a model. Missing metadata "
        "does not prove maintenance was never attempted; saved task reads remain cold.",
        schema({"sessionId": string(200)}, ["sessionId"]))}


def unavailable(reason="no_ready_worker"):
    return {"version": 1, "status": "unavailable", "reason": reason}


def _number(value):
    return type(value) in (int, float) and 0 <= value <= 2**53 - 1


def _count_id(value):
    if type(value) is not str or len(value) != 36:
        return None
    try:
        return value if str(UUID(value)) == value else None
    except ValueError:
        return None


def _fields(value, *, numbers=(), booleans=(), choices=None):
    if type(value) is not dict:
        return {}
    result = {key: value[key] for key in numbers if _number(value.get(key))}
    result.update({key: value[key] for key in booleans if type(value.get(key)) is bool})
    result.update({key: value[key] for key, allowed in (choices or {}).items()
                   if type(value.get(key)) is str and value[key] in allowed})
    return result


def project(value):
    """Visit only fixed fields, never copy/serialize arbitrary checkpoint content."""
    if type(value) is not dict:
        return unavailable("not_reported")
    result = {}
    if type(value.get("lastAdmission")) is dict:
        result["lastAdmission"] = _fields(value["lastAdmission"], numbers=("revision",),
            booleans=("accepted",), choices={"mode": _MODES, "reason": _REASONS})
    for name in ("active", "lastAttempt"):
        if type(value.get(name)) is not dict:
            continue
        source = value[name]
        row = _fields(source, numbers=("revision", "countCalls", "paidCalls"),
            booleans=("checkpointSaved", "checkpointPublished", "unconfirmedPaidWork"),
            choices={"mode": _MODES, "phase": _PHASES, "outcome": _OUTCOMES})
        if type(source.get("failure")) is dict:
            row["failure"] = _fields(source["failure"], booleans=("retryable",),
                choices={"kind": _KINDS, "category": _CATEGORIES, "code": _CODES})
            status = source["failure"].get("statusCode")
            if type(status) is int and 100 <= status <= 599:
                row["failure"]["statusCode"] = status
            if identity := _count_id(source["failure"].get("countId")):
                row["failure"]["countId"] = identity
        for key, names in (("reportedCount", ("estimated_input_tokens", "input_limit_tokens", "measured_input_tokens")),
                           ("budget", ("semantic_input_tokens", "semantic_policy_budget", "semantic_trigger", "source_messages",
                                       "eligible_through_message", "checkpoint_through_message", "retained_tail_messages"))):
            if type(source.get(key)) is dict:
                row[key] = _fields(source[key], numbers=names)
                if key == "reportedCount" and (identity := _count_id(source[key].get("countId"))):
                    row[key]["countId"] = identity
        result[name] = row
    return ({"version": 1, "status": "observed", "maintenance": result}
            if any(result.values()) else unavailable("not_reported"))


def observe(session):
    if session is None:
        return unavailable("not_mounted")
    try:
        getter = session.coordinator.get_capability("context.checkpoint.status")
        if not callable(getter):
            return unavailable("unsupported")
        value = getter()  # The mounted capability is synchronous and has no maintenance effects.
        return project(value.get("maintenance") if type(value) is dict else None)
    except Exception:
        # No exception text, provider details, checkpoint summary or history.
        return unavailable("observation_failed")


async def read(service, args):
    from .errors import AppError
    def binding():
        row = service._session_read_sources([args["sessionId"]],
            ("id", "runtimeSessionId", "nativeIdentity", "workspace", "interruptionRevision"))[0]
        return (row.get("runtimeSessionId") or row.get("nativeIdentity") or row["id"],
                row.get("workspace"), row.get("interruptionRevision", 0))
    original = binding()
    reader = getattr(service.runtime, "context_maintenance", None)
    result = await reader(args["sessionId"]) if callable(reader) else unavailable()
    if binding() != original:
        raise AppError("Conversation changed during maintenance inspection. Read its current status again.", 409)
    # A worker from another installed generation may not support this request.
    if type(result) is not dict or type(result.get("version")) is not int or result["version"] != 1:
        result = unavailable("unsupported")
    elif result.get("status") == "observed":
        result = project(result.get("maintenance"))
    else:
        reason = result.get("reason")
        result = unavailable(reason if type(reason) is str and reason in {
            "no_ready_worker", "worker_changed", "unsupported", "not_reported", "not_mounted",
            "observation_failed", "inspection_timeout"} else "observation_failed")
    return {"sessionId": args["sessionId"], **result}
