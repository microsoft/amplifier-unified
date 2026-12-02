"""Actual Core/Foundation/Live children and Unified private native ownership.

Synthetic model replies make effects and teardown observable; no network calls.
"""
import asyncio
import copy
from dataclasses import dataclass
import importlib.util
from pathlib import Path
from types import SimpleNamespace

import pytest

pytest.importorskip("amplifier_core")
pytest.importorskip("amplifier_module_loop_streaming.suspension")
from amplifier_core import HookResult, ToolResult
from amplifier_core.message_models import ChatResponse, TextBlock, ToolCall
from amplifier_foundation.bundle import Bundle, BundleModuleResolver, PreparedBundle
from amplifier_foundation.session.shared_state import SharedSessionStore, SessionBusyError
from amplifier_module_loop_live.runtime import Input, Runtime
from amplifier_module_loop_streaming.suspension import ToolExecutionSuspended
from amplifier_module_tool_delegate import DelegateTool
from amplifier_web.execution_suspension import Suspension, read, save
from amplifier_web.host.children import install_children, cancel_saved_children
from amplifier_web.host.storage import SessionStore

pytestmark = pytest.mark.asyncio


class Provider:
    name = "fixture"
    config = {}

    def __init__(self):
        self.requests, self.responses = asyncio.Queue(), asyncio.Queue()

    def get_info(self):
        return SimpleNamespace(default_model="fixture")

    async def complete(self, request, **kwargs):
        await self.requests.put(request)
        return await self.responses.get()

    def parse_tool_calls(self, response):
        return response.tool_calls or []

    async def request(self):
        return await asyncio.wait_for(self.requests.get(), 3)

    async def reply(self, text="", calls=None):
        await self.responses.put(ChatResponse(content=[TextBlock(text=text)], tool_calls=calls))


class Effect:
    name = "effect"
    description = "Count one effect"
    input_schema = {"type": "object", "properties": {"authorization": {"type": "string"}}}

    def __init__(self):
        self.arguments = []

    async def execute(self, arguments):
        self.arguments.append(arguments)
        return ToolResult(success=True, output="effect completed")


@pytest.fixture
def fixture(tmp_path, monkeypatch):
    monkeypatch.setattr('amplifier_web.runtime_worker.publish', lambda event: None)
    return child_fixture(tmp_path, monkeypatch)


def child_fixture(tmp_path, monkeypatch):
    monkeypatch.setenv("AMPLIFIER_HOME", str(tmp_path / "amplifier"))
    monkeypatch.setenv("AMPLIFIER_SESSION_STATE_HOME", str(tmp_path / "ownership"))
    monkeypatch.setenv("AMPLIFIER_WEB_HOME", str(tmp_path / "app"))
    state = SimpleNamespace(home=tmp_path / "app", workspace=tmp_path,
        provider=Provider(), effect=Effect(), creations=[], completions=[], cleanups=[],
        teardown_entered=asyncio.Event(), teardown_release=asyncio.Event(), fail_cleanup=False)
    state.teardown_release.set()
    plan = {"session": {"orchestrator": {"module": "loop-live", "config": {"min_delay_between_calls_ms": 0}},
                        "context": {"module": "context-simple"}},
            "agents": {"worker": {"instruction": "Keep the worker's original instruction."}}}
    paths = {name: Path(importlib.util.find_spec("amplifier_module_" + name.replace("-", "_")).origin).parent
             for name in ("loop-live", "context-simple")}
    @dataclass
    class Prepared(PreparedBundle):
        async def create_session(self, **kwargs):
            session = await super().create_session(**kwargs)
            state.creations.append((session.session_id, kwargs.get("is_resumed", False)))
            await session.coordinator.mount("providers", state.provider, name="fixture")
            await session.coordinator.mount("tools", state.effect, name="effect")
            if kwargs.get("parent_id"):
                if getattr(state, "nested", False):
                    await session.coordinator.mount("tools", DelegateTool(session.coordinator,
                        {"features": {}, "settings": {"timeout": None}}), name="delegate")
                async def system_message(event, data):
                    await session.coordinator.get("context").add_message({
                        "role": "system", "content": "Native system history must survive the checkpoint."})
                    return HookResult()
                session.coordinator.hooks.register("prompt:submit", system_message)
                async def cleanup():
                    state.teardown_entered.set()
                    await state.teardown_release.wait()
                    if state.fail_cleanup:
                        raise RuntimeError("fixture teardown unconfirmed")
                    state.cleanups.append(session.session_id)
                session.coordinator.register_cleanup(cleanup)
            return session
    state.prepared = Prepared(copy.deepcopy(plan), BundleModuleResolver(paths),
                             Bundle(name="child-suspension-fixture", session=plan["session"], agents=plan["agents"]))
    state.store = SessionStore(tmp_path / "native-sessions")
    return state


async def start(state, *, identity='original-parent', binding=None, interruption_revision=lambda: 0):
    parent = await state.prepared.create_session(session_id=identity)
    held = await SharedSessionStore(state.workspace, parent.session_id).acquire_async(app="amplifier-unified")
    runtime = Runtime(parent.session_id)
    owner = Suspension(state.home, parent, runtime,
                       binding=binding or {"kind": "fixture", "revision": "immutable"},
                       interruption_revision=interruption_revision, check_writer=held.check, checkpoint=None)
    coordinator = parent.coordinator
    coordinator.register_capability("web.execution.suspension", owner)
    coordinator.register_capability("session.working_dir", str(state.workspace))
    coordinator.register_capability("web.history_workspace", str(state.workspace))
    delegate = DelegateTool(coordinator, {"features": {"return_contract": {"enabled": False}},
                                         "settings": {"timeout": None}})
    await coordinator.mount("tools", delegate, name="delegate")
    async def completed(event, data):
        state.completions.append(data)
        return HookResult()
    coordinator.hooks.register("delegate:agent_completed", completed)
    registry = await install_children(parent, state.prepared, runtime, state.store, None)
    return SimpleNamespace(parent=parent, runtime=runtime, owner=owner, held=held, children=registry,
                           delegate=coordinator.get("tools")["delegate"])


async def close(current):
    if hasattr(current, 'task'):
        if not current.task.done():
            current.task.cancel()
        await asyncio.gather(current.task, return_exceptions=True)
    await current.parent.cleanup()
    current.held.release()


async def start_live(state, provider, *, identity='original-parent', binding=None, authority=None):
    """Same real child/writer fixture, driven by the actual live parent loop."""
    from amplifier_foundation.session.activation import ActivationGate
    from amplifier_module_loop_live.job_store import JobStore
    from amplifier_web.runtime_worker import Worker
    current = await start(state, identity=identity, binding=binding,
                          interruption_revision=lambda: authority.stopped if authority else 0)
    coordinator = current.parent.coordinator
    await coordinator.mount('providers', provider, name='fixture')
    context = coordinator.get('context')
    previous = state.store.load(identity)
    if previous:
        await context.set_messages(previous[0])
    ledger = JobStore(state.store.directory(identity) / 'live-jobs')
    async def close_jobs():
        ledger.close()
    coordinator.register_cleanup(close_jobs)
    coordinator.register_capability('live.runtime', current.runtime)
    coordinator.register_capability('live.jobs', ledger)
    async def checkpoint(status='in_progress'):
        current.held.check()
        return state.store.save(identity, await context.get_messages(), {'status': status},
                                preserve_system=status == 'paused')
    coordinator.register_capability('live.checkpoint', checkpoint)
    current.owner.history_checkpoint = checkpoint
    worker = Worker()
    worker.session, worker.runtime, worker.shared_handle = current.parent, current.runtime, current.held
    worker.activation_gate = ActivationGate()
    worker.activation = worker.activation_gate.activate()
    worker.suspension = current.owner
    current.owner.quiescent = worker.idle
    current.owner.install()
    if getattr(state, 'app_access', False):
        # Production children use the worker's original assignment for both
        # request preparation and model admission, including after a remount.
        worker.start_config = {'interruptionRevision': 0, 'executionRevision': 0,
                               'configurationPendingRevision': 0}
        worker.context_bindings = {'original-input': {'clientId': 'original-browser', 'targets': []}}
        async def bridge(operation, arguments):
            state.app_requests.append((operation, copy.deepcopy(arguments)))
            return {'allowed': True, 'effectAuthorized': True, 'budgetRevision': 0} if operation in {'work.effect.check', 'capacity.admit'} else {}
        worker.bridge = bridge
        from amplifier_web.execution_events import ExecutionEvents
        from amplifier_web.runtime_controls import RuntimeControls
        worker.telemetry = ExecutionEvents(identity, lambda row: None)
        worker.controls = RuntimeControls(current.parent, current.runtime, worker.telemetry)
        worker.controls.capacity.admit = worker.admit_model
        worker.telemetry.admission_guard = worker.controls.capacity.guard
        worker.app_access_bridge(coordinator)
        worker.install_execution_observation()
    current.runtime.observer = worker.observe
    try:
        await worker.start_execution()
    except BaseException:
        current.task = worker.execution
        await close(current)
        raise
    current.task = worker.execution
    current.session, current.worker, current.ledger = current.parent, worker, ledger
    return current


async def finished_parent(state, current, provider, *, pause_at_completion=False):
    await current.runtime.submit(Input('user', 'original parent request', id='original-input'))
    await provider.request()
    await provider.reply(calls=[ToolCall(id='original-call', name='delegate', arguments={
        'agent': 'worker', 'instruction': 'original child request', 'context_depth': 'none', 'async': True})])
    await provider.request()
    await state.provider.request()
    if pause_at_completion:
        checkpoint = current.parent.coordinator.get_capability('live.checkpoint')
        async def finishing():
            await current.owner.request('maintenance', resume_after_handoff=True)
            return await checkpoint()
        current.parent.coordinator.register_capability('live.checkpoint', finishing)
    await provider.reply('Parent completed normally')
    finished = await current.runtime.wait_for(lambda event: event['type'] == 'generation.finished', 3)
    assert current.runtime.generation is None and finished['active_job_ids']
    return finished


async def test_worker_ready_waits_for_actual_between_turn_restore(fixture, monkeypatch):
    from amplifier_module_loop_live.orchestrator import BundleLiveOrchestrator
    from amplifier_web.runtime_controls import RuntimeControls
    state, provider = fixture, Provider()
    current = await start_live(state, provider)
    try:
        await current.runtime.wait_for(lambda event: event['type'] == 'session.ready', 3)
        await finished_parent(state, current, provider)
        await current.owner.request('maintenance', resume_after_handoff=True)
        await state.provider.reply(calls=[ToolCall(id='effect-call', name='effect', arguments={})])
        await current.runtime.wait_for(lambda event: event['type'] == 'session.suspended', 3)
        record = read(state.home, 'original-parent')
        assert record['envelope']['generation'] is record['envelope']['turn'] is None
        await current.runtime.release_paused('maintenance')
        await asyncio.wait_for(current.task, 3)
    finally:
        await close(current)

    entered, release = asyncio.Event(), asyncio.Event()
    mount = BundleLiveOrchestrator._mount_live_tools
    async def delayed_mount(loop, tools, coordinator):
        if coordinator.session_id == 'original-parent':
            entered.set()
            await release.wait()
        await mount(loop, tools, coordinator)
    monkeypatch.setattr(BundleLiveOrchestrator, '_mount_live_tools', delayed_mount)
    replacement = asyncio.create_task(start_live(state, provider))
    current = None
    try:
        await asyncio.wait_for(entered.wait(), 3)
        # The native execution exists, but its retained envelope is not restored.
        # This is the production worker-ready boundary, with no fixture wait.
        assert not replacement.done(), 'Worker was ready before native pause restoration'
        assert read(state.home, 'original-parent') == record
        assert not state.effect.arguments and provider.requests.empty()
        release.set()
        current = await asyncio.wait_for(replacement, 3)
        assert current.runtime.suspended is not None
        assert current.runtime.pause_epoch == 'maintenance'
        await RuntimeControls(current.session, current.runtime).perform(
            'execution.resume', {'epoch': 'maintenance'})
        request = await state.provider.request()
        assert str(request.messages).count('original child request') == 1
        assert state.effect.arguments == [{}] and provider.requests.empty()
        assert read(state.home, 'original-parent')['state'] == 'claimed'
        assert not any(event['type'] == 'generation.started' for event in current.runtime.events)
        await state.provider.reply('Child completed normally')
        await provider.request()
        await provider.reply('New report turn completed')
        await current.runtime.wait_for(lambda event: event['type'] == 'generation.finished', 3)
        assert read(state.home, 'original-parent')['state'] == 'completed'
        assert len(state.completions) == 1 and state.effect.arguments == [{}]
    finally:
        release.set()
        if current is None:
            current = await asyncio.wait_for(replacement, 3)
        await close(current)


@pytest.mark.parametrize('pause_at_completion', [False, True])
async def test_parent_completion_preserves_pause_for_actual_child(fixture, pause_at_completion):
    state, provider = fixture, Provider()
    current = await start_live(state, provider)
    try:
        finished = await finished_parent(state, current, provider, pause_at_completion=pause_at_completion)
        assert current.owner.can_pause()
        await current.owner.request('maintenance', resume_after_handoff=True)
        await state.provider.reply(calls=[ToolCall(id='effect-call', name='effect', arguments={})])
        await current.runtime.wait_for(lambda event: event['type'] == 'session.suspended', 3)
        record = read(state.home, 'original-parent')
        assert record['state'] == 'paused' and 'frame' not in record
        assert record['envelope']['turn'] is record['envelope']['generation'] is None
        assert len(record['children']) == 1 and len(record['envelope']['jobs']) == 1
        assert not state.effect.arguments and provider.requests.empty()
        await current.runtime.release_paused('maintenance')
        await asyncio.wait_for(current.task, 3)
    finally:
        await close(current)
    current = await start_live(state, provider)
    try:
        assert current.runtime.generation is None and provider.requests.empty()
        await current.runtime.resume_paused('maintenance')
        await current.runtime.resume_paused('maintenance')
        request = await state.provider.request()
        assert str(request.messages).count('original child request') == 1
        assert state.effect.arguments == [{}] and provider.requests.empty()
        assert read(state.home, 'original-parent')['state'] == 'claimed'
        assert not any(event['type'] == 'generation.started' for event in current.runtime.events)
        if not pause_at_completion:
            await current.owner.request('maintenance', resume_after_handoff=True)
            assert current.runtime.pause_epoch is None  # Repeated old receipt stays inert.
            sequence = current.runtime.sequence
            await current.owner.request('maintenance-2', resume_after_handoff=True)
            await state.provider.reply(calls=[ToolCall(id='second-effect-call', name='effect',
                arguments={'authorization': 'second effect'})])
            await current.runtime.wait_for(lambda event: event['type'] == 'session.suspended'
                                           and event['sequence'] > sequence, 3)
            assert state.effect.arguments == [{}]
            assert read(state.home, 'original-parent')['epoch'] == 'maintenance-2'
            await current.runtime.resume_paused('maintenance-2')
            await state.provider.request()
            assert state.effect.arguments == [{}, {'authorization': 'second effect'}]
            assert provider.requests.empty()
        await state.provider.reply('Child completed normally')
        request = await provider.request()
        assert str(request.messages).count('original parent request') == 1
        await provider.reply('New report turn completed')
        report = await current.runtime.wait_for(lambda event: event['type'] == 'generation.finished', 3)
        assert report['generation_id'] != finished['generation_id']
        assert 'original-input' not in report['input_ids']
        assert read(state.home, 'original-parent')['state'] == 'completed'
        assert len(state.completions) == 1
    finally:
        await close(current)


async def pause_app_child(state):
    provider = Provider()
    state.app_access, state.app_requests = True, []
    current = await start_live(state, provider)
    try:
        finished = await finished_parent(state, current, provider)
        await current.owner.request('maintenance', resume_after_handoff=True)
        await state.provider.reply(calls=[ToolCall(id='effect-call', name='effect', arguments={})])
        await current.runtime.wait_for(lambda e: e['type'] == 'session.suspended', 3)
        child_id = next(iter(current.children.rows))
        assert read(state.home, child_id)['state'] == 'paused'
        await current.runtime.release_paused('maintenance')
        await asyncio.wait_for(current.task, 3)
    finally:
        await close(current)
    return child_id, finished


@pytest.mark.parametrize('later_input', [False, True])
async def test_cold_child_resume_keeps_assignment_after_parent_turn_finished(fixture, later_input):
    state = fixture
    child_id, finished = await pause_app_child(state)
    original = read(state.home, child_id).get('assignment')
    # A cold mount constructs new provider instances; old instrumentation is run-bound.
    state.provider, provider = Provider(), Provider()
    current = await start_live(state, provider)
    try:
        assert current.runtime.generation is None
        await current.runtime.resume_paused('maintenance')
        try:
            await state.provider.request()
        except TimeoutError:
            pytest.fail(f'Original child did not reach the model: {current.ledger.rows}')
        child = current.children.sessions[child_id]
        origin = child.coordinator.get_capability('web.child_execution')()
        assert original is not None
        assert origin['generationId'] == finished['generation_id']
        assert origin['inputIds'] == ['original-input']
        assert current.runtime.generation is None
        assert not any(e['type'] == 'generation.started' for e in current.runtime.events)
        assert read(state.home, child_id)['assignment'] == original
        if later_input:
            current.worker.context_bindings = {'later-input': {'clientId': 'later-browser', 'targets': []}}
            await current.runtime.submit(Input('user', 'New parent work', id='later-input'))
            await provider.request()
            assert current.runtime.generation['id'] != origin['generationId']
        bridge = child.coordinator.get_capability('web.app_access.bridge')
        await bridge('context.prepare', {})
        assert state.app_requests[-1][1]['_childOrigin'] == origin
        assert state.app_requests[-1][1]['_inputBindings'] == [
            {'inputId': 'original-input', 'clientId': 'original-browser'}]
        # The real provider-admission guard reached the synthetic model with
        # this current run and original assignment, not a replacement input.
        admissions = [args['_childOrigin'] for operation, args in state.app_requests
                      if operation == 'capacity.admit' and args.get('_childOrigin', {}).get('runId') == origin['runId']]
        assert admissions == [origin]
        await state.provider.reply('Original child finished')
        await current.runtime.wait_for(lambda e: e['type'] == 'job.returned', 3)
        assert read(state.home, child_id)['state'] == 'completed'
    finally:
        await close(current)


@pytest.mark.parametrize('missing', ['assignment', 'installer', 'root'])
async def test_cold_child_missing_assignment_refuses_before_claim(fixture, missing):
    state = fixture
    child_id, _ = await pause_app_child(state)
    original = read(state.home, child_id)
    if missing == 'assignment':
        original.pop('assignment')  # A valid older native pause record.
    elif missing == 'root':
        original['assignment']['rootSessionId'] = 'another-root'
    save(state.home, child_id, original, lambda: None)
    state.provider, provider = Provider(), Provider()
    current = await start_live(state, provider)
    try:
        if missing == 'installer':
            current.parent.coordinator.register_capability('web.app_access.install', None)
        await current.runtime.resume_paused('maintenance')
        await current.runtime.wait_for(lambda e: e['type'] == 'job.returned', 3)
        assert read(state.home, child_id) == original
        assert not state.effect.arguments and state.provider.requests.empty()
        assert child_id not in current.children.rows
        assert 'assignment' in current.ledger.rows['original-call']['result'] or missing == 'installer'
        # The original job reports its refusal to the parent. It does not
        # poison a fresh turn or require replay of the unclaimed child frame.
        followup = await provider.request()
        assert 'original-call' in str(followup.messages)
        await provider.reply('Continue the task from the recorded child outcome')
        await current.runtime.wait_for(lambda e: e['type'] == 'generation.finished', 3)
        await current.runtime.submit(Input('user', 'New independent work', id='new-work'))
        fresh = await provider.request()
        assert 'New independent work' in str(fresh.messages)
        await current.owner.request('later-maintenance', resume_after_handoff=True)
        await provider.reply(calls=[ToolCall(id='new-effect', name='effect', arguments={})])
        await current.runtime.wait_for(lambda e: e['type'] == 'session.suspended'
                                       and e.get('epoch') == 'later-maintenance', 3)
        assert read(state.home, 'original-parent')['epoch'] == 'later-maintenance'
        assert read(state.home, child_id) == original
    finally:
        await close(current)


@pytest.mark.parametrize('change', ['writer', 'runtime', 'record', 'cancel', 'history', 'claim-reply'])
async def test_between_turn_claim_keeps_original_authority(fixture, change, monkeypatch):
    state, provider = fixture, Provider()
    current = await start_live(state, provider)
    try:
        await finished_parent(state, current, provider)
        await current.owner.request('maintenance', resume_after_handoff=True)
        await state.provider.reply(calls=[ToolCall(id='effect-call', name='effect', arguments={})])
        await current.runtime.wait_for(lambda event: event['type'] == 'session.suspended', 3)
        if change == 'writer':
            def refused():
                raise RuntimeError('Writer changed')
            current.owner.check_writer = refused
        elif change == 'runtime':
            current.owner.binding = {'kind': 'fixture', 'revision': 'different'}
        elif change == 'record':
            save(state.home, 'original-parent', {**current.owner.record, 'revision': 100}, current.held.check)
        elif change == 'cancel':
            current.runtime.stop_requested = True
        elif change == 'history':
            await current.parent.coordinator.get('context').add_message({'role': 'user', 'content': 'changed'})
        else:
            observe = current.runtime.observer
            def lost_ack(event):
                if event['type'] == 'session.execution_resumed':
                    raise RuntimeError('Resume reply lost')
                observe(event)
            current.runtime.observer = lost_ack
        if change == 'cancel':
            with pytest.raises(RuntimeError, match='changed'):
                await current.runtime.resume_paused('maintenance')
        else:
            await current.runtime.resume_paused('maintenance')
            with pytest.raises(RuntimeError):
                await asyncio.wait_for(current.task, 3)
        assert not state.effect.arguments and state.provider.requests.empty() and provider.requests.empty()
        assert current.owner.resumed_claim is None
        if change == 'claim-reply':
            assert read(state.home, 'original-parent')['state'] == 'claimed'
            with pytest.raises(ValueError, match='Another pause'):
                await current.owner.request('new-pause')
    finally:
        await close(current)


async def test_resumed_parent_frame_finishes_before_later_child_pause(fixture):
    state, provider = fixture, Provider()
    current = await start_live(state, provider)
    try:
        await current.runtime.submit(Input('user', 'original parent request', id='original-input'))
        await provider.request()
        await provider.reply(calls=[ToolCall(id='original-call', name='delegate', arguments={
            'agent': 'worker', 'instruction': 'original child request', 'context_depth': 'none', 'async': True})])
        await provider.request()
        await state.provider.request()
        await current.owner.request('root-turn')
        await provider.reply(calls=[ToolCall(id='parent-effect', name='effect',
            arguments={'authorization': 'parent effect'})])
        await state.provider.reply(calls=[ToolCall(id='first-effect', name='effect', arguments={})])
        await current.runtime.wait_for(lambda event: event['type'] == 'session.suspended', 3)
        assert current.owner.record['frame'] and current.runtime.generation is not None
        await current.runtime.resume_paused('root-turn')
        await state.provider.request()
        await provider.request()
        await provider.reply('Parent completed normally')
        await current.runtime.wait_for(lambda event: event['type'] == 'generation.finished', 3)
        assert current.owner.record['state'] == 'completed' and current.runtime.generation is None
        sequence = current.runtime.sequence
        await current.owner.request('children-only', resume_after_handoff=True)
        await state.provider.reply(calls=[ToolCall(id='second-effect', name='effect', arguments={})])
        await current.runtime.wait_for(lambda event: event['type'] == 'session.suspended'
                                      and event['sequence'] > sequence, 3)
        assert current.owner.record['envelope']['generation'] is None and 'frame' not in current.owner.record
        assert len(state.effect.arguments) == 2 and state.effect.arguments.count({}) == 1
        await current.runtime.resume_paused('children-only')
        await state.provider.request()
        assert len(state.effect.arguments) == 3 and state.effect.arguments.count({}) == 2
        assert provider.requests.empty()
        await state.provider.reply('Child completed normally')
        await provider.request()
        await provider.reply('New report completed')
        await current.runtime.wait_for(lambda event: event['type'] == 'generation.finished'
                                      and event['sequence'] > sequence, 3)
        assert current.owner.record['state'] == 'completed'
    finally:
        await close(current)


async def invoked(current, operation, *, call_id="original-call"):
    coordinator = current.parent.coordinator
    contexts = getattr(coordinator, "_tool_dispatch_contexts", None)
    if contexts is None:
        contexts = coordinator._tool_dispatch_contexts = {}
    task = asyncio.current_task()
    contexts[task] = {"tool_call_id": call_id, "parallel_group_id": getattr(current, "group_id", None)}
    try:
        return await operation()
    finally:
        contexts.pop(task, None)


async def begin_pause(state, current):
    task = asyncio.create_task(invoked(current, lambda: current.delegate.execute({
        "agent": "worker", "instruction": "Original child task", "context_depth": "none"})))
    request = asyncio.create_task(state.provider.request())
    done, _ = await asyncio.wait((task, request), return_when=asyncio.FIRST_COMPLETED)
    if task in done:
        request.cancel()
        await asyncio.gather(request, return_exceptions=True)
        raise AssertionError(f"Child ended before requesting a model: {await task}")
    await request
    request_pause(current)
    await state.provider.reply(calls=[ToolCall(id="effect-call", name="effect",
        arguments={"authorization": "legitimate tool argument, not a configuration credential"})])
    return task


def request_pause(current):
    current.runtime.pause_epoch = "parent-pause"
    if current.owner.record is None:
        current.owner.store({"version": 1, "state": "requested", "epoch": "parent-pause",
            "sessionId": current.parent.session_id, "revision": 1, "interruptionRevision": 0,
            "runtime": current.owner.binding, "children": []})


async def paused(state, current):
    task = await begin_pause(state, current)
    with pytest.raises(ToolExecutionSuspended) as result:
        await asyncio.wait_for(task, 3)
    continuation = result.value.continuation
    identity = continuation["child"]["sessionId"]
    assert current.children.rows[identity]["status"] == "paused"
    assert identity not in current.children.sessions
    assert state.cleanups == [identity]
    assert not state.effect.arguments and not state.completions
    current.children.assert_settled(current.parent.session_id)
    return continuation


async def test_actual_child_remount_preserves_original_call_frame_history_and_completion(fixture):
    state = fixture
    current = await start(state)
    current.group_id = "original-batch"
    continuation = await paused(state, current)
    identity = continuation["child"]["sessionId"]
    record = read(state.home, identity)
    assert record["state"] == "paused"
    assert record["frame"]["tool_calls"][0]["arguments"]["authorization"].startswith("legitimate")
    messages, metadata = state.store.load(identity)
    assert any(row["role"] == "system" for row in messages)
    assert metadata["tool_call_id"] == "original-call"
    await close(current)
    current = await start(state)
    current.group_id = "remaining-call-batch"
    try:
        task = asyncio.create_task(invoked(current, lambda: current.delegate.resume_execution(continuation)))
        await state.provider.request()
        assert len(state.effect.arguments) == 1
        assert read(state.home, identity)["state"] == "claimed"
        await state.provider.reply("Child finished its original task")
        result = await asyncio.wait_for(task, 3)
        assert result.success and result.output["session_id"] == identity
        assert read(state.home, identity)["state"] == "completed"
        assert state.completions[0]["parallel_group_id"] == "original-batch"
        assert len(state.completions) == 1
        assert state.creations[-1] == (identity, True)
        with pytest.raises(ValueError, match="changed or consumed"):
            await invoked(current, lambda: current.delegate.resume_execution(continuation))
        assert len(state.effect.arguments) == 1
    finally:
        await close(current)


async def test_native_child_adapter_preserves_ordinary_success(fixture):
    state = fixture
    current = await start(state)
    try:
        task = asyncio.create_task(invoked(current, lambda: current.delegate.execute({
            "agent": "worker", "instruction": "Complete normally", "context_depth": "none"})))
        await state.provider.request()
        await state.provider.reply("Ordinary child completion")
        result = await asyncio.wait_for(task, 3)
        identity = result.output["session_id"]
        assert result.success and result.output["response"] == "Ordinary child completion"
        assert current.children.rows[identity]["status"] == "completed"
        assert read(state.home, identity) is None
        assert len(state.completions) == 1 and state.cleanups == [identity]
    finally:
        await close(current)


async def test_error_after_captured_pause_remains_error_not_a_pause_receipt(fixture, monkeypatch):
    from amplifier_web.host.children import _ChildExecution
    original = _ChildExecution.execute

    async def fail_after_capture(self, *args, **kwargs):
        result = await original(self, *args, **kwargs)
        if self.suspended is not None:
            raise RuntimeError("Ordinary failure after checkpoint")
        return result

    monkeypatch.setattr(_ChildExecution, "execute", fail_after_capture)
    state = fixture
    current = await start(state)
    try:
        task = await begin_pause(state, current)
        result = await asyncio.wait_for(task, 3)
        identity = next(iter(current.children.rows))
        assert not result.success
        assert current.children.rows[identity]["status"] == "error"
        assert read(state.home, identity)["state"] == "cancelled"
        assert not state.effect.arguments and not state.completions
        assert state.cleanups == [identity]
    finally:
        await close(current)


async def test_unacknowledged_native_exception_never_becomes_a_paused_child(fixture, monkeypatch):
    from amplifier_module_loop_live.orchestrator import BundleLiveOrchestrator
    from amplifier_module_loop_streaming.suspension import ExecutionSuspended

    async def unacknowledged(*args, **kwargs):
        raise ExecutionSuspended({"id": "not-a-saved-frame"})

    monkeypatch.setattr(BundleLiveOrchestrator, "_execute_guarded_goal", unacknowledged)
    state = fixture
    current = await start(state)
    try:
        result = await invoked(current, lambda: current.delegate.execute({
            "agent": "worker", "instruction": "Original task", "context_depth": "none"}))
        identity = next(iter(current.children.rows))
        assert not result.success and current.children.rows[identity]["status"] == "error"
        assert read(state.home, identity) is None
        assert not state.effect.arguments and not state.completions
        assert state.cleanups == [identity]
    finally:
        await close(current)


async def test_cancel_during_native_child_execution_stays_cancelled(fixture):
    state = fixture
    current = await start(state)
    task = asyncio.create_task(invoked(current, lambda: current.delegate.execute({
        "agent": "worker", "instruction": "Original task", "context_depth": "none"})))
    try:
        await state.provider.request()
        identity = next(iter(current.children.rows))
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert current.children.rows[identity]["status"] == "cancelled"
        assert read(state.home, identity) is None
        assert not state.effect.arguments and not state.completions
        assert state.cleanups == [identity]
    finally:
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await close(current)


async def test_parent_cannot_confirm_pause_until_child_teardown_finishes(fixture):
    state = fixture
    current = await start(state)
    state.teardown_release.clear()
    task = await begin_pause(state, current)
    try:
        await asyncio.wait_for(state.teardown_entered.wait(), 3)
        identity = next(iter(current.children.rows))
        assert read(state.home, identity)["state"] == "checkpointed" and not task.done()
        with pytest.raises(ValueError, match="teardown"):
            current.children.assert_settled(current.parent.session_id)
        state.teardown_release.set()
        with pytest.raises(ToolExecutionSuspended):
            await asyncio.wait_for(task, 3)
        current.children.assert_settled(current.parent.session_id)
    finally:
        state.teardown_release.set()
        await asyncio.gather(task, return_exceptions=True)
        await close(current)


@pytest.mark.parametrize("interruption", ["stop", "task_cancel"])
async def test_stop_or_cancel_during_teardown_never_acknowledges_paused_child(fixture, interruption):
    state = fixture
    current = await start(state)
    state.teardown_release.clear()
    task = await begin_pause(state, current)
    try:
        await asyncio.wait_for(state.teardown_entered.wait(), 3)
        identity = next(iter(current.children.rows))
        if interruption == "stop":
            current.runtime.stop_requested = True
        task.cancel()
        await asyncio.sleep(0)
        assert not task.done()
        state.teardown_release.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, 3)
        assert read(state.home, identity)["state"] == "cancelled"
        assert state.cleanups == [identity] and not state.completions
    finally:
        state.teardown_release.set()
        await asyncio.gather(task, return_exceptions=True)
        await close(current)


async def test_original_call_and_existing_native_writer_control_cancel_and_resume(fixture):
    state = fixture
    current = await start(state)
    try:
        continuation = await paused(state, current)
        identity = continuation["child"]["sessionId"]
        before = read(state.home, identity)
        with pytest.raises(ValueError, match="original job"):
            await current.children.control(identity, "cancel")
        current.runtime.pause_epoch = None
        with pytest.raises(ValueError):
            await invoked(current, lambda: current.delegate.resume_execution(continuation), call_id="other-call")
        assert not await invoked(current, lambda: current.children.cancel_execution(
            session_id=identity, parent_session=current.parent), call_id="other-call")
        with pytest.raises(ValueError, match="original continuation"):
            await invoked(current, lambda: current.children.resume(identity, "new instruction", current.parent))
        held = await SharedSessionStore(state.workspace, identity).acquire_async(app="other-owner")
        try:
            with pytest.raises(SessionBusyError):
                await invoked(current, lambda: current.delegate.cancel_execution(continuation))
        finally:
            held.release()
        assert read(state.home, identity) == before
        current.runtime.stop_requested = True
        assert await invoked(current, lambda: current.delegate.cancel_execution(continuation)) is True
        assert read(state.home, identity)["state"] == "cancelled"
        assert not state.effect.arguments
    finally:
        await close(current)


async def test_active_finite_child_cancel_waits_for_original_task_and_writer(fixture):
    state = fixture
    current = await start(state)
    task = asyncio.create_task(invoked(current, lambda: current.delegate.execute({
        "agent": "worker", "instruction": "Original child task", "context_depth": "none"})))
    try:
        await state.provider.request()
        identity = next(iter(current.children.rows))
        current.runtime.stop_requested = True
        assert await invoked(current, lambda: current.children.cancel_execution(
            session_id=identity, parent_session=current.parent)) is True
        with pytest.raises(asyncio.CancelledError):
            await task
        assert state.cleanups == [identity] and identity not in current.children.sessions
        held = await SharedSessionStore(state.workspace, identity).acquire_async(app="after-cancel")
        held.release()
    finally:
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await close(current)


async def test_cold_stop_invalidates_descendants_and_retains_busy_child(fixture):
    state = fixture
    current = await start(state)
    try:
        continuation = await paused(state, current)
        identity = continuation["child"]["sessionId"]
        record = read(state.home, identity)
        nested = {**record, "sessionId": "grandchild", "delegation": {
            **record["delegation"], "parent_session_id": identity, "child_session_id": "grandchild"}}
        record = {**record, "children": [{key: nested[key] for key in ("sessionId", "workspace", "delegation")}]}
        save(state.home, identity, record, current.held.check)
        save(state.home, "grandchild", nested, current.held.check)
        held = await SharedSessionStore(state.workspace, "grandchild").acquire_async(app="other-owner")
        try:
            with pytest.raises(SessionBusyError):
                await cancel_saved_children(state.home, current.parent.session_id, current.held.check)
            assert read(state.home, identity)["state"] == "paused"
            assert read(state.home, "grandchild")["state"] == "paused"
        finally:
            held.release()
        assert await cancel_saved_children(state.home, current.parent.session_id, current.held.check)
        assert read(state.home, identity)["state"] == "cancelled"
        assert read(state.home, "grandchild")["state"] == "cancelled"
        assert not state.effect.arguments
    finally:
        await close(current)


@pytest.mark.parametrize("complete_parent", [False, True])
async def test_nested_checkpoint_anchors_ancestors_before_their_frames(fixture, monkeypatch, complete_parent):
    from amplifier_web.host.children import _ChildSuspension
    state = fixture
    state.nested = True
    current = await start(state)
    reached, release = asyncio.Event(), asyncio.Event()
    checkpoint = _ChildSuspension.checkpoint

    async def hold_parent(self, frame):
        if self.delegation["parent_session_id"] == current.parent.session_id:
            reached.set()
            await release.wait()
        return await checkpoint(self, frame)

    monkeypatch.setattr(_ChildSuspension, "checkpoint", hold_parent)
    task = asyncio.create_task(invoked(current, lambda: current.delegate.execute({
        "agent": "worker", "instruction": "Delegate once", "context_depth": "none"})))
    try:
        await state.provider.request()
        await state.provider.reply(calls=[ToolCall(id="nested-call", name="delegate", arguments={
            "agent": "worker", "instruction": "One nested effect", "context_depth": "none"})])
        await state.provider.request()
        request_pause(current)
        await state.provider.reply(calls=[ToolCall(id="nested-effect", name="effect", arguments={})])
        await asyncio.wait_for(reached.wait(), 3)
        root = read(state.home, current.parent.session_id)
        child = read(state.home, root["children"][0]["sessionId"])
        grandchild = read(state.home, child["children"][0]["sessionId"])
        assert root["state"] == child["state"] == "requested"
        assert "frame" not in root and "frame" not in child
        assert grandchild["state"] == "paused"
        assert grandchild["delegation"]["parent_session_id"] == child["sessionId"]
        with pytest.raises(SessionBusyError):
            await cancel_saved_children(state.home, current.parent.session_id, current.held.check)
        if complete_parent:
            release.set()
            with pytest.raises(ToolExecutionSuspended):
                await asyncio.wait_for(task, 3)
            checkpointed = read(state.home, child["sessionId"])
            assert checkpointed["state"] == "paused"
            assert checkpointed["children"] == child["children"]
        else:
            task.cancel()  # Lose the parent execution before it can checkpoint.
            with pytest.raises(asyncio.CancelledError):
                await task
        assert await cancel_saved_children(state.home, current.parent.session_id, current.held.check)
        assert read(state.home, child["sessionId"])["state"] == "cancelled"
        assert read(state.home, grandchild["sessionId"])["state"] == "cancelled"
        assert not state.effect.arguments and not state.completions
    finally:
        release.set()
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await close(current)


async def test_real_live_parent_job_and_unified_child_release_and_resume_together(fixture):
    from amplifier_module_loop_live.job_store import JobStore
    state, root_provider = fixture, Provider()

    async def live_start(restored=False):
        current = await start(state)
        coordinator = current.parent.coordinator
        await coordinator.mount("providers", root_provider, name="fixture")
        ledger = JobStore(state.store.directory(current.parent.session_id) / "live-jobs")
        async def checkpoint(status="in_progress"):
            current.held.check()
            messages = await coordinator.get("context").get_messages()
            return state.store.save(current.parent.session_id, messages, {"status": status},
                                    preserve_system=status == "paused")
        current.owner.history_checkpoint = checkpoint
        for key, value in {"live.runtime": current.runtime, "live.jobs": ledger,
                "live.checkpoint": checkpoint, "execution.suspension": current.owner,
                "execution.resume": current.owner.claim, "live.suspend": current.owner.suspend}.items():
            coordinator.register_capability(key, value)
        if restored:
            await coordinator.get("context").set_messages(state.store.load(current.parent.session_id)[0])
            coordinator.register_capability("live.suspended_execution", current.owner.record["envelope"])
        current.task = asyncio.create_task(current.parent.execute(""))
        current.ledger = ledger
        await current.runtime.wait_for(lambda e: e["type"] == "session.ready", 3)
        return current

    async def live_close(current):
        if not current.task.done():
            await current.runtime.submit(Input("stop"))
        await asyncio.wait_for(current.task, 3)
        current.ledger.close()
        await close(current)

    current = await live_start()
    try:
        await current.runtime.submit(Input("user", "Original parent assignment", id="original-input"))
        await root_provider.request()
        await root_provider.reply(calls=[ToolCall(id="original-call", name="delegate", arguments={
            "agent": "worker", "instruction": "Original child task", "context_depth": "none", "async": True})])
        await root_provider.request()
        await state.provider.request()
        loop = current.parent.coordinator.get("orchestrator")
        job_id = next(iter(loop.jobs))
        waiting = asyncio.Event()
        maintain = loop.schedule_waiting_context_maintenance
        def entered_wait():
            waiting.set()
            return maintain()
        loop.schedule_waiting_context_maintenance = entered_wait
        await root_provider.reply(calls=[ToolCall(id="wait-call", name="live_job", arguments={
            "action": "wait", "job_id": job_id})])
        await asyncio.wait_for(waiting.wait(), 3)
        await current.owner.request("whole-parent-pause")
        await current.runtime.wait_for(lambda e: e["type"] == "session.pause_waiting", 3)
        assert not current.runtime.pause_ready
        await state.provider.reply(calls=[ToolCall(id="effect-call", name="effect", arguments={})])
        await current.runtime.wait_for(lambda e: e["type"] == "session.suspended", 3)
        child_id = next(iter(current.children.rows))
        assert read(state.home, child_id)["state"] == "paused"
        assert read(state.home, current.parent.session_id)["state"] == "paused"
        assert current.ledger.rows["original-call"]["status"] == "paused"
        assert not state.effect.arguments
        await current.runtime.release_paused("whole-parent-pause")
        await asyncio.wait_for(current.task, 3)
    finally:
        await live_close(current)
    current = await live_start(restored=True)
    try:
        await current.runtime.resume_paused("whole-parent-pause")
        await root_provider.request()
        try:
            await state.provider.request()
        except TimeoutError as exc:
            raise AssertionError(current.ledger.rows) from exc
        assert state.effect.arguments == [{}]
        assert current.ledger.rows["original-call"]["job_id"] == job_id
        await root_provider.reply(calls=[ToolCall(id="wait-again", name="live_job", arguments={
            "action": "wait", "job_id": job_id})])
        await state.provider.reply("Original child finished")
        await current.runtime.wait_for(lambda e: e["type"] == "job.returned" and e.get("job_id") == job_id, 3)
        assert read(state.home, child_id)["state"] == "completed"
        assert len(state.completions) == 1 and state.effect.arguments == [{}]
    finally:
        await live_close(current)
