"""Unified's private owner with real Core and native execution remounts.

Synthetic inference and a counted tool make replay observable. No real account,
provider request, updater or kept installation is involved.
"""
import asyncio
import json
from types import SimpleNamespace

import pytest

from amplifier_core import AmplifierSession, ToolResult
from amplifier_core.message_models import ChatResponse, TextBlock, ToolCall
from amplifier_module_loop_live.runtime import Input, Runtime
from amplifier_web import execution_suspension as saved
from amplifier_web.host.storage import SessionStore


class Provider:
    name = 'fixture'
    config = {}

    def __init__(self):
        self.requests, self.responses = asyncio.Queue(), asyncio.Queue()

    def get_info(self):
        return SimpleNamespace(default_model='fixture')

    async def complete(self, request, **kwargs):
        await self.requests.put(request)
        return await self.responses.get()

    def parse_tool_calls(self, response):
        return response.tool_calls or []

    async def request(self):
        return await asyncio.wait_for(self.requests.get(), 3)

    async def reply(self, text='', calls=None):
        await self.responses.put(ChatResponse(content=[TextBlock(text=text)], tool_calls=calls))


class Effect:
    name = 'effect'
    description = 'A counted deterministic effect'
    input_schema = {'type': 'object', 'properties': {'password': {'type': 'string'}}}

    def __init__(self):
        self.calls = []

    def allows_concurrent_execution(self, arguments):
        return True

    async def execute(self, arguments):
        self.calls.append(arguments)
        return ToolResult(success=True, output='effect completed')


class Authority:
    def __init__(self):
        self.stopped = 0
        self.held = True

    def check(self):
        if not self.held:
            raise RuntimeError('Writer changed')


BINDING = {'kind': 'generation', 'generation': 'a' * 32, 'sourceGeneration': 'b' * 32,
           'receipts': {'runtime.lock': 'c' * 64}}


async def mount(home, provider, effect, *, authority=None, binding=BINDING, events=None):
    authority = authority or Authority()
    runtime = Runtime(session_id='original-native-session')
    session = AmplifierSession({'session': {
        'orchestrator': {'module': 'loop-live', 'config': {'min_delay_between_calls_ms': 0}},
        'context': {'module': 'context-simple'}}, 'providers': []}, session_id=runtime.session_id)
    await session.initialize()
    coordinator = session.coordinator
    await coordinator.mount('providers', provider, name='fixture')
    await coordinator.mount('tools', effect, name='effect')
    context = coordinator.get('context')
    store = SessionStore(home / 'native-history')
    previous = store.load(runtime.session_id)
    if previous:
        await context.set_messages(previous[0])
    coordinator.register_capability('live.runtime', runtime)
    from amplifier_web.runtime_worker import Worker
    worker = Worker()
    worker.session, worker.runtime, worker.shared_handle = session, runtime, authority
    if events is not None:
        worker.telemetry = events
        worker.start_config = {'interruptionRevision': authority.stopped}
        runtime.observer = worker.observe
        await coordinator.mount('providers', events.instrument_provider(runtime.session_id, provider), name='fixture')

    async def checkpoint(status):
        authority.check()
        return store.save(runtime.session_id, await context.get_messages(), {'status': status},
                          preserve_system=status == 'paused')

    owner = saved.Suspension(home, session, runtime, binding=binding,
        interruption_revision=lambda: authority.stopped, check_writer=authority.check,
        checkpoint=checkpoint, quiescent=worker.idle).install()
    if events is not None:
        worker.suspension = owner
    task = asyncio.create_task(session.execute(''))
    await runtime.wait_for(lambda e: e['type'] == 'session.ready', 3)
    return SimpleNamespace(session=session, runtime=runtime, owner=owner, task=task,
                           store=store, authority=authority, worker=worker)


async def close(state):
    if not state.task.done():
        state.task.cancel()
    await asyncio.gather(state.task, return_exceptions=True)
    await state.session.cleanup()


async def test_no_record_pause_refusal_then_native_quiescence_needs_no_completion_record(tmp_path):
    provider, effect = Provider(), Effect()
    state = await mount(tmp_path, provider, effect)
    try:
        assert state.owner.status()['canPause'] is False
        assert state.owner.status()['quiescent'] is True
        with pytest.raises(ValueError, match='does not support native suspension'):
            await state.owner.request('between-generations', resume_after_handoff=True)
        assert saved.read(tmp_path, state.runtime.session_id) is None
        await state.runtime.submit(Input('user', 'ordinary work', id='ordinary-input'))
        await provider.request()
        assert state.owner.status()['canPause'] is True
        assert state.owner.status()['quiescent'] is False
        sequence = state.runtime.sequence
        await provider.reply('finished naturally')
        await state.runtime.wait_for(lambda event: event['type'] == 'session.idle'
                                     and event['sequence'] > sequence, 3)
        state.owner.finish('completed')
        assert state.owner.status()['quiescent'] is True
        assert state.owner.status()['canPause'] is False
        assert saved.read(tmp_path, state.runtime.session_id) is None
        assert not effect.calls and provider.requests.empty()
    finally:
        await close(state)


@pytest.mark.parametrize('pending', ['input', 'child', 'approval', 'operation', 'writer'])
async def test_no_record_status_uses_existing_native_work_and_writer_guards(tmp_path, pending, monkeypatch):
    state = await mount(tmp_path, Provider(), Effect())
    try:
        if pending == 'input':
            state.runtime.queued_inputs += 1
        elif pending == 'child':
            state.session.coordinator.register_capability('live.children',
                SimpleNamespace(rows={'child': {'status': 'idle'}}))
        elif pending == 'approval':
            state.worker.approvals['approval'] = object()
        elif pending == 'operation':
            state.worker.operation_ids.add('operation')
        else:
            state.authority.held = False
        if pending == 'writer':
            with pytest.raises(RuntimeError, match='Writer changed'):
                state.owner.status()
        else:
            def unexpected_read(*args):
                raise AssertionError('Busy native status must not read saved history or control state')
            with monkeypatch.context() as patch:
                patch.setattr(saved, 'read', unexpected_read)
                assert state.owner.status()['quiescent'] is False
        assert saved.read(tmp_path, state.runtime.session_id) is None
    finally:
        await close(state)


@pytest.mark.parametrize('phase', ['requested', 'checkpointed', 'paused', 'claimed'])
async def test_saved_uncertainty_never_becomes_no_record_quiescence(tmp_path, phase):
    state = await pause(tmp_path, Provider(), Effect(), planned=True)
    try:
        state.owner.store({**state.owner.record, 'state': phase})
        state.owner.quiescent = lambda: True
        status = state.owner.status()
        assert status['state'] == phase and status['quiescent'] is False
        assert saved.read(tmp_path, state.runtime.session_id)['state'] == phase
    finally:
        await close(state)


@pytest.mark.parametrize('pending', [None, 'preparation', 'worker', 'native-writer'])
@pytest.mark.parametrize('spent', [False, True])
def test_absent_or_spent_pause_needs_existing_stopped_writer_boundary(tmp_path, pending, spent):
    from amplifier_foundation.session import SharedSessionStore
    from amplifier_web.runtime import RuntimeManager

    workspace = tmp_path / 'workspace'
    workspace.mkdir()
    session = {'id': 'original', 'workspace': str(workspace), 'interruptionRevision': 0}
    manager = RuntimeManager()
    manager.home = tmp_path
    original = {**_paused_record('original'), 'state': 'claimed'} if spent else None
    if original:
        saved.save(tmp_path, 'original', original, lambda: None)
    held = None
    if pending == 'preparation':
        manager._preparations['original'] = object()
    elif pending == 'worker':
        manager.workers['original'] = {'process': SimpleNamespace(returncode=None)}
    elif pending == 'native-writer':
        held = SharedSessionStore(workspace, 'original').acquire(app='other-owner')
    try:
        result = manager.execution_status(session)
        assert result.get('quiescent', False) is (pending is None)
        if pending is None or not spent:
            assert result['state'] == 'absent' and 'epoch' not in result
        assert saved.read(tmp_path, 'original') == original
    finally:
        if held:
            held.release()


async def pause(home, provider, effect, *, planned=False, command=None):
    state = await mount(home, provider, effect)
    await state.runtime.submit(command or Input('user', 'original request', id='original-input'))
    await provider.request()
    await state.owner.request('maintenance', resume_after_handoff=planned)
    await provider.reply(calls=[ToolCall(id='original-call', name='effect',
        arguments={'password': 'ordinary-tool-argument'})])
    await state.runtime.wait_for(lambda e: e['type'] == 'session.suspended', 3)
    assert state.owner.record['state'] == 'paused'
    return state


@pytest.mark.parametrize('source', ['user', 'fixture-observation'])
async def test_remounted_native_turn_keeps_its_provider_admission_binding(tmp_path, monkeypatch, source):
    from amplifier_web import capacity_wait, runtime_worker
    from amplifier_web.capacity import CapacityController
    from amplifier_web.collaboration import BINDING as CALL_BINDING, PRINCIPAL
    from amplifier_web.execution_events import ExecutionEvents

    provider, effect = Provider(), Effect()
    command = Input('user' if source == 'user' else 'service', 'original request',
                    id='original-input', source=source)
    original = await pause(tmp_path, provider, effect, planned=True, command=command)
    generation = original.runtime.generation['id']
    identity = original.runtime.session_id
    try:
        await original.runtime.release_paused('maintenance')
        await asyncio.wait_for(original.task, 3)
    finally:
        await close(original)

    current = {'id': identity, 'status': 'working', 'interruptionRevision': 0,
               'collaborationGeneration': {'id': generation, 'inputIds': ['original-input'], 'terminal': False}}
    assignment = {'id': 'original-assignment', 'status': 'active'}
    service = SimpleNamespace(lock=asyncio.Lock(), _session=lambda *args, **kwargs: current,
        assignments=SimpleNamespace(current=lambda row: assignment), closed=False,
        runtime=SimpleNamespace(workers={identity: {'process': SimpleNamespace(returncode=None)}}),
        coordination=SimpleNamespace(signal=SimpleNamespace(event=asyncio.Event()), notify=lambda: None))

    async def checked_admission(service, sid, args, *, guard=None, **kwargs):
        reason = guard(current) if guard else None
        return {'allowed': not reason, 'state': 'cancelled' if reason else 'active',
                'reasons': [reason] if reason else [], 'budgetRevision': 0}

    monkeypatch.setattr(capacity_wait, 'admission', checked_admission)
    monkeypatch.setattr(runtime_worker, 'publish', lambda event: None)
    observed, admitted = [], asyncio.Event()

    async def admit_call(row):
        token = CALL_BINDING.set({'_generationId': generation})
        principal = PRINCIPAL.set(identity)
        try:
            result = await capacity_wait.admit(service, identity, {'call': row, 'waitForCapacity': True})
            observed.append((row, result))
            admitted.set()
            return result
        finally:
            PRINCIPAL.reset(principal)
            CALL_BINDING.reset(token)

    controller = CapacityController(SimpleNamespace(persist=lambda **kwargs: None))
    controller.admit = admit_call
    events = ExecutionEvents(identity, lambda event: None)
    events.admission_guard = controller.guard
    restored = await mount(tmp_path, provider, effect, events=events)
    try:
        assert provider.requests.empty() and not observed
        await restored.runtime.resume_paused('maintenance')
        await asyncio.wait_for(admitted.wait(), 3)
        row, result = observed[0]
        assert result['allowed'] is True
        assert row['turnId'] == ('original-input' if source == 'user' else None)
        assert row['admissionInputId'] == 'original-input'
        assert row['generationId'] == generation
        await provider.request()
        await provider.reply('finished')
        await restored.runtime.wait_for(lambda event: event['type'] == 'generation.finished', 3)
        assert len(effect.calls) == 1
        assert not any(event['type'] in {'generation.started', 'input.delivered'}
                       for event in restored.runtime.events)
    finally:
        await close(restored)


async def test_real_checkpoint_release_remount_resumes_once_without_new_input(tmp_path):
    provider, effect = Provider(), Effect()
    original = await pause(tmp_path, provider, effect, planned=True)
    generation = original.runtime.generation['id']
    try:
        assert not effect.calls
        await original.runtime.submit(Input('steer', 'keep the original work', id='steering-1'))
        # Native release must first acknowledge the updated private input envelope.
        await original.runtime.release_paused('maintenance')
        await asyncio.wait_for(original.task, 3)
        record = saved.read(tmp_path, original.runtime.session_id)
        assert record['resumeAfterHandoff'] is True
        assert 'ordinary-tool-argument' in json.dumps(record)
        assert original.runtime.events[-1]['status'] == 'paused'
    finally:
        await close(original)
    restored = await mount(tmp_path, provider, effect)
    try:
        await restored.runtime.wait_for(lambda e: e['type'] == 'session.suspended', 3)
        assert not effect.calls and provider.requests.empty()
        await restored.runtime.resume_paused('maintenance')
        request = await provider.request()
        assert effect.calls == [{'password': 'ordinary-tool-argument'}]
        assert str(request.messages).count('original request') == 1
        assert 'keep the original work' in str(request.messages)
        await provider.reply('finished')
        final = await restored.runtime.wait_for(lambda e: e['type'] == 'generation.finished', 3)
        assert final['generation_id'] == generation
        assert final['input_ids'] == ['original-input', 'steering-1']
        assert not any(e['type'] == 'generation.started' for e in restored.runtime.events)
        record = saved.read(tmp_path, restored.runtime.session_id)
        assert record['state'] == 'claimed' and record['resumeAfterHandoff'] is False
        assert await restored.owner.claim(record['frame']) is False
        restored.owner.finish('completed')
        assert not saved.retained(saved.read(tmp_path, restored.runtime.session_id))
    finally:
        await close(restored)


async def test_same_live_generation_can_pause_again_only_after_confirmed_resume(tmp_path):
    provider, effect = Provider(), Effect()
    state = await pause(tmp_path, provider, effect)
    generation = state.runtime.generation['id']
    try:
        await state.runtime.resume_paused('maintenance')
        await provider.request()
        first = saved.read(tmp_path, state.runtime.session_id)
        assert first['state'] == 'claimed'
        assert effect.calls == [{'password': 'ordinary-tool-argument'}]
        # Reobserving the old command is inert even though execution is running.
        assert (await state.owner.request('maintenance'))['state'] == 'claimed'
        assert state.runtime.pause_epoch is None
        await state.owner.request('second-pause')
        await provider.reply(calls=[ToolCall(id='second-call', name='effect', arguments={'password': 'second'})])
        await state.runtime.wait_for(lambda e: e['type'] == 'session.suspended'
                                     and e.get('epoch') == 'second-pause', 3)
        second = saved.read(tmp_path, state.runtime.session_id)
        assert second['revision'] > first['revision']
        assert second['envelope']['generation']['id'] == generation
        assert effect.calls == [{'password': 'ordinary-tool-argument'}]
        await state.runtime.resume_paused('second-pause')
        await provider.request()
        assert effect.calls == [{'password': 'ordinary-tool-argument'}, {'password': 'second'}]
        await provider.reply('finished')
        final = await state.runtime.wait_for(lambda e: e['type'] == 'generation.finished', 3)
        assert final['generation_id'] == generation
        assert final['input_ids'] == ['original-input']
    finally:
        await close(state)


async def test_failed_resume_confirmation_never_authorizes_another_pause(tmp_path):
    provider, effect = Provider(), Effect()
    state = await pause(tmp_path, provider, effect)
    emit = state.runtime.emit
    async def lost_confirmation(kind, **data):
        if kind == 'session.execution_resumed':
            raise RuntimeError('Confirmation lost')
        return await emit(kind, **data)
    state.runtime.emit = lost_confirmation
    try:
        await state.runtime.resume_paused('maintenance')
        with pytest.raises(RuntimeError):
            await asyncio.wait_for(state.task, 3)
        before = saved.read(tmp_path, state.runtime.session_id)
        assert before['state'] == 'claimed' and state.owner.resumed_claim is None
        with pytest.raises(ValueError, match='Another pause'):
            await state.owner.request('second-pause')
        assert saved.read(tmp_path, state.runtime.session_id) == before
        assert not effect.calls
    finally:
        await close(state)


@pytest.mark.parametrize('disposition', ['claimed', 'completed', 'cancelled'])
async def test_new_writer_accepts_fresh_input_without_replaying_or_relabeling_old_claim(tmp_path, disposition):
    provider, effect = Provider(), Effect()
    original = await pause(tmp_path, provider, effect)
    try:
        await original.runtime.resume_paused('maintenance')
        await provider.request()
        assert len(effect.calls) == 1
        # The original worker saved its interrupted history, but never got to
        # retire its claimed checkpoint. A later input is a different turn.
        await original.owner.history_checkpoint('interrupted')
        if disposition != 'claimed':
            original.owner.finish(disposition)
        record = saved.read(tmp_path, original.runtime.session_id)
    finally:
        await close(original)
    provider = Provider()
    newer = {**BINDING, 'generation': 'd' * 32, 'sourceGeneration': 'e' * 32}
    authority = Authority()
    authority.stopped = 7
    fresh = await mount(tmp_path, provider, effect, binding=newer, authority=authority)
    try:
        assert provider.requests.empty() and fresh.runtime.generation is None
        assert fresh.owner.status()['quiescent'] is True
        assert 'epoch' not in fresh.owner.status()
        assert not await fresh.owner.claim(record['frame'])
        await fresh.runtime.submit(Input('user', 'Is it ready for release then?', id='new-input'))
        request = await provider.request()
        assert 'original request' in str(request.messages)
        assert 'Is it ready for release then?' in str(request.messages)
        await provider.reply('The new turn works')
        result = await fresh.runtime.wait_for(lambda e: e['type'] == 'generation.finished', 3)
        assert result['input_ids'] == ['new-input']
        assert result['generation_id'] != saved.generation_id(record)
        fresh.owner.finish('completed')
        assert saved.read(tmp_path, fresh.runtime.session_id) == record
        assert len(effect.calls) == 1
        # A new Pause belongs to new work and uses today's runtime/Cancel epoch.
        await fresh.runtime.submit(Input('user', 'Next work', id='next-input'))
        await provider.request()
        await fresh.owner.request('new-pause')
        await provider.reply(calls=[ToolCall(id='new-call', name='effect', arguments={})])
        await fresh.runtime.wait_for(lambda e: e['type'] == 'session.suspended', 3)
        current = saved.read(tmp_path, fresh.runtime.session_id)
        assert current['epoch'] == 'new-pause' and current['runtime'] == newer
        assert current['interruptionRevision'] == 7
        assert len(effect.calls) == 1
    finally:
        await close(fresh)


@pytest.mark.parametrize('phase', ['requested', 'checkpointed'])
async def test_fresh_writer_still_refuses_an_unconsumed_incomplete_pause(tmp_path, phase):
    state = await pause(tmp_path, Provider(), Effect())
    state.owner.store({**state.owner.record, 'state': phase})
    record = state.owner.record
    await close(state)
    with pytest.raises(ValueError, match='unconfirmed'):
        await mount(tmp_path, Provider(), Effect())
    assert saved.read(tmp_path, record['sessionId']) == record


@pytest.mark.parametrize('change', ['generation', 'writer', 'stop'])
async def test_new_pause_after_resume_keeps_current_generation_and_owner_guards(tmp_path, change):
    provider, effect = Provider(), Effect()
    state = await pause(tmp_path, provider, effect)
    try:
        await state.runtime.resume_paused('maintenance')
        await provider.request()
        before = saved.read(tmp_path, state.runtime.session_id)
        if change == 'generation':
            state.runtime.generation['id'] = 'different'
        elif change == 'writer':
            state.authority.held = False
        else:
            state.authority.stopped += 1
        with pytest.raises((ValueError, RuntimeError)):
            await state.owner.request('second-pause')
        assert saved.read(tmp_path, state.runtime.session_id) == before
        assert state.runtime.pause_epoch is None
    finally:
        await close(state)


@pytest.mark.parametrize('change', ['writer', 'stop', 'saved', 'history'])
async def test_changed_authority_or_history_never_dispatches_saved_tool(tmp_path, change):
    provider, effect = Provider(), Effect()
    state = await pause(tmp_path, provider, effect)
    try:
        if change == 'writer':
            state.authority.held = False
        elif change == 'stop':
            state.authority.stopped += 1
        elif change == 'saved':
            record = saved.read(tmp_path, state.runtime.session_id)
            saved.save(tmp_path, state.runtime.session_id,
                       {**record, 'revision': record['revision'] + 1}, lambda: None)
        else:
            context = state.session.coordinator.get('context')
            await context.add_message({'role': 'user', 'content': 'unacknowledged change'})
        await state.runtime.resume_paused('maintenance')
        with pytest.raises((RuntimeError, ValueError)):
            await asyncio.wait_for(state.task, 3)
        assert not effect.calls and provider.requests.empty()
    finally:
        await close(state)


async def test_cancelled_private_record_cannot_be_restored_or_claimed(tmp_path):
    provider, effect = Provider(), Effect()
    state = await pause(tmp_path, provider, effect, planned=True)
    try:
        state.authority.stopped += 1
        state.owner.finish('cancelled')
        record = saved.read(tmp_path, state.runtime.session_id)
        assert record['state'] == 'cancelled' and record['resumeAfterHandoff'] is False
        assert not saved.retained(record)
        with pytest.raises(ValueError, match='Stop'):
            await state.owner.claim(record['frame'])
        assert not effect.calls
    finally:
        await close(state)


async def test_unacknowledged_canonical_history_refuses_suspend(tmp_path):
    provider, effect = Provider(), Effect()
    state = await mount(tmp_path, provider, effect)
    async def incomplete(status):
        return []
    state.owner.history_checkpoint = incomplete
    try:
        await state.runtime.submit(Input('user', 'original', id='input'))
        await provider.request()
        await state.owner.request('maintenance')
        await provider.reply(calls=[ToolCall(id='call', name='effect', arguments={})])
        with pytest.raises(RuntimeError):
            await asyncio.wait_for(state.task, 3)
        assert state.owner.record['state'] == 'requested'
        assert not effect.calls
    finally:
        await close(state)


def test_generation_reference_outlives_process_and_rejects_changed_receipts(tmp_path):
    generation = 'a' * 32
    directory = tmp_path / 'updates/releases' / generation
    directory.mkdir(parents=True)
    for name in ('runtime.toml', 'runtime.lock', 'runtime-installed.json', 'validated.json'):
        (directory / name).write_text('{}')
    (directory / 'runtime-project.json').write_text(json.dumps({'project': 'q-' + generation}))
    binding = saved.runtime_binding(tmp_path, generation, generation)
    record = {'version': 1, 'state': 'requested', 'epoch': 'maintenance',
              'sessionId': 'original-native-session', 'revision': 1,
              'interruptionRevision': 0, 'runtime': binding, 'children': []}
    saved.save(tmp_path, record['sessionId'], record, lambda: None)
    assert saved.generation_references(tmp_path) == {generation}
    assert saved.verify_runtime(tmp_path, binding) == (generation, generation)
    (directory / 'runtime.lock').write_text('changed')
    with pytest.raises(ValueError, match='unavailable'):
        saved.verify_runtime(tmp_path, binding)
    assert saved.generation_references(tmp_path) == {generation}


def test_controls_reject_duplicate_fields_and_symlinks(tmp_path):
    path = saved.path(tmp_path, 'native')
    path.parent.mkdir(parents=True)
    path.write_text('{"executionSuspension":null,"executionSuspension":null}')
    with pytest.raises(ValueError, match='duplicate'):
        saved.read(tmp_path, 'native')
    path.unlink()
    other = tmp_path / 'other'
    other.write_text('{}')
    path.symlink_to(other)
    with pytest.raises(ValueError, match='regular'):
        saved.read(tmp_path, 'native')


async def _process_worker(home):
    """Real Core process behind the ordinary RuntimeManager line transport."""
    import sys
    from pathlib import Path
    from amplifier_foundation.session import SharedSessionStore
    from amplifier_web.runtime_controls import RuntimeControls
    from amplifier_web.runtime_worker import Worker, publish, publish_process_identity, configure_protocol
    configure_protocol()
    home = Path(home)
    identity = sys.argv[sys.argv.index('--identity') + 1] if '--identity' in sys.argv else 'original-native-session'
    workspace = home / 'workspace'
    workspace.mkdir(exist_ok=True)
    authority = Authority()
    provider, effect = Provider(), Effect()
    if '--package-folder' in sys.argv:
        from amplifier_web.consumer_runtime import load_runtime
        folder = Path(sys.argv[sys.argv.index('--package-folder') + 1])
        checksum = sys.argv[sys.argv.index('--package-sha256') + 1]
        binding = saved.packaged_binding(home, load_runtime(folder, expected_sha256=checksum))
    else:
        binding = saved.runtime_binding(home, 'a' * 32, 'a' * 32)
    child = None
    if '--between-turns' in sys.argv:
        from test_host_children_suspension import child_fixture, start_live
        import os
        child = child_fixture(home, pytest.MonkeyPatch())
        child.home, child.workspace = home, workspace
        os.environ['AMPLIFIER_WEB_HOME'] = str(home)
        effect.calls = child.effect.arguments
        state = await start_live(child, provider, identity=identity, authority=authority,
                                binding=binding)
        held = state.held
    else:
        held = SharedSessionStore(workspace, 'original-native-session').acquire(app='native-remount-fixture')
        authority.check = held.check
        state = await mount(home, provider, effect, authority=authority,
                            binding=binding)
    # The fixture holds real native writer ownership; only inference is synthetic.
    controls = RuntimeControls(state.session, state.runtime)
    publish_process_identity()
    publish({'type': 'runtime.ready', 'sessionId': state.runtime.session_id,
             'capabilities': {'execution.suspension': True}})
    # Exercise the product capability observer and real parent pipe binding.
    observer = Worker()
    observer.session, observer.runtime, observer.suspension = state.session, state.runtime, state.owner
    observed = []
    def observe(event):
        observed.append(event.get('type'))
        del observed[:-100]
        if '--omit-release-proof' in sys.argv and event.get('type') == 'session.closed':
            return  # Controlled transport loss; the saved native frame still exists.
        observer.observe(event)
    state.runtime.observer = observe
    observer.observe({'type': 'session.ready', 'session_id': state.runtime.session_id})
    async def ended():
        await state.task
    terminal = asyncio.create_task(ended())
    async def commands():
        while line := await asyncio.to_thread(sys.stdin.readline):
            command = json.loads(line)
            if command['op'] == 'start':
                continue
            try:
                if command['op'] == 'send':
                    await state.runtime.submit(Input('user', command['text'], id=command['input_id']))
                    result = {'accepted': True}
                elif command['op'] == 'control':
                    operation = command['operation']
                    if operation in {'fixture.request', 'fixture.child.request'}:
                        request = await (child.provider if operation == 'fixture.child.request' else provider).request()
                        result = {'requested': True, 'messages': str(request.messages)}
                    elif operation in {'fixture.reply', 'fixture.child.reply'}:
                        args = command.get('arguments', {})
                        target = child.provider if operation == 'fixture.child.reply' else provider
                        calls = ([ToolCall(**row) for row in args['calls']] if 'calls' in args else
                                 None if args.get('text') else [ToolCall(id='original-call', name='effect', arguments={})])
                        await target.reply(args.get('text', ''), calls=calls)
                        result = {'accepted': True}
                    elif operation == 'fixture.checkpoint-interrupted':
                        await state.owner.history_checkpoint('interrupted')
                        result = {'effects': len(effect.calls)}
                    else:
                        result = await controls.perform(operation, command.get('arguments'))
                elif command['op'] == 'stop':
                    authority.stopped += 1
                    state.owner.finish('cancelled')
                    await state.runtime.submit(Input('stop'))
                    result = {'accepted': True}
                else:
                    result = {}
                if command.get('id'):
                    publish({'op': 'reply', 'id': command['id'], 'result': result})
            except Exception as exc:
                publish({'op': 'reply', 'id': command.get('id'), 'error': str(exc)})
        if not terminal.done():
            terminal.cancel()
    reader = asyncio.create_task(commands())
    failure = None
    try:
        await terminal
    except BaseException as error:
        failure = type(error).__name__ + ': ' + str(error)
    finally:
        (home / 'effects.json').write_text(json.dumps(effect.calls))
        import inspect
        implementation = [inspect.getfile(cls) for cls in type(state.session.coordinator.get('orchestrator')).__mro__
                          if cls.__module__.startswith('amplifier')]
        (home / 'terminal.json').write_text(json.dumps({'failure': failure, 'events': observed,
                                                     'implementation': implementation}))
        reader.cancel()
        await asyncio.gather(reader, return_exceptions=True)
        await controls.close()
        await close(state)
        held.release()
        # The parent's stdin closes after exit. Avoid a leftover thread waiting
        # for EOF keeping this intentionally finite test worker alive.
        import os
        sys.stdout.flush()
        os._exit(0 if failure is None else 1)


@pytest.mark.parametrize('package', [False, True])
@pytest.mark.parametrize('interrupted', [False, True])
async def test_actual_worker_process_exit_remount_and_stop_fence(tmp_path, monkeypatch, package, interrupted):
    import os
    import sys
    from amplifier_web.runtime import RuntimeManager
    home, extra = tmp_path, []
    if package:
        from test_consumer_updates import stage
        from amplifier_web.consumer_updates import selected_runtime
        home, candidate, _, _ = await stage(tmp_path)
        runtime = selected_runtime(candidate['folder'], candidate)
        binding = saved.packaged_binding(home, runtime)
        extra = ['--package-folder', str(runtime.folder), '--package-sha256', runtime.sha256]
    else:
        generation = 'a' * 32
        directory = home / 'updates/releases' / generation
        directory.mkdir(parents=True)
        for name in ('runtime.toml', 'runtime.lock', 'runtime-installed.json', 'validated.json'):
            (directory / name).write_text('{}')
        (directory / 'runtime-project.json').write_text(json.dumps({'project': 'q-' + generation}))
        binding = saved.runtime_binding(home, generation, generation)
    workspace = home / 'workspace'
    workspace.mkdir()
    manager = RuntimeManager(command=[sys.executable, '-u', __file__, '--worker', str(home), *extra],
                             startup_timeout=5)
    manager.home = home
    events = []
    async def emit(kind, payload):
        events.append((kind, payload))
    session = {'id': 'original-native-session', 'workspace': str(workspace), 'interruptionRevision': 0}
    async def wait_for(predicate):
        async with asyncio.timeout(5):
            while not predicate():
                await asyncio.sleep(.01)
    try:
        await manager.start(session, emit)
        row = manager.workers[session['id']]
        # Custom fixture commands omit product runtime preparation. Bind the
        # exact separately prepared receipt so ordinary release checks still run.
        row['execution_runtime'] = binding
        first_pid = row['process'].pid
        await wait_for(lambda: any(k == 'runtime.status' and p.get('event') == 'session.ready' for k, p in events))
        ready = next(p for k, p in events if k == 'runtime.status' and p.get('event') == 'session.ready')
        assert ready['executionSuspensionSupported'] is True
        assert ready['runtimeOwnerId'] == row['runtimeOwnerId']
        await manager._request(session['id'], 'send', text='original request', input_id='original-input')
        await manager.control(session['id'], 'fixture.request')
        await manager.control(session['id'], 'execution.pause', {'epoch': 'maintenance', 'resumeAfterHandoff': True})
        await manager.control(session['id'], 'fixture.reply')
        await wait_for(lambda: any(k == 'runtime.suspension' and p['event'] == 'session.suspended' for k, p in events))
        result = await manager.control(session['id'], 'execution.release', {'epoch': 'maintenance'})
        assert result['released'] is True and session['id'] not in manager.workers
        assert row['process'].returncode == 0
        assert json.loads((home / 'effects.json').read_text()) == []
        status = manager.execution_status(session)
        assert status['state'] == 'paused' and status['released'] and status['resumeAfterHandoff']
        assert status['interruptionRevision'] == 0
        assert status['generationId'] == saved.read(home, session['id'])['envelope']['generation']['id']
        if package:
            assert saved.packaged_references(home) == {runtime.folder}
            with pytest.raises(ValueError, match='Paused work'):
                saved.require_package_unused(home, runtime.folder)
        assert await manager.control(session['id'], 'execution.status') == status
        assert session['id'] not in manager.workers
        # Maintenance's queued-input gate remains closed while its exact planned
        # native continuation resumes. Resume admits no replacement prompt.
        def input_gate(*args):
            raise AssertionError('Native resume must not use ordinary input admission')
        manager.update_input_gate = input_gate
        await manager.resume_planned(session, emit, 'maintenance', guard=lambda: None)
        replacement = manager.workers[session['id']]
        assert replacement['process'].pid != first_pid
        await manager.control(session['id'], 'fixture.request')
        if interrupted:
            # Simulate the reported boundary: the resumed writer saved history
            # and then exited without settling its spent private claim.
            assert await manager.control(session['id'], 'fixture.checkpoint-interrupted') == {'effects': 1}
            claim = saved.read(home, session['id'])
            assert claim['state'] == 'claimed'
            replacement['process'].terminate()
            await replacement['process'].wait()
            await replacement['reader']
            manager.update_input_gate = None
            await manager.start(session, emit)
            fresh = manager.workers[session['id']]
            assert fresh['process'].pid not in {first_pid, replacement['process'].pid}
            await manager._request(session['id'], 'send', text='Fresh request', input_id='fresh-input')
            request = await manager.control(session['id'], 'fixture.request')
            assert 'Fresh request' in request['messages']
            assert await manager.control(session['id'], 'fixture.checkpoint-interrupted') == {'effects': 0}
            sequence = len(events)
            await manager.control(session['id'], 'fixture.reply', {'text': 'Fresh reply'})
            await wait_for(lambda: any(k == 'runtime.generation' and p.get('event') == 'generation.finished'
                                      for k, p in events[sequence:]))
            await manager.stop(session['id'])
            assert fresh['process'].returncode == 0
            assert saved.read(home, session['id']) == claim
            assert json.loads((home / 'effects.json').read_text()) == []
            return
        await manager.control(session['id'], 'fixture.reply', {'text': 'finished'})
        await wait_for(lambda: any(k == 'runtime.generation' and p.get('event') == 'generation.finished' for k, p in events))
        assert saved.read(home, session['id'])['state'] == 'completed'
        await manager.stop(session['id'])
        assert replacement['process'].returncode == 0, (home / 'terminal.json').read_text()
        assert json.loads((home / 'effects.json').read_text()) == [{}]
        assert not saved.retained(saved.read(home, session['id']))
        if package:
            assert not saved.packaged_references(home)
            saved.require_package_unused(home, runtime.folder)
    finally:
        await manager.stop(session['id'])


@pytest.mark.parametrize('disposition', ['resume', 'queued-input', 'cancel'])
@pytest.mark.parametrize('package', [False, True])
async def test_between_turn_real_worker_exit_remount_child_and_cancel(tmp_path, disposition, package):
    import sys
    from amplifier_web.runtime import RuntimeManager
    extra = []
    if package:
        from test_consumer_updates import stage
        from amplifier_web.consumer_updates import selected_runtime
        tmp_path, candidate, _, _ = await stage(tmp_path)
        packaged = selected_runtime(candidate['folder'], candidate)
        binding = saved.packaged_binding(tmp_path, packaged)
        extra = ['--package-folder', str(packaged.folder), '--package-sha256', packaged.sha256]
    generation = 'a' * 32
    directory = tmp_path / 'updates/releases' / generation
    directory.mkdir(parents=True)
    for name in ('runtime.toml', 'runtime.lock', 'runtime-installed.json', 'validated.json'):
        (directory / name).write_text('{}')
    (directory / 'runtime-project.json').write_text(json.dumps({'project': 'q-' + generation}))
    if not package:
        binding = saved.runtime_binding(tmp_path, generation, generation)
    workspace = tmp_path / 'workspace'
    workspace.mkdir()
    manager = RuntimeManager(command=[sys.executable, '-B', '-u', __file__, '--worker',
                                      str(tmp_path), '--between-turns', *extra], startup_timeout=5)
    manager.home = tmp_path
    events = []
    async def emit(kind, payload):
        events.append((kind, payload))
    async def until(predicate):
        async with asyncio.timeout(5):
            while True:
                try:
                    if predicate():
                        return
                except ValueError as error:
                    # The worker replaces the saved controls while this poll reads
                    # them, and the reader refuses a file that changes under it.
                    # That is no result yet: read again.
                    if 'changed while being' not in str(error):
                        raise
                await asyncio.sleep(.01)
    session = {'id': 'original-native-session', 'workspace': str(workspace), 'interruptionRevision': 0}
    try:
        await manager.start(session, emit)
        row = manager.workers[session['id']]
        row['execution_runtime'] = binding
        first_pid = row['process'].pid
        await manager._request(session['id'], 'send', text='parent original request', input_id='original-input')
        await manager.control(session['id'], 'fixture.request')
        await manager.control(session['id'], 'fixture.reply', {'calls': [{
            'id': 'original-child-call', 'name': 'delegate', 'arguments': {'agent': 'worker',
            'instruction': 'child original request', 'context_depth': 'none', 'async': True}}]})
        await manager.control(session['id'], 'fixture.request')
        await manager.control(session['id'], 'fixture.child.request')
        await manager.control(session['id'], 'fixture.reply', {'text': 'parent completed'})
        await until(lambda: any(k == 'runtime.generation' and p.get('event') == 'generation.finished'
                               for k, p in events))
        assert (await manager.control(session['id'], 'execution.status'))['canPause']
        await manager.control(session['id'], 'execution.pause', {'epoch': 'children', 'resumeAfterHandoff': True})
        await manager.control(session['id'], 'fixture.child.reply')
        await until(lambda: any(k == 'runtime.suspension' and p['event'] == 'session.suspended' for k, p in events))
        if disposition == 'queued-input':
            await manager._request(session['id'], 'send', text='next original request', input_id='next-input')
        result = await manager.control(session['id'], 'execution.release', {'epoch': 'children'})
        assert result['released'] and row['process'].returncode == 0
        assert json.loads((tmp_path / 'effects.json').read_text()) == []
        record = saved.read(tmp_path, session['id'])
        assert record['envelope']['generation'] is record['envelope']['turn'] is None and 'frame' not in record
        status = manager.execution_status(session)
        assert status['state'] == 'paused' and status['released'] and 'generationId' not in status
        child_id = record['children'][0]['sessionId']
        if package:
            assert saved.packaged_references(tmp_path) == {packaged.folder}
            assert saved.read(tmp_path, child_id)['runtime'] == binding
        events.clear()
        if disposition == 'cancel':
            session['interruptionRevision'] += 1
            assert await manager.cancel_suspended(session)
            assert saved.read(tmp_path, session['id'])['state'] == 'cancelled'
            assert saved.read(tmp_path, child_id)['state'] == 'cancelled'
            assert await manager.resume_planned(session, emit, 'children') == {'resumed': False, 'state': 'cancelled'}
            assert not manager.workers
            if package:
                assert not saved.packaged_references(tmp_path)
            return
        await manager.resume_planned(session, emit, 'children', guard=lambda: None)
        replacement = manager.workers[session['id']]
        assert replacement['process'].pid != first_pid
        request = await manager.control(session['id'], 'fixture.child.request')
        assert request['messages'].count('child original request') == 1
        assert saved.read(tmp_path, child_id)['state'] == 'claimed'
        assert not any(k == 'runtime.generation' and p.get('initial_input_id') == 'original-input' for k, p in events)
        if disposition == 'queued-input':
            request = await manager.control(session['id'], 'fixture.request')
            assert request['messages'].count('next original request') == 1
            await manager.control(session['id'], 'fixture.reply', {'text': 'next input completed'})
            await until(lambda: any(k == 'runtime.generation' and p.get('event') == 'generation.finished' for k, p in events))
            events.clear()
        else:
            assert not any(k == 'runtime.generation' and p.get('event') == 'generation.started' for k, p in events)
        await manager.control(session['id'], 'fixture.child.reply', {'text': 'child completed'})
        request = await manager.control(session['id'], 'fixture.request')
        assert request['messages'].count('parent original request') == 1
        await manager.control(session['id'], 'fixture.reply', {'text': 'report completed'})
        await until(lambda: saved.read(tmp_path, session['id'])['state'] == 'completed')
        await manager.stop(session['id'])
        assert replacement['process'].returncode == 0, (tmp_path / 'terminal.json').read_text()
        assert json.loads((tmp_path / 'effects.json').read_text()) == [{}]
        assert saved.read(tmp_path, child_id)['state'] == 'completed'
        if package:
            assert not saved.packaged_references(tmp_path)
    finally:
        await manager.stop(session['id'])


@pytest.mark.parametrize('boundary', ['cancel-during-release', 'missing-terminal', 'cancelled-reader', 'requested'])
async def test_shutdown_pause_never_resumes_cancelled_or_unconfirmed_execution(tmp_path, monkeypatch, boundary):
    import sys
    from amplifier_web.runtime import RuntimeManager, RuntimeHostClosingError
    generation = 'a' * 32
    directory = tmp_path / 'updates/releases' / generation
    directory.mkdir(parents=True)
    for name in ('runtime.toml', 'runtime.lock', 'runtime-installed.json', 'validated.json'):
        (directory / name).write_text('{}')
    (directory / 'runtime-project.json').write_text(json.dumps({'project': 'q-' + generation}))
    workspace = tmp_path / 'workspace'
    workspace.mkdir()
    command = [sys.executable, '-B', '-u', __file__, '--worker', str(tmp_path)]
    if boundary == 'missing-terminal':
        command.append('--omit-release-proof')
    manager = RuntimeManager(command=command, startup_timeout=5)
    manager.home = tmp_path
    events, writes = [], []
    async def emit(kind, payload):
        events.append((kind, payload))
    async def until(predicate):
        async with asyncio.timeout(5):
            while not predicate():
                await asyncio.sleep(.01)
    session = {'id': 'original-native-session', 'workspace': str(workspace), 'interruptionRevision': 0}
    cancel = None
    try:
        await manager.start(session, emit)
        row = manager.workers[session['id']]
        row['execution_runtime'] = saved.runtime_binding(tmp_path, generation, generation)
        await manager._request(session['id'], 'send', text='original request', input_id='original-input')
        await manager.control(session['id'], 'fixture.request')
        await manager.control(session['id'], 'execution.pause', {'epoch': 'shutdown'})
        if boundary != 'requested':
            await manager.control(session['id'], 'fixture.reply')
            await until(lambda: any(k == 'runtime.suspension' and p['event'] == 'session.suspended'
                                   for k, p in events))
        else:
            assert saved.read(tmp_path, session['id'])['state'] == 'requested'
        original_write = manager._write
        async def write(owner, command):
            nonlocal cancel
            writes.append(command)
            await original_write(owner, command)
            if boundary == 'cancelled-reader' and command.get('operation') == 'execution.release':
                owner['reader'].cancel()
            if boundary == 'cancel-during-release' and command.get('operation') == 'execution.release':
                # The original release has crossed the pipe before explicit
                # Cancel wins. Coalesced stop settlement must still revoke it.
                cancel = asyncio.create_task(manager.stop(session['id']))
                await until(lambda: owner.get('stop_reason') == 'stopped')
        monkeypatch.setattr(manager, '_write', write)
        await manager.close()
        if cancel:
            await cancel
        assert row['process'].returncode == 0
        assert not manager.workers
        assert saved.read(tmp_path, session['id'])['state'] == 'cancelled'
        assert json.loads((tmp_path / 'effects.json').read_text()) == []
        assert not any(k == 'runtime.ended' and p['status'] == 'paused' for k, p in events)
        assert [p.get('operation', p['op']) for p in writes] == [
            'stop' if boundary == 'requested' else 'execution.release']
        # Closing never reopens ordinary admission for the private release.
        with pytest.raises(RuntimeHostClosingError):
            await manager.start(session, emit)
        replacement = RuntimeManager(command=command, startup_timeout=5)
        replacement.home = tmp_path
        assert replacement.execution_status(session)['state'] == 'cancelled'
        assert await replacement.resume_planned(session, emit, 'shutdown', guard=lambda: None) == {
            'resumed': False, 'state': 'cancelled'}
        assert not replacement.workers
    finally:
        await manager.stop(session['id'])


def _paused_record(identity='native'):
    frame = {'id': 'frame'}
    return {'version': 1, 'state': 'paused', 'epoch': 'epoch', 'sessionId': identity,
            'revision': 3, 'interruptionRevision': 2, 'runtime': BINDING,
            'resumeAfterHandoff': True, 'frame': frame, 'children': [],
            'envelope': {'session_id': identity, 'epoch': 'epoch',
                         'generation': {'id': 'generation'}, 'turn': {'continuation': frame}}}


def _between_record():
    record = _paused_record()
    record.pop('frame')
    record['envelope'].update(version=1, engine='loop-live', generation=None, turn=None,
                              boundary={'history': 'a' * 64, 'configuration': 'b' * 64})
    return record


@pytest.mark.parametrize('change', ['frame', 'generation', 'turn', 'history', 'epoch', 'session', 'checkpoint', 'child'])
def test_between_turn_record_requires_exact_native_boundary(change):
    record = _between_record()
    assert saved.validate(record, 'native') is record
    if change == 'frame':
        record['frame'] = {'id': 'invented'}
    elif change in {'generation', 'turn'}:
        record['envelope'][change] = {}
    elif change == 'history':
        record['envelope']['boundary']['history'] = 'not a fingerprint'
    elif change == 'epoch':
        record['envelope']['epoch'] = 'another'
    elif change == 'session':
        record['envelope']['session_id'] = 'another'
    elif change == 'checkpoint':
        record['state'] = 'checkpointed'
    else:
        record['kind'] = 'child'
    with pytest.raises(ValueError):
        saved.validate(record, 'native')


@pytest.mark.parametrize('completion_race', [False, True])
def test_between_turn_projection_never_reopens_completed_parent(tmp_path, completion_race):
    import copy
    from amplifier_web.execution import suspension_event, restore_suspension
    turn = {'id': 'original', 'generationId': 'generation', 'runtimeOwnerId': 'original-owner',
            'phase': 'completed', 'endedAt': 1}
    session = {'id': 'native', 'status': 'working', 'interruptionRevision': 2,
               'execution': {'currentTurnId': 'original', 'turns': [copy.deepcopy(turn)], 'nodes': []},
               'workers': [{'id': 'paused-job', 'kind': 'job', 'callId': 'call',
                            'runtimeOwnerId': 'original-owner', 'status': 'running', 'event': 'job.paused'},
                           {'id': 'other-job', 'runtimeOwnerId': 'other-owner', 'status': 'running'},
                           {'id': 'finished-job', 'runtimeOwnerId': 'original-owner', 'status': 'completed'}]}
    payload = {'runtimeOwnerId': 'original-owner', 'event': 'session.pause_requested',
               'epoch': 'epoch', 'interruptionRevision': 2, 'generation_id': None}
    assert not suspension_event(session, payload, current_owner='different-owner')
    assert suspension_event(session, payload, current_owner='original-owner')
    if completion_race:
        session['executionSuspension']['generationId'] = 'generation'
    paused = {**payload, 'event': 'session.suspended'}
    assert suspension_event(session, paused, current_owner='original-owner')
    assert session['execution']['turns'] == [turn]
    assert [row['status'] for row in session['workers']] == ['paused', 'running', 'completed']
    saved.save(tmp_path, 'native', _between_record(), lambda: None)
    assert restore_suspension(session, tmp_path)
    assert session['execution']['turns'] == [turn] and session['status'] == 'paused'
    assert not suspension_event(session, {**paused, 'epoch': 'stale'}, current_owner='replacement')
    resumed = {**payload, 'event': 'session.execution_resumed', 'runtimeOwnerId': 'replacement'}
    assert suspension_event(session, resumed, current_owner='replacement')
    assert session['execution']['turns'] == [turn]
    assert 'generationId' not in session['executionSuspension']
    confirmed = copy.deepcopy(session)
    assert not suspension_event(session, {**resumed, 'event': 'session.resuming'}, current_owner='replacement')
    assert session == confirmed and session['status'] == 'working'
    session['interruptionRevision'] += 1
    assert not restore_suspension(session, tmp_path)


@pytest.mark.parametrize('between', [False, True])
@pytest.mark.parametrize('kind', ['job', 'session'])
@pytest.mark.parametrize('mismatch', [None, 'owner', 'identity', 'call', 'terminal', 'epoch', 'cancel'])
def test_restore_paused_delegation_uses_exact_saved_owner_and_work(tmp_path, between, kind, mismatch):
    import copy
    from amplifier_web.execution import restore_suspension
    record = _between_record() if between else _paused_record()
    record['envelope']['jobs'] = [{'job_id': 'job', 'call_id': 'call'}]
    record['children'] = [{'sessionId': 'child', 'workspace': str(tmp_path), 'delegation': {
        'parent_session_id': 'native', 'child_session_id': 'child', 'tool_call_id': 'call'}}]
    saved.save(tmp_path, 'native', record, lambda: None)
    worker = {'id': 'job' if kind == 'job' else 'child', 'kind': kind, 'callId': 'call',
              'runtimeOwnerId': 'owner', 'status': 'running'}
    marker = {'state': 'paused', 'epoch': 'epoch', 'runtimeOwnerId': 'owner'}
    if not between:
        marker['generationId'] = 'generation'
    session = {'id': 'native', 'status': 'paused', 'interruptionRevision': 2,
               'executionSuspension': marker, 'workers': [worker],
               'execution': {'currentTurnId': 'original', 'turns': [{'id': 'original',
                   'phase': 'completed' if between else 'paused',
                   'generationId': 'generation', **({'endedAt': 1} if between else {})}], 'nodes': []}}
    if mismatch == 'owner':
        worker['runtimeOwnerId'] = 'other-owner'
    elif mismatch == 'identity':
        worker['id'] = 'other-job'
    elif mismatch == 'call':
        worker['callId'] = 'reused-job-new-call'
    elif mismatch == 'terminal':
        worker['status'] = 'error'
    elif mismatch == 'epoch':
        marker['epoch'] = 'another-pause'
    elif mismatch == 'cancel':
        session['interruptionRevision'] += 1
    original = copy.deepcopy(session)
    assert restore_suspension(session, tmp_path) is (mismatch not in {'epoch', 'cancel'})
    assert worker['status'] == ('paused' if mismatch is None else original['workers'][0]['status'])
    assert session['execution'] == original['execution']
    assert saved.read(tmp_path, 'native') == record  # Projection only; no continuation repair or replay.


def test_between_turn_pause_releases_update_gate_only_after_native_release(tmp_path):
    from amplifier_web.execution import suspension_event
    from amplifier_web.update_blockers import blockers
    session = {'id': 'native', 'status': 'working', 'interruptionRevision': 2,
               'workers': [{'id': 'job', 'kind': 'job', 'callId': 'call',
                            'runtimeOwnerId': 'owner', 'status': 'running', 'event': 'job.paused'}],
               'execution': {'turns': []}}
    status = {'supported': True, 'state': 'paused', 'epoch': 'epoch', 'released': False}
    runtime = SimpleNamespace(workers={}, _preparations={}, has_pending_operations=lambda: False,
                              execution_status=lambda row: status)
    service = SimpleNamespace(state={'sessions': [session]}, runtime=runtime)
    event = {'runtimeOwnerId': 'owner', 'event': 'session.pause_requested',
             'epoch': 'epoch', 'interruptionRevision': 2, 'generation_id': None}
    assert suspension_event(session, event, current_owner='owner')
    assert suspension_event(session, {**event, 'event': 'session.suspended'}, current_owner='owner')
    assert [row['kind'] for row in blockers(service)] == ['conversation']
    status['released'] = True
    assert blockers(service) == []


async def test_cold_cancel_uses_original_writer_and_cannot_resume(tmp_path):
    from amplifier_foundation.session import SharedSessionStore, SessionBusyError
    from amplifier_web.runtime import RuntimeManager
    workspace = tmp_path / 'workspace'
    workspace.mkdir()
    manager = RuntimeManager()
    manager.home = tmp_path
    session = {'id': 'native', 'workspace': str(workspace), 'interruptionRevision': 2}
    saved.save(tmp_path, 'native', _paused_record(), lambda: None)
    held = SharedSessionStore(workspace, 'native').acquire(app='other-native-writer')
    try:
        assert manager.execution_status(session)['released'] is False
        with pytest.raises(SessionBusyError):
            await manager.cancel_suspended(session)
        assert saved.read(tmp_path, 'native')['state'] == 'paused'
    finally:
        held.release()
    session['interruptionRevision'] = 3
    assert manager.execution_status(session)['state'] == 'cancel-pending'
    assert await manager.cancel_suspended(session)
    assert saved.read(tmp_path, 'native')['state'] == 'cancelled'
    result = await manager.resume_planned(session, None, 'epoch', guard=lambda: None)
    assert result == {'resumed': False, 'state': 'cancelled'}
    assert not manager.workers


def test_suspension_projection_rejects_stale_owner_and_stop_and_preserves_restart(tmp_path):
    import copy
    from amplifier_web.execution import suspension_event, restore_suspension, interrupt_unfinished
    session = {'id': 'native', 'status': 'working', 'interruptionRevision': 2,
               'execution': {'currentTurnId': 'input', 'turns': [
                   {'id': 'input', 'inputId': 'input', 'phase': 'running',
                    'generationId': 'generation', 'runtimeOwnerId': 'old-owner'}], 'nodes': []}}
    payload = {'runtimeOwnerId': 'old-owner', 'event': 'session.pause_requested', 'epoch': 'epoch',
               'interruptionRevision': 2, 'generation_id': 'generation'}
    original = copy.deepcopy(session)
    assert not suspension_event(session, {**payload, 'runtimeOwnerId': 'stranger'})
    assert session == original
    assert suspension_event(session, payload)
    assert suspension_event(session, {**payload, 'event': 'session.suspended'})
    saved.save(tmp_path, 'native', _paused_record(), lambda: None)
    assert restore_suspension(session, tmp_path)
    assert session['status'] == session['execution']['turns'][0]['phase'] == 'paused'
    # A new current worker can report restored state only for the same epoch.
    resumed = {**payload, 'event': 'session.execution_resumed', 'runtimeOwnerId': 'replacement'}
    assert not suspension_event(session, resumed)
    assert not suspension_event(session, {**resumed, 'epoch': 'other'}, current_owner='replacement')
    assert suspension_event(session, resumed, current_owner='replacement')
    assert session['execution']['turns'][0]['runtimeOwnerId'] == 'replacement'
    confirmed = copy.deepcopy(session)
    assert not suspension_event(session, {**resumed, 'event': 'session.resuming'}, current_owner='replacement')
    assert session == confirmed and session['status'] == 'working'
    assert not suspension_event(session, {**payload, 'event': 'session.suspended'})
    session['interruptionRevision'] += 1
    assert not suspension_event(session, resumed, current_owner='replacement')
    assert not restore_suspension(session, tmp_path)
    interrupt_unfinished(session)
    assert session['status'] == 'interrupted'


def test_paused_settings_intent_is_quiescent_but_never_applied_by_update_gate(tmp_path):
    import copy
    from test_update_blockers import legacy_service
    from amplifier_web.runtime import RuntimeManager
    from amplifier_web.update_blockers import _settings_hold
    service = legacy_service()
    service.runtime = RuntimeManager()
    service.runtime.home = tmp_path
    session = service.state['sessions'][0]
    session.update(status='paused', configurationPending=True, workspace=str(tmp_path), interruptionRevision=2,
                   executionSuspension={'epoch': 'epoch'},
                   execution={'turns': [{'id': 'original', 'phase': 'paused'}]})
    saved.save(tmp_path, session['id'], _paused_record(session['id']), lambda: None)
    before = copy.deepcopy(session)
    assert _settings_hold(service, session)['quiescent'] is True
    assert session == before
    service.runtime.workers[session['id']] = {'runtimeOwnerId': 'still-releasing'}
    assert _settings_hold(service, session)['quiescent'] is False


@pytest.mark.parametrize('root_state', ['paused', 'cancelled'])
async def test_cold_cancel_settles_descendants_before_releasing_root(tmp_path, root_state):
    from amplifier_foundation.session import SharedSessionStore, SessionBusyError
    from amplifier_web.runtime import RuntimeManager
    workspace = tmp_path / 'workspace'
    workspace.mkdir()
    manager = RuntimeManager()
    manager.home = tmp_path
    session = {'id': 'native', 'workspace': str(workspace), 'interruptionRevision': 3}
    child = {**_paused_record('child'), 'kind': 'child', 'workspace': str(workspace),
             'delegation': {'parent_session_id': 'native', 'child_session_id': 'child', 'tool_call_id': 'call'}}
    child.pop('envelope')
    saved.save(tmp_path, 'native', {**_paused_record(), 'state': root_state,
        'children': [{key: child[key] for key in ('sessionId', 'workspace', 'delegation')}]}, lambda: None)
    saved.save(tmp_path, 'child', child, lambda: None)
    held = SharedSessionStore(workspace, 'child').acquire(app='original-child')
    try:
        with pytest.raises(SessionBusyError):
            await manager.cancel_suspended(session)
        assert saved.read(tmp_path, 'native')['state'] == root_state
        assert saved.read(tmp_path, 'child')['state'] == 'paused'
    finally:
        held.release()
    assert await manager.cancel_suspended(session)
    assert saved.read(tmp_path, 'native')['state'] == saved.read(tmp_path, 'child')['state'] == 'cancelled'
    assert not manager.workers


@pytest.mark.parametrize('unrelated', [0, 1000])
async def test_cancel_reads_only_its_retained_children(tmp_path, monkeypatch, unrelated):
    from amplifier_foundation.session import SharedSessionStore
    child = {**_paused_record('child'), 'kind': 'child', 'workspace': str(tmp_path),
             'delegation': {'parent_session_id': 'native', 'child_session_id': 'child', 'tool_call_id': 'call'}}
    reference = {key: child[key] for key in ('sessionId', 'workspace', 'delegation')}
    saved.save(tmp_path, 'native', {**_paused_record(), 'children': [reference]}, lambda: None)
    saved.save(tmp_path, 'child', child, lambda: None)
    for number in range(unrelated):
        path = tmp_path / 'sessions' / f'unrelated-{number}' / 'control-state.json'
        path.parent.mkdir()
        path.write_text('{malformed unrelated conversation' + 'x' * 1024)
    native_read, reads = saved.read, []

    def observed(home, identity):
        assert identity in {'native', 'child'}, 'Cancel must not read unrelated conversation state'
        reads.append(identity)
        return native_read(home, identity)

    monkeypatch.setattr(saved, 'read', observed)
    held = SharedSessionStore(tmp_path, 'native').acquire(app='cancel-owner')
    try:
        assert await saved.cancel_saved_children(tmp_path, 'native', held.check)
    finally:
        held.release()
    assert reads == ['native', 'child', 'child']
    assert native_read(tmp_path, 'child')['state'] == 'cancelled'


@pytest.mark.parametrize('condition', ['missing', 'unreadable', 'changed_epoch'])
async def test_partial_child_reference_requires_its_writer_and_exact_record(tmp_path, condition):
    from amplifier_foundation.session import SharedSessionStore, SessionBusyError
    from amplifier_web.runtime import RuntimeManager
    child = {**_paused_record('child'), 'kind': 'child', 'workspace': str(tmp_path),
             'delegation': {'parent_session_id': 'native', 'child_session_id': 'child', 'tool_call_id': 'call'}}
    root = {**_paused_record(), 'state': 'requested',
            'children': [{key: child[key] for key in ('sessionId', 'workspace', 'delegation')}]}
    root.pop('frame'); root.pop('envelope')
    saved.save(tmp_path, 'native', root, lambda: None)
    manager = RuntimeManager()
    manager.home = tmp_path
    session = {'id': 'native', 'workspace': str(tmp_path), 'interruptionRevision': 3}
    if condition == 'missing':
        held = SharedSessionStore(tmp_path, 'child').acquire(app='still-preparing-child')
        try:
            with pytest.raises(SessionBusyError):
                await manager.cancel_suspended(session)
            assert saved.read(tmp_path, 'native')['state'] == 'requested'
        finally:
            held.release()
        assert await manager.cancel_suspended(session)
        assert saved.read(tmp_path, 'native')['state'] == 'cancelled'
        assert saved.read(tmp_path, 'child') is None
    else:
        if condition == 'unreadable':
            target = saved.path(tmp_path, 'child')
            target.parent.mkdir()
            target.write_text('{broken child record')
        else:
            child.pop('envelope')
            saved.save(tmp_path, 'child', {**child, 'epoch': 'changed'}, lambda: None)
        with pytest.raises(ValueError):
            await manager.cancel_suspended(session)
        assert saved.read(tmp_path, 'native')['state'] == 'requested'


def test_manual_pause_never_authorizes_update_before_real_process_release(tmp_path):
    from amplifier_web.runtime import RuntimeManager
    from amplifier_web.update_blockers import blockers, working_sessions
    from amplifier_foundation.session import SharedSessionStore
    manager = RuntimeManager()
    manager.home = tmp_path
    session = {'id': 'native', 'workspace': str(tmp_path), 'interruptionRevision': 2,
               'executionSuspension': {'epoch': 'epoch'}, 'status': 'paused'}
    service = SimpleNamespace(runtime=manager, state={'sessions': [session]})
    assert blockers(service)  # A display marker alone is insufficient.
    saved.save(tmp_path, 'native', _paused_record(), lambda: None)
    held = SharedSessionStore(tmp_path, 'native').acquire(app='original-paused-process')
    try:
        assert blockers(service) and working_sessions(service) == 1
    finally:
        held.release()
    assert blockers(service) == [] and working_sessions(service) == 0
    for state in ('pausing', 'resuming'):
        session['status'] = state
        assert blockers(service) and working_sessions(service) == 1
    session['status'] = 'paused'
    manager.workers['native'] = {'runtimeOwnerId': 'still-closing', 'process': SimpleNamespace(returncode=0)}
    assert blockers(service) and working_sessions(service) == 1
    manager.workers.clear()
    session['interruptionRevision'] = 3
    assert blockers(service) and working_sessions(service) == 1


async def test_cold_cancel_keeps_root_retained_when_stop_owner_changes(tmp_path, monkeypatch):
    from amplifier_web.runtime import RuntimeManager
    workspace = tmp_path / 'workspace'
    workspace.mkdir()
    manager = RuntimeManager()
    manager.home = tmp_path
    session = {'id': 'native', 'workspace': str(workspace), 'interruptionRevision': 3}
    saved.save(tmp_path, 'native', _paused_record(), lambda: None)
    entered, release = asyncio.Event(), asyncio.Event()
    async def settle(home, identity, check):
        entered.set()
        await release.wait()
        check()
    monkeypatch.setattr(saved, 'cancel_saved_children', settle)
    task = asyncio.create_task(manager.cancel_suspended(session))
    await entered.wait()
    session['interruptionRevision'] += 1
    release.set()
    with pytest.raises(RuntimeError, match='Stop owner changed'):
        await task
    assert saved.read(tmp_path, 'native')['state'] == 'paused'
    # Failed cancellation released the writer and admission, without remounting.
    from amplifier_foundation.session import SharedSessionStore
    held = SharedSessionStore(workspace, 'native').acquire(app='cancellation-observer')
    held.release()
    assert not manager._locks['native'].locked() and not manager.workers


async def test_cold_cancel_does_not_import_worker_only_native_modules(tmp_path):
    import sys
    from pathlib import Path
    # The installed host intentionally has no loop modules. A development test
    # environment must not hide a host import of the worker's child adapter.
    script = '''
import asyncio, builtins, sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
original = builtins.__import__
def checked(name, *args, **kwargs):
    if name.startswith('amplifier_module_'):
        raise AssertionError('Cold host imported a worker-only module: ' + name)
    return original(name, *args, **kwargs)
builtins.__import__ = checked
from amplifier_web.runtime import RuntimeManager
from amplifier_web.execution_suspension import save, read
home = Path(sys.argv[2])
manager = RuntimeManager()
manager.home = home
save(home, 'root', {'version': 1, 'state': 'requested', 'epoch': 'pause',
    'sessionId': 'root', 'revision': 1, 'interruptionRevision': 1,
    'runtime': {'kind': 'generation'}, 'children': []}, lambda: None)
asyncio.run(manager.cancel_suspended({'id': 'root', 'workspace': str(home), 'interruptionRevision': 2}))
assert read(home, 'root')['state'] == 'cancelled'
'''
    process = await asyncio.create_subprocess_exec(sys.executable, '-I', '-B', '-c', script,
        str(Path(__file__).resolve().parents[1]), str(tmp_path),
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
    stdout, stderr = await asyncio.wait_for(process.communicate(), 10)
    assert process.returncode == 0, stderr.decode()


async def test_pause_capability_is_current_worker_metadata_not_restored_authority(tmp_path):
    from amplifier_web.service import AppService, AppError
    from amplifier_web.runtime import normalize_event
    from test_service import Runtime as ServiceRuntime
    runtime = ServiceRuntime()
    runtime.workers = {}
    app = AppService(tmp_path, runtime, workspace=tmp_path)
    try:
        await app.dispatch('session.create', {})
        session = app._session()
        sid = session['id']
        runtime.workers[sid] = {'runtimeOwnerId': 'current'}
        kind, payload = normalize_event({'type': 'session.ready',
            'executionSuspensionSupported': True, 'frame': {'private': 'not public'}}, sid)
        assert 'frame' not in payload
        await app.on_runtime_event(kind, {**payload, 'runtimeOwnerId': 'retired'})
        assert not session.get('executionSuspensionSupported')
        await app.on_runtime_event(kind, {**payload, 'runtimeOwnerId': 'current'})
        assert session['executionSuspensionSupported'] is True
        for operation in ('execution.pause', 'execution.resume', 'execution.release', 'execution.status'):
            with pytest.raises(AppError, match='native execution controls are private'):
                await app.dispatch('runtime.control', {'sessionId': sid, 'operation': operation})
        runtime.workers.clear()
    finally:
        await app.close()
    restored = AppService(tmp_path, ServiceRuntime(), workspace=tmp_path)
    try:
        assert restored._session(sid)['executionSuspensionSupported'] is False
        assert not restored.runtime.started and not restored.runtime.sent
    finally:
        await restored.close()


@pytest.mark.parametrize('support', [None, False, True])
async def test_public_controls_require_actual_native_suspension_support(tmp_path, monkeypatch, support):
    from test_task_continuity import controls
    monkeypatch.setenv('AMPLIFIER_WEB_HOME', str(tmp_path))
    control = controls('capability')
    if support is not None:
        control.coordinator.register_capability('web.execution.suspension',
            SimpleNamespace(status=lambda: {'supported': support}))
    try:
        assert control.capabilities()['executionSuspension'] is (support is True)
    finally:
        await control.close()


@pytest.mark.parametrize('disposition', ['unreadable', 'missing-reader', 'absent', 'claimed', 'cancel-pending', 'completed'])
async def test_pending_configuration_needs_proved_terminal_suspension(tmp_path, disposition):
    from amplifier_web.service import AppService
    from test_service import Runtime as ServiceRuntime
    runtime = ServiceRuntime()
    runtime.workers = {}
    if disposition == 'unreadable':
        def unreadable(session):
            raise ValueError('Saved execution controls are malformed')
        runtime.execution_status = unreadable
    elif disposition != 'missing-reader':
        runtime.execution_status = lambda session: {'state': disposition}
    app = AppService(tmp_path, runtime, workspace=tmp_path)
    try:
        await app.dispatch('session.create', {})
        session = app._session()
        session.update(status='idle', configurationPending=True,
                       executionSuspension={'state': 'resuming', 'epoch': 'original'})
        assert app._claim_configuration_refresh(session) is None
        assert session['configurationPending'] is (disposition != 'completed')
        assert not runtime.started and not runtime.sent
    finally:
        await app.close()


@pytest.mark.parametrize('record_state', ['paused', 'cancelled', 'claimed', 'missing'])
@pytest.mark.parametrize('dormant', [False, True])
async def test_app_restart_retains_only_proved_pause_without_replaying_inputs(tmp_path, record_state, dormant):
    import copy
    from amplifier_web.service import AppService
    from test_service import Runtime as ServiceRuntime
    from amplifier_web.execution import suspension_event
    app = AppService(tmp_path, ServiceRuntime(), workspace=tmp_path)
    await app.dispatch('session.create', {})
    session = app._session()
    sid = session['id']
    session.update(status='working', interruptionRevision=2, configurationPending=True,
        configurationIntent={'status': 'pending', 'revision': 5},
        messages=[{'id': 'original-message', 'role': 'user', 'text': 'continue this', 'inputId': 'input',
                   'createdAt': 1, 'delivery': {'status': 'sending'}, 'steering': {'disposition': 'queued'}}],
        execution={'currentTurnId': 'input', 'turns': [
            {'id': 'input', 'inputId': 'input', 'phase': 'running',
             'generationId': 'generation', 'runtimeOwnerId': 'old-owner'}], 'nodes': []},
        workers=[{'id': 'child', 'parentSessionId': sid, 'status': 'running', 'runtimeOwnerId': 'old-owner'}])
    payload = {'runtimeOwnerId': 'old-owner', 'event': 'session.pause_requested', 'epoch': 'epoch',
               'interruptionRevision': 2, 'generation_id': 'generation'}
    assert suspension_event(session, payload)
    assert suspension_event(session, {**payload, 'event': 'session.suspended'})
    original = copy.deepcopy(session)
    if record_state != 'missing':
        record = {**_paused_record(sid), 'state': record_state}
        saved.save(tmp_path, sid, record, lambda: None)
    app._save()
    await app.close()
    runtime = ServiceRuntime()
    restored = AppService(tmp_path, runtime, workspace=tmp_path)
    try:
        if dormant:
            # Simulate ordinary working-set eviction: the durable owner remains
            # authoritative and its first keyed admission must run recovery too.
            restored._state['sessions'][:] = [row for row in restored._state['sessions'] if row['id'] != sid]
            restored._session_projection_refs.pop(sid, None)
        current = restored._session(sid)
        assert current['configurationPending'] is True
        assert current['configurationIntent'] == original['configurationIntent']
        if record_state == 'paused':
            assert current['status'] == current['execution']['turns'][0]['phase'] == 'paused'
            assert current['messages'] == original['messages']
            assert current['workers'] == original['workers']
            assert 'endedAt' not in current['execution']['turns'][0]
        else:
            assert current['status'] == current['execution']['turns'][0]['phase'] == 'interrupted'
            assert current['workers'][0]['status'] == 'interrupted'
        assert not runtime.started and not runtime.sent and not runtime.stopped
    finally:
        await restored.close()


if __name__ == '__main__':
    import sys
    asyncio.run(_process_worker(sys.argv[2]))
