"""Host input/approval boundaries; deterministic tests do not claim model efficacy."""
import asyncio
import copy
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, call

import pytest

from amplifier_operations.coordination import peer_input
from amplifier_web.collaboration_input import admit, steer
from amplifier_web.runtime import RuntimeManager, normalize_event
from amplifier_web.runtime_worker import Worker


@pytest.fixture
def input_type(monkeypatch):
    # The separate installed-runtime test below checks real Input and submission.
    def command(kind, text, **kwargs):
        return SimpleNamespace(kind=kind, text=text, **kwargs)
    monkeypatch.setitem(sys.modules, "amplifier_module_loop_live.runtime",
                        SimpleNamespace(Input=command))


@pytest.fixture
def boundary():
    task = {"id": "task", "revision": 2}
    outcome = {"accepted": True, "inputId": "peer-input",
               "generationId": "generation-1", "disposition": "queued"}
    capability = {"version": 1, "mode": "request_boundary", "cancellable": False,
                  "submit": AsyncMock(return_value=outcome)}
    capabilities = {"live.steering": capability}
    coordinator = SimpleNamespace(session_state={}, get_capability=capabilities.get)
    controls = SimpleNamespace(coordinator=coordinator,
        tasks=SimpleNamespace(record=Mock(return_value=task),
                              continuation_allowed=AsyncMock(return_value=True)),
        require_idle=Mock(side_effect=ValueError("The recipient is busy")))
    runtime = SimpleNamespace(generation={"id": "generation-1"}, closed=False,
                              max_input_chars=200_000, submit=AsyncMock(return_value="peer-input"))
    args = {"inputId": "peer-input", "grantId": "grant", "taskId": "task",
            "taskRevision": 2, "targetGenerationId": "generation-1",
            "text": "Forged caller text", "peerEnvelope": {"senderSessionId": "forged"}}
    message = {"inputOrigin": "peer", "text": "Host-saved correction",
               "peerEnvelope": {"requestId": "peer-input", "grantId": "grant",
                                "senderSessionId": "actual-peer", "recipientSessionId": "recipient"}}
    permission = {"admitted": True, "message": message}
    return SimpleNamespace(controls=controls, runtime=runtime, args=args, task=task,
        capability=capability, capabilities=capabilities, message=message,
        permission=permission, authorize=AsyncMock(return_value=permission),
        epoch=[0], activation=object())


async def steering(b):
    return await steer(b.controls, b.runtime, b.args, b.activation, b.authorize,
                       stop_epoch=lambda: b.epoch[0])


@pytest.mark.parametrize("change", ["none", "forged", "revoked", "budget", "stop"])
async def test_resume_permission_is_host_owned_rechecked_and_keeps_saved_budget(boundary, input_type, change):
    b = boundary
    b.controls.require_idle.side_effect = None
    b.task.update(status="paused", maxTurns=5, goalState={"turns_used": 4})
    b.args["humanResume"] = True  # Caller claims never grant the exception.
    b.permission["humanResume"] = change != "forged"
    b.controls.tasks.continuation_allowed = AsyncMock(
        side_effect=lambda **kw: kw.get("resume") is True)
    calls = 0
    async def authorize(args):
        nonlocal calls
        calls += 1
        if calls == 2:
            if change == "revoked": b.permission["humanResume"] = False
            elif change == "budget": b.task["goalState"]["turns_used"] = 5
            elif change == "stop": b.epoch[0] += 1
        return b.permission
    result = await admit(b.controls, b.runtime, b.args, None, authorize, lambda: b.epoch[0])
    assert result["accepted"] is (change == "none")
    assert b.runtime.submit.await_count == (1 if change == "none" else 0)
    assert b.task["status"] == "paused"


async def test_positive_steer_uses_host_envelope_and_exact_capability_not_idle_submit(boundary, input_type):
    b = boundary
    result = await steering(b)
    assert result == {"accepted": True, "supported": True, "inputId": "peer-input",
                      "generationId": "generation-1", "disposition": "queued",
                      "mode": "steer", "completed": False}
    command, generation = b.capability["submit"].call_args.args
    assert (command.kind, command.id, generation) == ("steer", "peer-input", "generation-1")
    assert command.activation is b.activation
    assert command.text == peer_input(b.message["peerEnvelope"], b.message["text"])
    assert "Forged caller" not in command.text and "forged" not in command.text
    assert b.authorize.await_args_list == [call(b.args), call(b.args)]
    b.controls.require_idle.assert_not_called()
    b.runtime.submit.assert_not_awaited()


@pytest.mark.parametrize("when", [1, 2])
@pytest.mark.parametrize("change", [
    "generation", "finished", "closed", "task", "revision", "cap",
    "guard", "stop", "unsupported", "revoked", "input-limit",
])
async def test_steer_rechecks_after_each_host_authorization(boundary, input_type, when, change):
    b = boundary
    count = 0
    async def authorize(args):
        nonlocal count
        count += 1
        if count == when:
            if change == "generation":
                b.runtime.generation = {"id": "new-generation"}
            elif change == "finished":
                b.runtime.generation = None
            elif change == "closed":
                b.runtime.closed = True
            elif change == "task":
                b.task["id"] = "new-task"
            elif change == "revision":
                b.task["revision"] += 1
            elif change == "cap":
                b.controls.coordinator.session_state["goal"] = {"cap": 1, "turns_used": 1}
            elif change == "guard":
                b.controls.tasks.continuation_allowed.return_value = False
            elif change == "stop":
                b.epoch[0] += 1
            elif change == "unsupported":
                b.capability["mode"] = "unavailable"
            elif change == "revoked":
                return {"admitted": False, "reason": "Grant revoked"}
            else:
                b.runtime.max_input_chars = 1
        return b.permission
    b.authorize = AsyncMock(side_effect=authorize)
    result = await steering(b)
    assert not result["accepted"] and result["effect"] == "none"
    assert result["supported"] is (change != "unsupported")
    b.capability["submit"].assert_not_awaited()
    b.runtime.submit.assert_not_awaited()
    b.controls.require_idle.assert_not_called()


@pytest.mark.parametrize("change", ["generation", "revision", "cap", "stop", "capability"])
async def test_steer_rechecks_after_awaited_continuation_guard(boundary, input_type, change):
    b = boundary
    async def allowed():
        if change == "generation":
            b.runtime.generation = None
        elif change == "revision":
            b.task["revision"] += 1
        elif change == "cap":
            b.controls.coordinator.session_state["goal"] = {"cap": 2, "turns_used": 2}
        elif change == "stop":
            b.epoch[0] += 1
        else:
            b.capabilities.clear()
        return True
    b.controls.tasks.continuation_allowed = AsyncMock(side_effect=allowed)
    result = await steering(b)
    assert not result["accepted"] and result["effect"] == "none"
    b.capability["submit"].assert_not_awaited()


@pytest.mark.parametrize("capability", [
    None, True, {}, {"version": True, "mode": "request_boundary", "submit": lambda: None},
    {"version": 2, "mode": "request_boundary", "submit": lambda: None},
    {"version": 1, "mode": "native", "submit": lambda: None},
    {"version": 1, "mode": "request_boundary", "submit": None},
])
async def test_unsupported_capabilities_have_no_host_or_native_effect(boundary, capability):
    b = boundary
    b.capabilities["live.steering"] = capability
    result = await steering(b)
    assert result["supported"] is False and result["effect"] == "none"
    b.authorize.assert_not_awaited()
    b.runtime.submit.assert_not_awaited()


@pytest.mark.parametrize("target", [None, "", True, "x" * 129])
async def test_steer_requires_bounded_generation_anchor(boundary, target):
    boundary.args["targetGenerationId"] = target
    assert not (await steering(boundary))["accepted"]
    boundary.authorize.assert_not_awaited()
    boundary.capability["submit"].assert_not_awaited()


async def test_uncertain_steering_submission_is_not_replayed_or_mislabelled_no_effect(boundary, input_type):
    b = boundary
    b.capability["submit"].side_effect = RuntimeError("Acknowledgement lost")
    with pytest.raises(RuntimeError, match="Acknowledgement lost"):
        await steering(b)
    assert b.capability["submit"].await_count == 1
    b.runtime.submit.assert_not_awaited()


@pytest.mark.parametrize("outcome", [None, "unconfirmed"])
async def test_malformed_steering_response_is_unknown_not_no_effect(boundary, input_type, outcome):
    b = boundary
    b.capability["submit"].return_value = outcome
    with pytest.raises(RuntimeError, match="unknown admission outcome"):
        await steering(b)
    assert b.capability["submit"].await_count == 1
    b.runtime.submit.assert_not_awaited()


async def test_queue_continuation_keeps_peer_shape_and_ordinary_idle_mode(boundary, input_type):
    b = boundary
    b.runtime.generation = None
    b.controls.require_idle = Mock()
    b.message["peerEnvelope"]["replyToRequestId"] = "dependency-request"
    b.message["text"] = "A declared result is ready; verify its artifact before using it."
    result = await admit(b.controls, b.runtime, b.args, b.activation, b.authorize,
                         stop_epoch=lambda: b.epoch[0])
    assert result == {"accepted": True, "inputId": "peer-input", "mode": "queue", "completed": False}
    command = b.runtime.submit.call_args.args[0]
    assert command.kind == "user" and command.activation is b.activation
    assert command.text == peer_input(b.message["peerEnvelope"], b.message["text"])
    assert b.message["inputOrigin"] == "peer"
    assert b.controls.require_idle.call_count == 2 and b.authorize.await_count == 2
    b.capability["submit"].assert_not_awaited()


@pytest.mark.parametrize("when", [1, 2])
@pytest.mark.parametrize("busy", ["generation", "queued_inputs"])
async def test_queue_native_busy_race_waits_without_submitting(boundary, when, busy):
    from amplifier_web.runtime_controls import RuntimeControls

    b = boundary
    b.runtime.generation, b.runtime.queued_inputs = None, 0
    b.controls.runtime = b.runtime
    b.controls.coordinator.get = lambda name: None
    b.controls.require_idle = lambda: RuntimeControls.require_idle(b.controls)
    calls = 0
    async def authorize(args):
        nonlocal calls
        calls += 1
        if calls == when:
            setattr(b.runtime, busy, {"id": "notification"} if busy == "generation" else 1)
        return b.permission
    result = await admit(b.controls, b.runtime, b.args, b.activation, authorize,
                         stop_epoch=lambda: b.epoch[0])
    assert result["accepted"] is False and result["effect"] == "none"
    assert result["waitingForBoundary"] is True
    assert calls == when
    b.runtime.submit.assert_not_awaited()
    b.capability["submit"].assert_not_awaited()


@pytest.mark.parametrize("change", ["none", "forged", "revoked", "stop", "budget", "revision", "oversize"])
async def test_blocked_peer_permission_is_host_bound_rechecked_and_charged(boundary, input_type, change):
    b = boundary
    b.controls.require_idle = Mock()
    b.task.update(status="blocked", maxTurns=2, goalState={"turns_used": 1})
    b.args["blockedTaskInput"] = True  # An RPC caller's flag is not authority.
    b.permission["blockedTaskInput"] = change != "forged"
    b.controls.tasks.continuation_allowed.return_value = False
    b.controls.tasks.peer_input_allowed = AsyncMock(return_value=True)
    b.controls.tasks.reserve_peer_input = Mock()
    if change == "oversize":
        b.runtime.max_input_chars = 1
    calls = 0
    async def authorize(args):
        nonlocal calls
        calls += 1
        if calls == 2:
            if change == "revoked": b.permission["blockedTaskInput"] = False
            elif change == "stop": b.epoch[0] += 1
            elif change == "budget": b.task["goalState"]["turns_used"] = 2
            elif change == "revision": b.task["revision"] += 1
        return b.permission
    answer = await admit(b.controls, b.runtime, b.args, None, authorize, lambda: b.epoch[0])
    assert answer["accepted"] is (change == "none")
    assert b.runtime.submit.await_count == (1 if change == "none" else 0)
    assert b.controls.tasks.reserve_peer_input.call_count == (1 if change == "none" else 0)
    assert b.task["status"] == "blocked"
    assert b.controls.coordinator.session_state == {}


@pytest.mark.parametrize("change", ["stop", "guard", "cap", "revision", "busy", "revoked"])
async def test_queue_final_boundary_cannot_bypass_stop_budget_or_task(boundary, input_type, change):
    b = boundary
    b.controls.require_idle = Mock()
    count = 0
    async def authorize(args):
        nonlocal count
        count += 1
        if count == 2:
            if change == "stop":
                b.epoch[0] += 1
            elif change == "guard":
                b.controls.tasks.continuation_allowed.return_value = False
            elif change == "cap":
                b.controls.coordinator.session_state["goal"] = {"cap": 1, "turns_used": 1}
            elif change == "revision":
                b.task["revision"] += 1
            elif change == "busy":
                b.controls.require_idle.side_effect = ValueError("User input won admission")
            else:
                return {"admitted": False, "reason": "Grant revoked"}
        return b.permission
    result = await admit(b.controls, b.runtime, b.args, b.activation, authorize,
                         stop_epoch=lambda: b.epoch[0])
    assert not result["accepted"]
    assert (result.get("waitingForBoundary") is True) is (change == "busy")
    b.runtime.submit.assert_not_awaited()


async def test_installed_runtime_steering_dictionary_contract_and_stale_anchor(boundary):
    live = pytest.importorskip("amplifier_module_loop_live.runtime")
    if not hasattr(live.Runtime, "submit_steering"):
        pytest.skip("Installed loop-live predates the anchored steering contract")
    b = boundary
    b.runtime = live.Runtime(session_id="recipient")
    b.runtime.anchored_steering_mode = "request_boundary"
    b.runtime.generation = {"id": "generation-1", "input_ids": [], "accepted_input_ids": []}
    b.capability["submit"] = b.runtime.submit_steering
    result = await steering(b)
    assert result["accepted"] and result["disposition"] == "queued"
    command = b.runtime.inbox.get_nowait()[1]
    assert isinstance(command, live.Input) and command.target_generation_id == "generation-1"
    assert command.activation is b.activation
    assert command.text == peer_input(b.message["peerEnvelope"], b.message["text"])
    await b.runtime.emit("steering.held", input_id="peer-input",
                         target_generation_id="generation-1", reason="generation-ended")
    assert b.runtime.steering_outcomes["peer-input"]["disposition"] == "held"
    b.runtime.generation = None
    with pytest.raises(ValueError, match="no longer active"):
        await b.runtime.submit_steering(live.Input("steer", "Stale", id="stale"), "generation-1")
    assert b.runtime.inbox.empty() and "stale" not in b.runtime.accepted


@pytest.mark.parametrize("kind", [
    "steering.accepted", "steering.applied", "steering.held", "steering.unknown",
    "steering.pending", "steering.failed", "native.outcome_unknown",
])
def test_steering_normalization_keeps_anchor_and_disposition(kind):
    fields = {"input_id": "request", "target_generation_id": "target",
              "generation_id": "actual", "disposition": "held",
              "accepted": True, "reason": "generation-ended", "execution_replayed": False}
    assert normalize_event({"type": kind, **fields, "private_payload": "omit"}, "recipient") == (
        "runtime.steering", {"sessionId": "recipient", "event": kind, **fields})


async def test_manager_steer_uses_two_guards_and_normal_admission_without_start(boundary):
    manager = RuntimeManager()
    manager.workers["recipient"] = {"process": SimpleNamespace(returncode=None)}
    manager._start_for_input = AsyncMock(side_effect=AssertionError("Must not start"))
    guard = Mock(return_value=None)
    pending = (object(), "operation", object())
    async def admit_command(sid, op, args):
        assert manager._locks[sid].locked()
        assert (sid, op, args) == ("recipient", "control", {
            "operation": "coordination.steer", "arguments": boundary.args})
        return pending
    manager._admit = AsyncMock(side_effect=admit_command)
    async def reply(*args, **kwargs):
        assert args == pending and not manager._locks["recipient"].locked()
        return {"accepted": True}
    manager._reply = AsyncMock(side_effect=reply)
    assert (await manager.collaboration_steer({"id": "recipient"}, boundary.args, guard, AsyncMock()))["accepted"]
    assert guard.call_count == 2
    manager._start_for_input.assert_not_awaited()


@pytest.mark.parametrize("reason", ["first", "second", "missing", "exited", "closing"])
async def test_manager_steer_refusal_does_not_revive_retired_or_submit(boundary, reason):
    manager = RuntimeManager()
    manager._retired["recipient"] = ({"id": "recipient"}, AsyncMock())
    if reason != "missing":
        manager.workers["recipient"] = {"process": SimpleNamespace(returncode=0 if reason == "exited" else None),
                                        "closing": reason == "closing"}
    manager._start_locked = AsyncMock(side_effect=AssertionError("Must not revive"))
    manager._admit = AsyncMock()
    guard = Mock(side_effect=["Revoked"] if reason == "first" else
                 [None, "Stopped"] if reason == "second" else [None, None])
    result = await manager.collaboration_steer({"id": "recipient"}, boundary.args, guard, AsyncMock())
    assert not result["accepted"] and result["effect"] == "none"
    manager._start_locked.assert_not_awaited()
    manager._admit.assert_not_awaited()


async def test_manager_approval_is_independent_of_admission_and_retains_idle_owner():
    manager = RuntimeManager()
    ready = asyncio.get_running_loop().create_future()
    ready.set_result({})
    row = {"process": SimpleNamespace(returncode=None), "idle": True,
           "pending": {}, "inflight": set(), "ready": ready}
    manager.workers["recipient"] = row
    manager._locks["recipient"] = asyncio.Lock()
    async def write(owner, command):
        assert owner is row
        if command["op"] == "coordination.approval":
            assert command["prompt"] == "Exact scoped approval"
            result = {"allowed": True}
        else:
            assert command["op"] == "approval" and command["decision"] == "allow"
            result = {"accepted": True}
        owner["pending"][command["id"]].set_result(result)
        owner["inflight"].discard(command["id"])
    manager._write = AsyncMock(side_effect=write)
    async with manager._locks["recipient"]:
        result = await asyncio.wait_for(manager.collaboration_approval("recipient", "Exact scoped approval"), 1)
    assert result == {"allowed": True} and row["idle"] is True and not row["pending"]
    assert (await manager.approval("recipient", "approval-id", "allow"))["accepted"]
    assert row["idle"] is True and not row["pending"]


async def test_worker_root_stamps_generation_and_strips_forged_approval_child_never_borrows_it():
    worker = Worker()
    def coordinator(session_id):
        capabilities = {}
        return SimpleNamespace(session_id=session_id, session_state={}, get_capability=capabilities.get,
                               register_capability=capabilities.__setitem__)
    root = coordinator("root")
    worker.session = SimpleNamespace(coordinator=root)
    worker.runtime = SimpleNamespace(generation={"id": "current", "input_ids": ["delivered"]})
    worker.context_inputs = ["delivered"]
    worker.context_bindings = {"delivered": {"clientId": "client"}}
    worker.bridge = AsyncMock(return_value={})
    forged = {"action": "coordination.grant", "args": {},
              "_runtimeSessionId": "forged-root", "_generationId": "forged-generation",
              "_coordinationApproval": {"allowed": True},
              "_inputBindings": [{"inputId": "undelivered", "clientId": "forged-client"}]}
    original = copy.deepcopy(forged)
    root_bridge = worker.app_access_bridge(root)
    await root_bridge("dispatch", forged)
    stamped = worker.bridge.call_args.args[1]
    assert stamped["_runtimeSessionId"] == "root" and stamped["_generationId"] == "current"
    assert stamped["_inputBindings"] == [{"inputId": "delivered", "clientId": "client"}]
    assert "_coordinationApproval" not in stamped and forged == original
    child_bridge = worker.app_access_bridge(coordinator("actual-child"))
    worker.runtime.generation = {"id": "later"}
    worker.context_inputs = ["later-input"]
    worker.context_bindings.clear()
    await child_bridge("dispatch", forged)
    child = worker.bridge.call_args.args[1]
    assert child["_runtimeSessionId"] == "actual-child"
    assert "_generationId" not in child and "_coordinationApproval" not in child
    assert child["_inputBindings"] == stamped["_inputBindings"]
    worker.runtime.generation = None
    await root_bridge("dispatch", forged)
    assert worker.bridge.call_args.args[1]["_generationId"] is None


async def test_worker_approval_question_and_human_answer_bypass_held_command_lock(monkeypatch):
    worker = Worker()
    worker.shared_handle, worker.activation_gate = handle, gate = object(), object()
    worker.bind_activation = Mock(side_effect=AssertionError("No owner mutation"))
    records, requested = [], asyncio.Event()
    def publish(data):
        records.append(data)
        if data.get("type") == "approval.requested":
            requested.set()
    monkeypatch.setattr("amplifier_web.runtime_worker.publish", publish)
    async with worker.command_lock:
        question = asyncio.create_task(worker.command({
            "op": "coordination.approval", "id": "question", "prompt": "Exact participants and modes"}))
        try:
            await asyncio.wait_for(requested.wait(), 1)
            approval = next(row for row in records if row.get("type") == "approval.requested")
            assert approval["options"] == ["allow", "deny"]
            await asyncio.wait_for(worker.command({"op": "approval", "id": "answer",
                "approval_id": approval["id"], "decision": "allow"}), 1)
            await asyncio.wait_for(question, 1)
        finally:
            if not question.done():
                question.cancel()
                await asyncio.gather(question, return_exceptions=True)
    assert {"op": "reply", "id": "question", "result": {"allowed": True}} in records
    assert not worker.approvals and worker.shared_handle is handle and worker.activation_gate is gate
    worker.bind_activation.assert_not_called()


@pytest.mark.parametrize("decision", ["deny", "expired", "unexpected"])
async def test_worker_approval_only_explicit_allow_is_positive(monkeypatch, decision):
    worker = Worker()
    worker.ask = AsyncMock(return_value=decision)
    records = []
    monkeypatch.setattr("amplifier_web.runtime_worker.publish", records.append)
    await worker.command({"op": "coordination.approval", "id": "question", "prompt": "Scoped grant"})
    worker.ask.assert_awaited_once_with("Scoped grant", ["allow", "deny"])
    assert records == [{"op": "reply", "id": "question", "result": {"allowed": False,
        **({"pending": True} if decision == "expired" else {})}}]


async def test_worker_approval_timeout_is_finite_pending_and_cleans_transient_approval_ui(monkeypatch):
    worker = Worker()
    records = []
    monkeypatch.setattr("amplifier_web.runtime_worker.publish", records.append)
    original_wait = asyncio.wait_for
    async def quick_expiry(awaitable, timeout):
        assert 0 < timeout <= 50
        return await original_wait(awaitable, .01)
    monkeypatch.setattr("amplifier_web.runtime_worker.asyncio.wait_for", quick_expiry)
    await worker.command({"op": "coordination.approval", "id": "question", "prompt": "Scoped grant"})
    assert not worker.approvals
    assert any(row.get("type") == "approval.resolved" and row["decision"] == "expired" for row in records)
    assert records[-1] == {"op": "reply", "id": "question", "result": {"allowed": False, "pending": True}}


async def test_worker_steering_bridge_runs_under_command_and_activation_ownership(monkeypatch, boundary):
    worker = Worker()
    worker.session, worker.execution, worker.shared_handle = object(), object(), object()
    worker.controls, worker.runtime, worker.activation = boundary.controls, boundary.runtime, boundary.activation
    worker.runtime.accepted = {}  # Native Runtime tracks admitted input identities.
    retained = worker.session, worker.shared_handle
    worker.bind_activation = Mock(return_value="bound-token")
    worker.activation_gate = SimpleNamespace(reset=Mock())
    worker.bridge = AsyncMock(return_value=boundary.permission)
    records = []
    monkeypatch.setattr("amplifier_web.runtime_worker.publish", records.append)
    async def adapter(controls, runtime, args, activation, authorize, stop_epoch):
        assert worker.command_lock.locked()
        assert (controls, runtime, args, activation) == (
            boundary.controls, boundary.runtime, boundary.args, boundary.activation)
        worker.bind_activation.assert_called_once()
        assert stop_epoch() == 0
        assert await authorize(args) == boundary.permission
        return {"accepted": True, "mode": "steer", "disposition": "queued"}
    monkeypatch.setattr("amplifier_web.collaboration_input.steer", adapter)
    await worker.command({"op": "control", "id": "operation", "operation": "coordination.steer",
                          "arguments": boundary.args})
    assert (worker.session, worker.shared_handle) == retained
    worker.bridge.assert_awaited_once_with("coordination.admit", boundary.args)
    assert worker.context_bindings[boundary.args['inputId']]['interruptionRevision'] == 0
    worker.activation_gate.reset.assert_called_once_with("bound-token")
    assert records == [{"op": "reply", "id": "operation",
                        "result": {"accepted": True, "mode": "steer", "disposition": "queued"}}]


async def test_unmounted_worker_steer_has_no_effect_or_new_owner(monkeypatch):
    worker = Worker()
    worker.bind_activation = Mock(side_effect=AssertionError("No owner"))
    records = []
    monkeypatch.setattr("amplifier_web.runtime_worker.publish", records.append)
    await worker.command({"op": "control", "id": "operation", "operation": "coordination.steer",
                          "arguments": {"targetGenerationId": "old"}})
    assert len(records) == 1 and not records[0]["result"]["accepted"]
    assert records[0]["result"]["effect"] == "none" and worker.shared_handle is None
    assert worker.session is None and worker.execution is None
    worker.bind_activation.assert_not_called()


async def test_checkpoint_anchor_uses_exact_native_index_and_root_generation(monkeypatch):
    from amplifier_operations.coordination import fingerprint
    from amplifier_web.automatic_history import display_identity
    rows = [{"role": "user", "content": "Input"},
            {"role": "assistant", "content": [{"type": "text", "text": "First "}, {"type": "text", "text": "second"}]}]
    context = SimpleNamespace(get_messages=AsyncMock(return_value=rows))
    capabilities = {"live.checkpoint": AsyncMock(return_value=rows)}
    coordinator = SimpleNamespace(session_id="native-root", get_capability=capabilities.get,
        register_capability=lambda name, value: capabilities.__setitem__(name, value), get=lambda name: context)
    worker = Worker()
    worker.session = SimpleNamespace(coordinator=coordinator)
    worker.runtime = SimpleNamespace(session_id="native-root", generation={"id": "generation"})
    worker.install_collaboration_checkpoint(coordinator)
    await capabilities["live.checkpoint"]()
    assert worker.collaboration_terminal == {
        "messageId": display_identity({"id": "native-root"}, 1, "assistant", "First \nsecond"),
        "nativeIndex": 1, "rootSessionId": "native-root", "generationId": "generation",
        "nativeText": "First \nsecond", "textDigest": fingerprint("First second")}
    events = []
    monkeypatch.setattr("amplifier_web.runtime_worker.publish", events.append)
    coordinator.get = lambda name: None
    worker.observe({"type": "generation.finished", "generation_id": "generation", "text": "First second"})
    assert events[0]["nativeTerminal"] == worker.collaboration_terminal
    worker.observe({"type": "generation.finished", "sessionId": "child", "rootSessionId": "native-root",
                    "generation_id": "child-generation", "text": "First second"})
    assert "nativeTerminal" not in events[-1]
    worker.context_inputs = ["root-input"]
    worker.observe({"type": "generation.started", "sessionId": "child", "rootSessionId": "native-root"})
    worker.observe({"type": "input.delivered", "sessionId": "child", "rootSessionId": "native-root", "input_id": "child-input"})
    assert worker.context_inputs == ["root-input"]

@pytest.mark.parametrize('change', ['progress', 'stop', 'new-task', 'pause-resume', 'budget'])
async def test_outcome_observation_admission_uses_current_task_authority(boundary, input_type, change):
    b = boundary
    b.runtime.generation = None
    b.controls.require_idle = Mock()
    b.task['continuationEpoch'] = 1
    b.args['taskContinuationEpoch'] = 1
    async def authorize(args):
        b.task['revision'] += 1
        if change == 'stop':
            b.epoch[0] += 1
        elif change == 'new-task':
            b.task['id'] = 'other'
        elif change == 'pause-resume':
            b.task['continuationEpoch'] = 3
        elif change == 'budget':
            b.controls.coordinator.session_state['goal'] = {'cap': 2, 'turns_used': 2}
        return b.permission
    b.authorize = AsyncMock(side_effect=authorize)
    result = await admit(b.controls, b.runtime, b.args, b.activation, b.authorize,
                         stop_epoch=lambda: b.epoch[0])
    assert result['accepted'] is (change == 'progress')
    assert b.runtime.submit.await_count == (1 if change == 'progress' else 0)
