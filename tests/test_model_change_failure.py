"""Model-picker changes with the real context/loop and an offline provider."""
import asyncio
import ast
import copy
import json
from pathlib import Path
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from amplifier_web.runtime import RuntimeManager
from amplifier_web.runtime_worker import Worker
from amplifier_web.service import AppService
from amplifier_web.management import Management
from test_context_continuity import ordinary_recovery_case, RecoveryWire, append_recovery_evidence


def source_codes():
    """Pin guidance coverage to the real dependency and host producers."""
    import amplifier_module_context_managed
    import amplifier_web.context_continuity
    import amplifier_web.portable_handoff
    sources = [*Path(amplifier_module_context_managed.__file__).parent.glob("*.py"),
               Path(amplifier_web.context_continuity.__file__),
               Path(amplifier_web.portable_handoff.__file__)]
    def literals(node):
        # A raise site can choose between two codes: `"a" if transition else "b"`.
        if isinstance(node, ast.IfExp):
            return literals(node.body) + literals(node.orelse)
        return [node.value] if isinstance(node, ast.Constant) else []
    result = set()
    for path in sources:
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if (isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
                    and node.func.id in {"CompactionError", "ContextRecoveryError"} and node.args):
                result.update(literals(node.args[0]))
    # Indirect/native and journal dispositions are fixed identifiers too.
    result.update({"transition_unsupported", "recovery_outcome_unknown", "recovery_preparation_failed",
                   "disabled", "request_context_unavailable", "invalid_native_contract",
                   "authoritative_measurement_unavailable", "native_compaction_failed"})
    return sorted(result)


@pytest.mark.parametrize("code", source_codes())
def test_every_context_code_has_fixed_guidance(code):
    from amplifier_web.context_failures import UNKNOWN_CONTEXT_MESSAGE
    from amplifier_web.session_health import exception_details, generation_failure
    from amplifier_module_context_managed.errors import CompactionError
    from amplifier_web.context_continuity import ContextRecoveryError
    detail = generation_failure({"error_category": "context_compaction", "error_code": code,
        "error_message": "PRIVATE transcript, path and credential"})
    assert detail["code"] == code
    assert detail["summary"] != UNKNOWN_CONTEXT_MESSAGE[0]
    assert detail["summary"] and detail["guidance"]
    for error in (CompactionError(code, "PRIVATE"), ContextRecoveryError(code)):
        error.args = ("PRIVATE",)
        actual = exception_details(error)
        assert actual["code"] == code
        assert actual["summary"] == (
            "Conversation preparation can continue from saved progress."
            if code == "summary_work_paused" and type(error) is ContextRecoveryError else detail["summary"])
        assert "PRIVATE" not in json.dumps(actual)


@pytest.mark.parametrize("code", [None, "", [], {}, 1, True, "bad-code", "bad code",
                                  "Upper", "é", "a0", "a\n", "a" * 81])
def test_context_code_rejects_payloads_at_each_boundary(code):
    from amplifier_web.context_failures import context_code
    from amplifier_web.session_health import generation_failure, exception_details
    from amplifier_web.support_diagnostics import public_exception_chain, event_detail
    from amplifier_module_context_managed.errors import CompactionError
    assert context_code(code) is None
    detail = generation_failure({"error_category": "context_compaction", "error_code": code})
    assert "code" not in detail
    error = CompactionError("valid_code", "PRIVATE")
    error.code = code
    assert "code" not in exception_details(error)
    assert public_exception_chain([{"errorType": "CompactionError", "compactionCode": code}]) == [
        {"errorType": "CompactionError", "frames": []}]
    assert "error_code" not in event_detail({"error_code": code})


def test_future_context_code_is_retained_without_exception_text():
    from amplifier_web.session_health import generation_failure
    from amplifier_web.support_diagnostics import exception_chain, public_exception_chain, event_detail
    from amplifier_module_context_managed.errors import CompactionError
    code = "future_context_code"
    frames = public_exception_chain(exception_chain(CompactionError(code, "PRIVATE")))
    assert frames[0]["compactionCode"] == code
    assert "PRIVATE" not in json.dumps(frames)
    detail = generation_failure({"error_category": "context_compaction", "error_code": code,
                                 "error_message": "PRIVATE"})
    assert detail["code"] == code and "diagnostics" in detail["guidance"]
    assert event_detail({"error_code": code})["error_code"] == code


def test_compaction_class_is_certified_not_its_name_or_older_cause():
    from amplifier_web.support_diagnostics import exception_chain, public_exception_chain, terminal_compaction_code
    from amplifier_module_context_managed.errors import CompactionError
    from amplifier_web.session_health import exception_details
    code = "model_transition_required"
    error = CompactionError(code, "PRIVATE")
    forged = type("CompactionError", (RuntimeError,), {"code": code})("PRIVATE")
    subclass = type("CompactionError", (CompactionError,), {})(code, "PRIVATE")
    wrapped = RuntimeError("Unrelated final error")
    wrapped.__cause__ = error
    for invalid in (forged, subclass, wrapped):
        assert terminal_compaction_code(public_exception_chain(exception_chain(invalid))) is None
        assert "code" not in exception_details(invalid)
    assert public_exception_chain([{"errorType": "Other", "compactionCode": code}]) == [
        {"errorType": "Other", "frames": []}]


def captured_failure():
    from amplifier_module_context_managed.errors import CompactionError
    from amplifier_module_loop_live.failures import ManagerTurnError, turn_failure
    from amplifier_web.support_diagnostics import exception_chain
    from amplifier_web.session_health import generation_failure
    error = CompactionError("model_transition_required", "PRIVATE")
    native = turn_failure(error)
    native.pop("error_code", None)  # Keep testing saved terminals from older loops that dropped it.
    wrapper = ManagerTurnError(native)
    wrapper.__cause__ = error
    terminal = {**native, "event": "generation.failed", "generation_id": "g", "input_ids": ["i"]}
    return {"id": "root", "status": "error", "generations": [terminal],
            "failure": {**generation_failure(native), "generationId": "g", "inputIds": ["i"]}}, {
        "generationId": "g", "inputIds": ["i"], "errorType": "CompactionError",
        "exceptionChain": exception_chain(wrapper)}


@pytest.mark.parametrize("change", ["none", "generation", "input", "type", "stage", "code", "stop", "older_cause",
                                  "event_category"])
def test_only_matching_terminal_can_explain_a_dropped_compaction_code(change):
    from amplifier_web.session_health import terminal_exception_failure
    session, capture = captured_failure()
    if change == "generation":
        capture["generationId"] = "other"
    elif change == "input":
        capture["inputIds"] = ["other"]
    elif change == "type":
        capture["errorType"] = "RuntimeError"
    elif change == "stage":
        session["failure"]["stage"] = "provider_request"
    elif change == "code":
        session["failure"]["code"] = "summary_failed"
    elif change == "stop":
        session["status"] = "stopped"
    elif change == "older_cause":
        capture["exceptionChain"].insert(1, {"errorType": "RuntimeError", "frames": []})
    elif change == "event_category":
        session["generations"][0]["error_category"] = "unknown"
    before = copy.deepcopy(session)
    detail = terminal_exception_failure(session, capture)
    assert bool(detail and detail.get("code") == "model_transition_required") is (change == "none")
    if change == "event_category":
        assert detail == {**before["failure"], "exceptionChain": capture["exceptionChain"]}
    assert session == before  # Native terminal facts are never rewritten.
    assert "PRIVATE" not in json.dumps(detail)


def test_host_and_loop_pause_keep_their_distinct_full_payloads():
    from amplifier_web.session_health import exception_details, generation_failure, terminal_exception_failure
    from amplifier_web.context_continuity import ContextRecoveryError
    from amplifier_module_loop_live.failures import ManagerTurnError, turn_failure
    from amplifier_web.support_diagnostics import exception_chain
    loop = {
        "category": "context_compaction", "code": "summary_work_paused",
        "errorType": "CompactionError", "stage": "context_preparation",
        "summary": "Conversation preparation reached its local call allowance.",
        "guidance": "This attempt reached its limit of model calls. The original history and saved summary are kept. Some new summary work may need to be done again. Copy the chat diagnostics from Details & reporting and report this problem before trying again.",
        "effects": "not_rolled_back", "replayed": False, "retryable": False}
    assert generation_failure({"error_category": "context_compaction", "error_type": "CompactionError",
                               "error_code": "summary_work_paused"}) == loop
    error = ContextRecoveryError("summary_work_paused")
    host = {**loop, "errorType": "ContextRecoveryError",
        "summary": "Conversation preparation can continue from saved progress.",
        "guidance": "Review preparation to approve calls for your next message. One earlier call remains unconfirmed and counts against the original allowance."}
    assert exception_details(error) == {**host, "exceptionChain": [{
        "errorType": "ContextRecoveryError", "frames": [], "contextRecoveryCode": "summary_work_paused"}]}
    native = turn_failure(error)
    wrapper = ManagerTurnError(native)
    wrapper.__cause__ = error
    terminal = {**native, "event": "generation.failed", "generation_id": "g", "input_ids": ["i"]}
    current = {**generation_failure(native), "generationId": "g", "inputIds": ["i"]}
    capture = {"generationId": "g", "inputIds": ["i"], "errorType": "RuntimeError",
               "exceptionChain": exception_chain(wrapper)}
    assert terminal_exception_failure({"id": "root", "status": "error", "generations": [terminal],
                                      "failure": current}, capture) == {
        **current, **host, "errorType": "RuntimeError",
        "exceptionChain": capture["exceptionChain"],
        "nativeFailure": {key: current[key] for key in ("category", "errorType", "stage", "retryable")}}


def test_other_old_host_payloads_stay_unchanged():
    from amplifier_web.session_health import _context_recovery_details
    # These literals are the pre-PR host meanings, not the loop's projection.
    expected = {
        "transition_unsupported": ("provider_selection",
            "Managed Context needs an update to switch models in this chat.",
            "Select the previous model and connection, or update Managed Context in Settings and send again."),
        "transition_intent_required": ("provider_selection", "Choose a model and connection for this chat.",
            "Select the connection and model you want to use, then send a new message."),
        "recovery_checkpoint_rejected": ("persistence",
            "The saved checkpoint could not be validated for this model change.",
            "Keep the original chat history and restore a compatible, validated checkpoint before continuing."),
        "recovery_unreconciled": ("context_compaction", "Earlier conversation preparation could not be resumed.",
            "This preparation step stopped before a model request. Copy the chat diagnostics from Details & reporting.")}
    for code, (category, summary, guidance) in expected.items():
        assert _context_recovery_details(code) == {
            "category": category, "code": code, "stage": "context_preparation",
            "summary": summary, "guidance": guidance, "retryable": False,
            "effects": "not_rolled_back", "replayed": False}


def test_new_notices_use_real_places_and_do_not_blame_only_the_source():
    from amplifier_web.context_failures import CONTEXT_FAILURE_MESSAGES
    summary, guidance = CONTEXT_FAILURE_MESSAGES["transition_source_invalid"]
    assert summary == "Amplifier could not validate the history needed for this model change."
    assert guidance == ("Keep the original chat. Copy its diagnostics from Details & reporting and report this problem before trying the model change again.")
    old_codes = {"transition_unsupported", "transition_intent_required",
                 "recovery_checkpoint_rejected", "recovery_unreconciled"}
    for code, texts in CONTEXT_FAILURE_MESSAGES.items():
        if code not in old_codes:
            for word in ("Managed Context", "native compaction", "admission", "allowance", "contract"):
                assert word not in " ".join(texts), (code, word)
    assert CONTEXT_FAILURE_MESSAGES["disabled"] == (
        "This chat is set not to use the connection's own way to shorten history.",
        "Amplifier did not use another way. Copy the chat diagnostics from Details & reporting and report this problem.")
    # A fresh Send can reach a closing worker. A cold rebuild can also exhaust
    # its call limit; neither starting nor completing it is guaranteed.
    assert CONTEXT_FAILURE_MESSAGES["model_transition_required"] == (
        "This chat could not prepare its saved history for the model you chose.",
        "To continue with the previous model, select that model and connection, then send a new message. "
        "Trying the new model again may rebuild this chat's history and use extra model calls. "
        "If it fails again, copy the chat diagnostics from Details & reporting and report this problem.")
    # The context module refuses this step at both of its raise sites; nothing is paused.
    assert CONTEXT_FAILURE_MESSAGES["ordinary_compaction_deferred"] == (
        "Amplifier did not start new summary work for this message. Saved work was kept.",
        "Copy the chat diagnostics from Details & reporting and report this problem.")


@pytest.mark.parametrize("codes,summary,guidance", [
    (("transition_operation_unconfirmed", "transition_call_unconfirmed"),
     "A model-change preparation call has no confirmed outcome.",
     "Keep this chat and copy its diagnostics from Details & reporting. Check the earlier call before you send again; it may already have been charged."),
    (("transition_candidate_invalid", "recovery_candidate_invalid"),
     "Amplifier could not verify the prepared history.",
     "Keep the original chat. Copy its diagnostics from Details & reporting and report this problem before you send again."),
    (("transition_contract_changed", "recovery_contract_changed", "recovery_identity_changed", "recovery_request_changed"),
     "The chat settings or prepared request changed during history preparation.",
     "Check the selected model, connection and chat settings. Copy the chat diagnostics from Details & reporting before you send again; earlier work was not automatically repeated."),
    (("transition_allowance_changed",),
     "The approval for more model-change preparation no longer matches this chat.",
     "Copy the chat diagnostics from Details & reporting and report this problem. An earlier approval cannot be used again after you change the model, change the message or press Stop."),
    (("transition_budget_exhausted",),
     "Model-change preparation cannot start another call.",
     "Copy the chat diagnostics from Details & reporting and report this problem. Sending the same message again does not reset the call limit."),
    (("recovery_retention_changed", "checkpoint_retention_incompatible"),
     "Amplifier could not confirm that the saved summary keeps everything that this message needs.",
     "Keep the original chat. Copy the chat diagnostics from Details & reporting and report this problem. Nothing was removed from this chat."),
    (("recovery_install_unconfirmed", "recovery_save_unconfirmed"),
     "Amplifier could not confirm that its preparation work was saved.",
     "Keep this chat. Copy its diagnostics from Details & reporting and report this problem before continuing."),
    (("recovery_outcome_unknown",),
     "Earlier history preparation has an unknown outcome.",
     "Keep this chat and copy its diagnostics from Details & reporting. Check saved results before you send again; an earlier call may already have completed."),
    (("recovery_guard_unavailable", "recovery_contract_unavailable", "recovery_stop_unavailable", "recovery_writer_unavailable"),
     "Amplifier could not verify that history preparation can run safely.",
     "Keep this chat. Copy its diagnostics from Details & reporting and report this problem before you send again."),
    (("recovery_interrupted",),
     "History preparation was interrupted.",
     "Copy the chat diagnostics from Details & reporting and report this problem. If you pressed Stop, the Stop still applies. Amplifier does not repeat a model call that has no confirmed result."),
    (("recovery_arguments_invalid", "recovery_command_changed"),
     "The history-preparation request is invalid or differs from its saved request.",
     "Copy the chat diagnostics from Details & reporting and report this problem."),
    (("recovery_preparation_failed",),
     "History preparation could not finish.",
     "Copy the chat diagnostics from Details & reporting and report this problem before you send again. Earlier calls were not automatically repeated."),
    (("recovery_journal_unavailable",),
     "The saved history-preparation record could not be read.",
     "Keep the original chat. Copy its diagnostics from Details & reporting and report this problem before you send again. Do not delete saved records to reset preparation."),
    (("summary_candidate_oversized",),
     "The new conversation summary does not fit the full request.",
     "Keep this chat. Copy its diagnostics from Details & reporting and report this problem before you send again. The new summary was not used."),
    (("summary_no_fitting_prefix",),
     "No complete older exchange fits one summary request.",
     "Keep this chat. Copy its diagnostics from Details & reporting and report this problem before you send again."),
    (("request_context_unavailable", "invalid_native_contract"),
     "The connection could not supply the details that Amplifier needs to shorten this chat's history.",
     "Keep this chat. Copy its diagnostics from Details & reporting and report this problem."),
])
def test_plain_context_notices_keep_exact_words_at_public_boundaries(codes, summary, guidance):
    from amplifier_module_context_managed.errors import CompactionError
    from amplifier_web.context_continuity import ContextRecoveryError
    from amplifier_web.context_failures import CONTEXT_FAILURE_MESSAGES
    from amplifier_web.session_health import exception_details, generation_failure
    for code in codes:
        assert CONTEXT_FAILURE_MESSAGES[code] == (summary, guidance)
        details = [generation_failure({"error_category": "context_compaction", "error_code": code})]
        details.extend(exception_details(error) for error in (
            CompactionError(code, "PRIVATE"), ContextRecoveryError(code)))
        for detail in details:
            assert detail["code"] == code
            assert (detail["summary"], detail["guidance"]) == (summary, guidance)
            assert detail["retryable"] is False and detail["replayed"] is False
            assert "PRIVATE" not in json.dumps(detail)


def test_unknown_context_notice_names_the_next_send_not_preparation():
    from amplifier_web.context_failures import UNKNOWN_CONTEXT_MESSAGE
    from amplifier_web.session_health import generation_failure
    assert UNKNOWN_CONTEXT_MESSAGE == (
        "Conversation preparation stopped.",
        "Original history is preserved. Copy the chat diagnostics from Details & reporting before you send again. "
        "Earlier work was not automatically repeated.")
    detail = generation_failure({"error_category": "context_compaction", "error_code": "future_code"})
    assert (detail["summary"], detail["guidance"]) == UNKNOWN_CONTEXT_MESSAGE


@pytest.mark.parametrize("mismatch", [False, True])
async def test_worker_certifies_code_snapshot_and_rejects_wrapper_code_mismatch(monkeypatch, mismatch):
    from amplifier_module_context_managed.errors import CompactionError
    from amplifier_module_loop_live.failures import ManagerTurnError, turn_failure
    publications = []
    monkeypatch.setattr("amplifier_web.runtime_worker.publish", publications.append)
    worker = Worker()
    generation = {"id": "g", "input_ids": ["i"]}
    worker.runtime = SimpleNamespace(session_id="root", generation=generation, stop_requested=False)
    error = CompactionError("summary_failed", "PRIVATE")
    failure = turn_failure(error)
    assert failure["error_code"] == "summary_failed"  # Forwarded by the installed loop.
    class Loop:
        async def execute(self):
            worker.observe({"type": "generation.failed", "session_id": "root",
                            "generation_id": "g", "input_ids": ["i"], **failure})
            if not mismatch:
                assert worker.failed_generation["error_code"] == "summary_failed"
            worker.runtime.generation = None
            wrapper = ManagerTurnError({**failure, **({"error_code": "native_failed"} if mismatch else {})})
            raise wrapper from error
    loop = Loop()
    worker.session = SimpleNamespace(session_id="root", coordinator=SimpleNamespace(
        get=lambda name: loop if name == "orchestrator" else None, get_capability=lambda _: None))
    worker.capture_manager_failures()
    with pytest.raises(ManagerTurnError):
        await loop.execute()
    captures = [row for row in publications if row.get("terminalFailure")]
    assert len(captures) == (0 if mismatch else 1)
    if captures:
        assert captures[0]["terminalFailure"]["exceptionChain"][1]["compactionCode"] == "summary_failed"


async def test_host_pause_can_offer_saved_progress_before_the_call_limit(tmp_path):
    from test_context_continuity import target_transition_fixture
    from amplifier_web.context_continuity import ContextRecoveryError
    from amplifier_web.session_health import exception_details
    case = await target_transition_fixture(tmp_path, research_parts=9)
    case.coordinator.context.config["summary_max_calls"] = 4
    case.coordinator.register_capability("context.recovery.additional_call_allowance", lambda: 2)
    case.coordinator.register_capability("web.provider_catalog", {
        "connectionKeys": {"fixture": "fixture-connection"}})
    compact = case.raw.compact_context
    async def interrupt(request):
        if case.raw.compactions:
            raise OSError("Synthetic unknown call")
        return await compact(request)
    case.raw.compact_context = interrupt
    with pytest.raises(OSError):
        await case.prepare()
    row = case.adapter._recovery_record()
    assert row["maxCalls"] == 4 and len(row["calls"]) == 2 and row["completedParts"] == 1
    assert [call["state"] for call in row["calls"]] == ["completed", "reserved"]
    case.origin.update(inputId="fresh-send", generationId="fresh-generation", inputIds=["fresh-send"])
    with pytest.raises(ContextRecoveryError) as paused:
        await case.prepare()
    assert paused.value.code == "summary_work_paused"
    detail = exception_details(paused.value)
    assert detail["summary"] == "Conversation preparation can continue from saved progress."
    assert detail["guidance"].startswith("Review preparation to approve calls for your next message.")
    assert len(row["calls"]) == 2  # A notice does not admit or retry a paid call.


@pytest.mark.parametrize("code", ["model_transition_required", "summary_work_paused"])
@pytest.mark.parametrize("invalid", [None, "bad-code", "private/path", "x" * 81, ["private"], {"private": True}])
def test_lifecycle_failure_notices_keep_private_and_invalid_content_out(code, invalid):
    """Acceptance 7: fixed notices, certified types and bounded codes only."""
    from amplifier_module_context_managed.errors import CompactionError
    from amplifier_web.context_continuity import ContextRecoveryError
    from amplifier_web.session_health import exception_details, generation_failure
    private = "PRIVATE transcript /private/path credential provider-body"
    event = {"error_category": "context_compaction", "error_code": code, "error_message": private}
    expected = generation_failure(event)
    assert "PRIVATE" not in json.dumps(expected)
    for error in (CompactionError(code, private), ContextRecoveryError(code)):
        detail = exception_details(error)
        assert "PRIVATE" not in json.dumps(detail)
        if code == "model_transition_required" or type(error) is CompactionError:
            assert detail["guidance"] == expected["guidance"]
        error.code = invalid
        assert "code" not in exception_details(error)
    assert "code" not in generation_failure({**event, "error_code": invalid})
    forged = type("CompactionError", (RuntimeError,), {"code": code})(private)
    assert "code" not in exception_details(forged)
    assert "PRIVATE" not in json.dumps(exception_details(forged))


@pytest.mark.parametrize("overlay", ["maintained-fixture", "unified-defaults"])
@pytest.mark.parametrize("mode", ["closing", "settled", "app-restart", "retired-before-switch", "call-limit"])
async def test_real_manager_model_change_lifecycle(tmp_path, monkeypatch, overlay, mode):
    """Acceptance 1–5: real manager, pipe reader, admission and worker processes.

    The subprocess uses the maintained Context/SDK fixture, not a fake runtime.
    Only bootstrap, fixture storage/idle ownership and a bounded closing barrier
    are supplied. No manager method, process-exit policy or send result is mocked.
    """
    from amplifier_web.session_health import generation_failure, terminal_exception_failure
    for key in ("AMPLIFIER_WEB_HOME", "AMPLIFIER_HOME", "AMPLIFIER_SHARED_HOME", "AMPLIFIER_WORKSPACES_HOME"):
        monkeypatch.setenv(key, str(tmp_path / "home" / key))
    for key in ("HTTPS_PROXY", "HTTP_PROXY", "ALL_PROXY"):
        monkeypatch.setenv(key, "http://127.0.0.1:9")
    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
    monkeypatch.setenv("PYTHONDONTWRITEBYTECODE", "1")
    source_model = {"instance": "openai", "model": "gpt-6.1-sol", "effort": "high"}
    target = {**source_model, "model": "gpt-6.1-astra"}
    session = {"id": "ordinary-recovery", "workspace": str(tmp_path),
               "selection": source_model, "interruptionRevision": 0, "modelConnectionKey": "same-account"}
    events, processes, rows = [], [], []
    failed, finished, ended = asyncio.Event(), asyncio.Event(), asyncio.Event()
    release = tmp_path / "release-close"
    if mode == "closing":
        (tmp_path / "hold-close").touch()

    async def emit(kind, data):
        events.append((kind, copy.deepcopy(data)))
        if kind == "runtime.modelSelectionApplied":
            session["selection"] = session.pop("pendingModelSelection")
        if kind == "runtime.generation":
            if data.get("event") == "generation.failed":
                failed.set()
            if data.get("event") == "generation.finished" and "fresh" in data.get("input_ids", []):
                finished.set()
        if kind == "runtime.ended":
            ended.set()

    def manager_for_fixture():
        manager = RuntimeManager(command=[sys.executable, "-B",
            str(Path(__file__).parent / "fixtures/model_change_lifecycle_worker.py"),
            str(tmp_path), overlay], startup_timeout=30)
        manager.home = tmp_path / "home"
        manager.retention.wake = lambda: None  # Sweep explicitly, with no background timer.
        return manager

    def remember(manager):
        row = manager.workers[session["id"]]
        if row["process"] not in processes:
            processes.append(row["process"])
            rows.append(row)
        return row["process"]

    def requests():
        return [json.loads(line) for line in (tmp_path / "requests.jsonl").read_text(encoding="utf-8").splitlines()]

    def notice():
        terminal = next(data for kind, data in reversed(events)
                        if kind == "runtime.generation" and data.get("event") == "generation.failed")
        detail = {**generation_failure(terminal), "generationId": terminal["generation_id"],
                  "inputIds": terminal["input_ids"]}
        captures = [data["terminalFailure"] for kind, data in events
                    if kind == "runtime.error" and "terminalFailure" in data]
        if captures:
            detail = terminal_exception_failure(
                {"id": session["id"], "generations": [terminal], "failure": detail}, captures[-1])
        return terminal, detail

    manager, app = manager_for_fixture(), None
    try:
        await manager.start(session, emit)
        journal_capable = bool(manager.workers[session["id"]]["ready"].result().get("summaryJournal"))
        original = remember(manager)
        checkpoint = tmp_path / "native/context-checkpoint.json"
        source = checkpoint.read_bytes()
        assert json.loads(source)["summary"]
        prior = len(requests())
        session["pendingModelSelection"] = target
        if mode in {"retired-before-switch", "call-limit"}:
            manager.retention.clock = lambda: 10**12
            await manager.retention.sweep()
            assert original.returncode == 0 and session["id"] not in manager.workers
            source = checkpoint.read_bytes()  # Retirement may stamp the settled source note.
            if mode == "call-limit":
                (tmp_path / "over-call-limit").touch()
        else:
            result = await manager.send(session, "Continue with the selected model.", "failed-target", emit)
            assert result["accepted"] is True
            await asyncio.wait_for(failed.wait(), 20)
            assert len(requests()) == prior  # Acceptance 1: zero target requests.
            assert checkpoint.read_bytes() == source
            assert not (tmp_path / "native/context-recovery.json").exists()
            if mode == "closing":
                async with asyncio.timeout(10):
                    while not (tmp_path / "closing").exists():
                        await asyncio.sleep(.01)
                assert original.returncode is None
                terminal, detail = notice()
                assert terminal["input_ids"] == ["failed-target"]
                assert detail["code"] == "model_transition_required"
                assert detail["guidance"].startswith("To continue with the previous model,")
                assert "may rebuild" in detail["guidance"]
                assert "Amplifier then prepares" not in detail["guidance"]
                # Acceptance 2: a refused fresh input is not secretly sent to a new worker.
                result = await manager.send(session, "Continue with the selected model.", "fresh", emit)
                remember(manager)
                assert result == {"accepted": False, "delivery": "failed", "effect": "none",
                                  "reason": "This input was stopped before admission. Nothing was sent."}
                assert manager.workers[session["id"]]["process"] is original
                assert len(requests()) == prior
                release.touch()
                await asyncio.wait_for(ended.wait(), 20)
                assert original.returncode == 0 and not finished.is_set()
                retained = manager.workers.get(session["id"])
                assert retained is None or retained["process"] is original
                assert len(requests()) == prior and checkpoint.read_bytes() == source
                return
            await asyncio.wait_for(ended.wait(), 20)
            terminal, detail = notice()
            assert terminal["input_ids"] == ["failed-target"]
            assert detail["code"] == "model_transition_required"
            assert "may rebuild" in detail["guidance"]  # Acceptance 3: no permanent-failure claim.
            if mode == "app-restart":
                # Acceptance 4: real AppService storage and a new manager, not copied process state.
                app = AppService(tmp_path / "saved-app", manager, workspace=tmp_path)
                saved = app._new_session({"title": "Synthetic lifecycle", "bundle": "anchors"})
                saved.update(copy.deepcopy(session))
                app.state["sessions"] = [saved]
                app._save()
                await app.close()
                manager = manager_for_fixture()
                app = AppService(tmp_path / "saved-app", manager, workspace=tmp_path)
                session = app._session(session["id"])
                assert session["selection"] == target and not session.get("pendingModelSelection")
        failed.clear()
        ended.clear()
        result = await manager.send(session, "Continue with the selected model.", "fresh", emit)
        assert result["accepted"] is True
        replacement = remember(manager)
        assert original.returncode == 0 and replacement.pid != original.pid
        assert session["selection"] == target
        if mode == "call-limit":
            await asyncio.wait_for(failed.wait(), 30)
            await asyncio.wait_for(ended.wait(), 20)
            terminal, detail = notice()
            assert terminal["input_ids"] == ["fresh"]
            assert detail.get("code") == ("uncounted_rebuild_paused" if journal_capable else "summary_work_paused"), json.dumps([
                data for kind, data in events if kind in {"runtime.error", "runtime.generation"}][-4:])
            assert ("Send a new message" in detail["guidance"] if journal_capable
                    else "Some new summary work may need to be done again." in detail["guidance"])
            assert "Completed summary progress is saved." not in detail["guidance"]
            expected_calls = 16
        else:
            completion = asyncio.create_task(finished.wait())
            failure_wait = asyncio.create_task(failed.wait())
            try:
                await asyncio.wait_for(asyncio.wait({completion, failure_wait}, return_when=asyncio.FIRST_COMPLETED), 30)
                if not finished.is_set():
                    await asyncio.wait_for(ended.wait(), 20)
                assert finished.is_set(), [data for kind, data in events if kind in {"runtime.error", "runtime.generation"}][-5:]
            finally:
                completion.cancel()
                failure_wait.cancel()
                await asyncio.gather(completion, failure_wait, return_exceptions=True)
            successes = [data for kind, data in events if kind == "runtime.generation"
                         and data.get("event") == "generation.finished" and "fresh" in data.get("input_ids", [])]
            assert len(successes) == 1 and successes[0]["input_ids"] == ["fresh"]
            expected_calls = 12
        target_requests = requests()[prior:]
        assert sum(row["summary"] for row in target_requests) == expected_calls
        assert sum(not row["summary"] for row in target_requests) == (0 if mode == "call-limit" else 1)
        assert checkpoint.read_bytes() == source
        assert (tmp_path / "native/context-recovery.json").exists() is journal_capable
        print("MODEL_CHANGE_LIFECYCLE", json.dumps({"mode": mode, "config": overlay,
            "summaryCalls": expected_calls, "foregroundCalls": int(mode != "call-limit"),
            "oldPid": original.pid, "newPid": replacement.pid, "inputId": "fresh"}))
    finally:
        release.touch()  # Release only this fixture's closing barrier, including on assertion failure.
        if app is not None:
            await app.close()
        else:
            await manager.close()
        assert all(process.returncode is not None for process in processes)
        # The real provider warns once per semantic summary about this fixture
        # model's reasoning setting. No other stderr line is expected.
        expected_warnings = {
            f"[PROVIDER] Ignoring 'reasoning_effort'='{effort}': model gpt-6.1-astra does not support reasoning."
            for effort in ("low", "high")}
        unexpected_stderr = [line for row in rows for line in row["stderr"]
                             if line.strip() not in expected_warnings]
        assert not unexpected_stderr, unexpected_stderr
        sentinels = [json.loads(path.read_text(encoding="utf-8"))
                     for path in tmp_path.glob("sentinels-*.json")]
        assert len(sentinels) == len(processes)
        assert sum(row["effects"] for row in sentinels) == 1
        assert all(row["unknown"] == 0 for row in sentinels)


@pytest.mark.parametrize("counter", [False, True], ids=["subscription-route", "counted-route"])
async def test_picker_change_preserves_original_failure_or_prepares_transition(tmp_path, monkeypatch, counter):
    """The subscription route has no request_budget; it never enters run_pending."""
    monkeypatch.setenv("AMPLIFIER_WEB_HOME", str(tmp_path / "home"))
    app = AppService(tmp_path / "app", workspace=tmp_path)
    app.management = Management(app)
    await app.dispatch("session.create", {"bundle": "anchors"})
    saved = app._session()
    wire = RecoveryWire()
    try:
        async with ordinary_recovery_case(tmp_path / "native", wire, live=True,
                selection={"instance": "openai", "model": "gpt-6.1-sol", "effort": "high"},
                provider_config={"base_url": "https://offline.invalid/v1"}) as case:
            # Retain the actual provider, SDK, context, and loop. This models the
            # subscription provider's absent counter, not a failing count service.
            if not counter:
                case.raw.request_budget = None
            case.raw.supports_native_compaction = lambda: False
            worker = Worker()
            worker.session, worker.runtime, worker.controls = case.session, case.runtime, case.controls
            worker.activation_gate, worker.activation = case.gate, case.activation
            worker.start_config = {"interruptionRevision": 0}
            publications = []
            case.runtime.capture_activation = case.gate.current
            case.runtime.observer = worker.observe
            monkeypatch.setattr("amplifier_web.runtime_worker.publish", publications.append)
            coord = case.session.coordinator
            coord.register_capability("web.context_transition.input", worker.transition_input)
            coord.register_capability("web.provider_catalog", {"connectionKeys": {"openai": "same-account"}})
            failures = []
            retaining = coord.get_capability("context.request_retention")
            async def observe_retention(**kwargs):
                try:
                    return await retaining(**kwargs)
                except Exception as error:
                    failures.append(error)
                    raise
            coord.register_capability("context.request_retention", observe_retention)
            worker.capture_manager_failures()
            token = case.gate.bind(case.activation)
            try:
                worker.execution = asyncio.create_task(case.session.execute(""))
            finally:
                case.gate.reset(token)

            async def send(identity, text):
                before = case.runtime.sequence
                await worker._command_serial({"op": "send", "id": "command-" + identity,
                    "input_id": identity, "text": text, "interruptionRevision": 0})
                return await case.runtime.wait_for(lambda event:
                    event["type"] in {"generation.finished", "generation.failed"}
                    and event.get("sequence", 0) > before and identity in event.get("input_ids", []),
                    timeout=10)

            try:
                assert (await send("seed", "SEED-EFFECT: preserve ORBIT."))["type"] == "generation.finished"
                await append_recovery_evidence(case.context, [str(i) for i in range(12)])
                assert (await send("source", "Establish source checkpoint."))["type"] == "generation.finished"
                await case.checkpoint()
                # The counted route prepares the transition from an old note that
                # predates the connection-origin proof. Without a counter such a
                # note travels with the change (contracts/model-request-recovery.v1.md),
                # while a proof that does not match the selected connection must
                # not: that is the refusal the subscription route preserves.
                # Keep the real Context format and recompute its checksum.
                from amplifier_web.context_continuity import digest
                record = json.loads(case.adapter.path.read_bytes())
                assert record["summary"]
                if counter:
                    record.pop("unifiedPortableOrigin", None)
                else:
                    record["unifiedPortableOrigin"] = "0" * 64
                record["sha256"] = digest({key: value for key, value in record.items() if key != "sha256"})
                case.adapter.path.write_text(json.dumps(record), encoding="utf-8")
                case.adapter._accepted_record = copy.deepcopy(record)
                original = case.adapter.path.read_bytes()
                target = {"instance": "openai", "model": "gpt-6.1-astra", "effort": "high"}
                monkeypatch.setattr("amplifier_web.provider_catalog.configured_binding", lambda *a, **kw: "same-account")
                await app.dispatch("conversation.configure", {
                    "sessionId": saved["id"], "selection": target, "expectedRevision": 0})
                assert saved["pendingModelSelection"] == target

                manager = RuntimeManager()
                manager.start = AsyncMock()  # The already mounted process is lent to the host transport.
                async def control(sid, operation, arguments, **kwargs):
                    return await case.controls.perform(operation, arguments)
                manager.control = control
                await manager._start_for_input(copy.deepcopy(saved), app.on_runtime_event)
                assert coord.get("orchestrator").root_provider.selection == target
                before = len(wire.completions)
                wire.reducing_models.add(target["model"])
                terminal = await send("target", "Continue with the selected model.")
                if counter:
                    assert terminal["type"] == "generation.finished"
                    assert case.adapter.recovery_status()["state"] == "committed"
                    assert wire.completions[-1]["model"] == target["model"]
                    assert len(wire.completions) == before + 1
                    assert wire.effects == 1 and wire.unknown_invocations == 0
                    return
                assert terminal["type"] == "generation.failed"
                assert terminal["error_type"] == "CompactionError"
                assert failures[-1].code == "model_transition_required"
                assert terminal["error_code"] == "model_transition_required"
                assert not case.adapter.recovery_path.exists()
                assert case.adapter.path.read_bytes() == original
                assert len(wire.completions) == before
                canonical = copy.deepcopy(await case.context.get_messages())
                with pytest.raises(RuntimeError, match="Execution failed: ManagerTurnError"):
                    await asyncio.wait_for(worker.execution, 5)
                from amplifier_web.session_health import generation_failure, terminal_exception_failure
                capture = next(row["terminalFailure"] for row in publications if row.get("terminalFailure"))
                detail = terminal_exception_failure({
                    "id": case.session.session_id, "status": "error",
                    "generations": [{**terminal, "event": terminal["type"]}],
                    "failure": {**generation_failure(terminal),
                        "generationId": terminal["generation_id"], "inputIds": terminal["input_ids"]},
                }, capture)
                assert detail["code"] == "model_transition_required"
                assert "model you chose" in detail["summary"]
                assert "previous model, select that model and connection" in detail["guidance"]
                # Feed the real worker's JSON-lines through the host reader and
                # saved UI projection, not just the pure formatting function.
                stdout = asyncio.StreamReader()
                stdout.feed_data(b"".join((json.dumps(row) + "\n").encode() for row in publications))
                stdout.feed_eof()
                class Process:
                    returncode = 0
                    async def wait(self):
                        return 0
                process = Process()
                process.stdout = stdout
                ready = asyncio.get_running_loop().create_future()
                ready.set_result({})
                row = {"process": process, "ready": ready, "pending": {}, "closing": False,
                       "inflight": set(),
                       "runtimeOwnerId": "fixture-process", "runtime_id": case.session.session_id,
                       "inputId": "target", "emit": app.on_runtime_event}
                manager.workers[saved["id"]] = row
                await manager._read(saved["id"], row)
                receipt = await app.dispatch("session.inspect", {"id": saved["id"]})
                assert receipt["result"]["failure"]["code"] == "model_transition_required"
                assert receipt["result"]["failure"]["summary"] == detail["summary"]
                assert next(event for event in app._session(saved["id"])["generations"]
                            if event["event"] == "generation.failed")["error_code"] == "model_transition_required"
                await app.close()
                app = AppService(tmp_path / "app", workspace=tmp_path)
                reopened = await app.dispatch("session.inspect", {"id": saved["id"]})
                assert reopened["result"]["failure"] == receipt["result"]["failure"]
            finally:
                if not worker.execution.done() and not case.runtime.closed:
                    from amplifier_module_loop_live.runtime import Input
                    await case.runtime.submit(Input("stop", activation=case.activation))
                    await asyncio.wait_for(worker.execution, 5)
        if not counter:
            # The failed loop is closed. A new mount gets the same canonical
            # messages, checkpoint and selected B, not a cleared checkpoint.
            interrupted_hashes = []
            for phase in ("fresh", "summary-interrupted", "after-interruption"):
                # The completed-rebuild case is independent of the interrupted
                # job. The latter two phases share exactly one saved journal.
                directory = tmp_path / ("native" if phase == "fresh" else "interrupted")
                if phase == "summary-interrupted":
                    directory.mkdir()
                    (directory / "context-checkpoint.json").write_bytes(original)
                before = (len(wire.summaries), len(wire.completions), wire.effects)
                async with ordinary_recovery_case(directory, wire, canonical, live=True,
                    selection=target, provider_config={"base_url": "https://offline.invalid/v1"}) as cold:
                    cold.raw.request_budget = None
                    cold.raw.supports_native_compaction = lambda: False
                    assert cold.context.summary is None
                    assert cold.adapter.path.read_bytes() == original
                    new_worker = Worker()
                    new_worker.session, new_worker.runtime, new_worker.controls = cold.session, cold.runtime, cold.controls
                    new_worker.activation_gate, new_worker.activation = cold.gate, cold.activation
                    new_worker.start_config = {"interruptionRevision": 0}
                    cold.runtime.capture_activation = cold.gate.current
                    cold.runtime.observer = new_worker.observe
                    coord = cold.session.coordinator
                    coord.register_capability("web.context_transition.input", new_worker.transition_input)
                    coord.register_capability("web.provider_catalog", {"connectionKeys": {"openai": "same-account"}})
                    cold_errors = []
                    cold_retaining = coord.get_capability("context.request_retention")
                    async def observe_cold_retention(**kwargs):
                        try:
                            return await cold_retaining(**kwargs)
                        except Exception as error:
                            cold_errors.append({"type": type(error).__name__, "code": getattr(error, "code", None)})
                            raise
                    coord.register_capability("context.request_retention", observe_cold_retention)
                    await cold.controls.restore(selection_override={**target, "expectedConnectionKey": "same-account"})
                    if not cold.controls.selection_revision:
                        await cold.controls.perform("provider.select", {**target, "expectedConnectionKey": "same-account"})
                    transport = wire.transport
                    requests = []
                    async def observe_original(request):
                        import httpx
                        assert cold.adapter.path.read_bytes() == original
                        body = json.loads(request.content)
                        summary = (request.url.path.endswith("/responses") and not body.get("tools")
                                   and "Prepare a factual continuation note" in str(body.get("instructions")))
                        if phase == "summary-interrupted" and summary and requests:
                            raise httpx.ConnectError("Synthetic connection loss", request=request)
                        prior_summaries = len(wire.summaries)
                        response = await transport(request)
                        if len(wire.summaries) > prior_summaries:
                            requests.append(digest(body))
                        return response
                    monkeypatch.setattr(cold.raw.client._client._transport, "handler", observe_original)
                    token = cold.gate.bind(cold.activation)
                    try:
                        new_worker.execution = asyncio.create_task(cold.session.execute(""))
                    finally:
                        cold.gate.reset(token)
                    try:
                        await new_worker._command_serial({"op": "send", "id": "command-" + phase,
                            "input_id": "input-" + phase, "text": "Continue with the selected model.",
                            "interruptionRevision": 0})
                        terminal = await cold.runtime.wait_for(lambda event:
                            event["type"] in {"generation.finished", "generation.failed"}, timeout=10)
                        print("COLD_EXPERIMENT", json.dumps({
                            "phase": phase, "terminal": terminal["type"], "code": terminal.get("error_code"),
                            "summaryCalls": len(wire.summaries) - before[0],
                            "foregroundCalls": len(wire.completions) - before[1],
                            "contextErrors": cold_errors,
                            "effects": wire.effects, "checkpointChanged": cold.adapter.path.read_bytes() != original,
                            "repeatedConfirmedRequests": len(set(requests) & set(interrupted_hashes))}))
                        assert wire.effects == before[2] == 1 and wire.unknown_invocations == 0
                        journal_capable = bool(coord.get_capability("context.summary_journal.version"))
                        assert cold.adapter.recovery_path.exists() is journal_capable
                        assert cold.adapter.path.read_bytes() == original
                        if phase == "summary-interrupted":
                            assert terminal["type"] == "generation.failed"
                            assert len(requests) == 1 and len(wire.completions) == before[1]
                            interrupted_hashes = requests[:]
                            canonical = copy.deepcopy(await cold.context.get_messages())
                            with pytest.raises(RuntimeError, match="Execution failed"):
                                await asyncio.wait_for(new_worker.execution, 5)
                        else:
                            assert terminal["type"] == "generation.finished"
                            assert len(wire.completions) == before[1] + 1
                            assert len(requests) == (11 if journal_capable and phase == "after-interruption" else 12)
                            if phase == "after-interruption":
                                # Restart alone loses the unjournaled paid prefix.
                                # Therefore it cannot meet the repair's no-rebuy rule.
                                assert bool(set(requests) & set(interrupted_hashes)) is not journal_capable
                    finally:
                        if not new_worker.execution.done() and not cold.runtime.closed:
                            from amplifier_module_loop_live.runtime import Input
                            await cold.runtime.submit(Input("stop", activation=cold.activation))
                        await asyncio.gather(new_worker.execution, return_exceptions=True)
    finally:
        await app.close()