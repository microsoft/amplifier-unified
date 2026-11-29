"""Maintenance reaches existing work without replacing its native execution."""
import asyncio
import copy
from collections import deque
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from amplifier_module_loop_live.jobs import JobControl
from amplifier_module_loop_live.runtime import Input, Runtime
from amplifier_web.handoff_boundary import inspect
from amplifier_web.handoff_maintenance import install, wake


class Hooks:
    def __init__(self):
        self.rows = {}

    def register(self, event, callback, **kwargs):
        self.rows.setdefault(event, []).append(callback)
        return lambda: self.rows[event].remove(callback)

    async def emit(self, event, data=None):
        return [await callback(event, data or {}) for callback in tuple(self.rows.get(event, []))]


async def fixture(*, late=False):
    runtime = Runtime()
    await runtime.emit('generation.started', generation_id='original')
    child_task = asyncio.create_task(asyncio.Event().wait())
    checkpoint = AsyncMock()
    caps = {'web.worker_run': 'run', 'live.checkpoint': checkpoint}
    coordinator = SimpleNamespace(session_id='child', get_capability=caps.get, hooks=Hooks(),
        cancellation=SimpleNamespace(is_cancelled=False),
        session_state={'goal': {'condition': 'Finish actual work', 'turns_used': 3}})
    child = SimpleNamespace(session_id='child', coordinator=coordinator)
    entry = {'sessionId': 'child', 'parentSessionId': 'root', 'runId': 'run', 'task': child_task}
    registry = SimpleNamespace(admissions={'run': entry}, sessions={} if late else {'child': child})
    root = SimpleNamespace(coordinator=SimpleNamespace(get_capability=lambda name: registry if name == 'live.children' else None))
    marker = {'id': 'boundary', 'saveAndYield': True, 'updateCurrent': lambda: True,
              'drain': {'children': {'run': entry}}, 'unregister': Mock()}
    worker = SimpleNamespace(session=root, runtime=runtime, stop_revision=0,
                             shutdown=asyncio.Event(), _handoff_boundary=marker)
    return worker, marker, registry, child, child_task, checkpoint


async def cleanup(marker, child_task):
    marker['unregister']()
    child_task.cancel()
    await asyncio.gather(child_task, return_exceptions=True)


@pytest.mark.asyncio
@pytest.mark.skipif(not hasattr(Runtime, 'request_maintenance'),
                    reason='Paired loop-live maintenance-wake revision is required')
async def test_parent_wait_wakes_and_exact_child_returns_partial_progress():
    worker, marker, registry, child, task, checkpoint = await fixture()
    job = {'call_id': 'original-call', 'status': 'pending', 'task': task}
    control = JobControl(SimpleNamespace(runtime=worker.runtime, pending=deque(), jobs={'original-job': job}))
    waiting = asyncio.create_task(control.execute({'action': 'wait', 'job_id': 'original-job'}))
    try:
        await asyncio.sleep(0)
        install(worker, marker)
        await wake(worker, marker)
        result = await asyncio.wait_for(waiting, 1)
        assert result.output['wake_reason'] == 'maintenance' and not result.output['settled']
        assert job['task'] is task and not task.done() and not worker.runtime.accepted
        hints = await child.coordinator.hooks.emit('provider:request')
        assert hints[0].action == 'inject_context' and hints[0].context_injection_role == 'system'
        assert 'what remains' in hints[0].context_injection
        assert 'not a claim' in hints[0].context_injection
        assert not task.done()
        assert (await child.coordinator.hooks.emit('provider:request'))[0].action == 'inject_context'
        original = child.coordinator.session_state['goal']
        await child.coordinator.hooks.emit('orchestrator:goal_progress',
            {'state': 'continuing', 'session_id': 'child', 'condition': original['condition'], 'turn': 3})
        assert child.coordinator.session_state['goal'] == original
        assert child.coordinator.session_state['goal'] is not original
        checkpoint.assert_awaited_once()
        assert not worker.runtime.stop_requested
    finally:
        if not waiting.done():
            waiting.cancel()
        await cleanup(marker, task)
        await asyncio.gather(waiting, return_exceptions=True)


@pytest.mark.asyncio
@pytest.mark.parametrize('change', ['stop', 'child-stop', 'replace-child', 'replace-entry',
                                   'new-intent', 'replace-boundary', 'returned', 'changed-run'])
async def test_hint_does_not_cross_stop_or_owner_boundary(change):
    worker, marker, registry, child, task, checkpoint = await fixture()
    try:
        install(worker, marker)
        # Invalidation must remove an already visible maintenance request too.
        assert (await child.coordinator.hooks.emit('provider:request'))[0].action == 'inject_context'
        original_goal = child.coordinator.session_state['goal']
        if change == 'stop':
            worker.stop_revision += 1
        elif change == 'child-stop':
            child.coordinator.cancellation.is_cancelled = True
        elif change == 'replace-child':
            registry.sessions['child'] = object()
        elif change == 'replace-entry':
            registry.admissions['run'] = dict(registry.admissions['run'])
        elif change == 'new-intent':
            marker['updateCurrent'] = lambda: False
        elif change == 'replace-boundary':
            worker._handoff_boundary = dict(marker)
        elif change == 'returned':
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        else:
            child.coordinator.get_capability = lambda name: 'other-run' if name == 'web.worker_run' else None
        assert (await child.coordinator.hooks.emit('provider:request'))[0].action == 'continue'
        await child.coordinator.hooks.emit('orchestrator:goal_progress',
            {'state': 'continuing', 'condition': original_goal['condition'], 'turn': 3})
        checkpoint.assert_not_awaited()
        assert child.coordinator.session_state['goal'] is original_goal
        assert task.done() is (change == 'returned')
    finally:
        await cleanup(marker, task)


@pytest.mark.asyncio
async def test_late_admitted_preparation_registers_once_and_removal_restores_observer():
    worker, marker, registry, child, task, checkpoint = await fixture(late=True)
    prior = registry.maintenance_ready = Mock()
    try:
        install(worker, marker)
        assert not child.coordinator.hooks.rows
        registry.sessions['child'] = child
        registry.maintenance_ready(child)
        registry.maintenance_ready(child)
        assert len(child.coordinator.hooks.rows['provider:request']) == 1
        assert prior.call_count == 2
        assert (await child.coordinator.hooks.emit('provider:request'))[0].action == 'inject_context'
        await wake(worker, marker)
        if hasattr(worker.runtime, 'maintenance_pending'):
            assert worker.runtime.maintenance_pending()
        marker['unregister']()
        assert registry.maintenance_ready is prior
        if hasattr(worker.runtime, 'maintenance_pending'):
            assert not worker.runtime.maintenance_pending()
        assert not child.coordinator.hooks.rows['provider:request']
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.asyncio
async def test_failed_child_checkpoint_restores_goal_and_does_not_cancel_work():
    worker, marker, registry, child, task, checkpoint = await fixture()
    try:
        install(worker, marker)
        await child.coordinator.hooks.emit('provider:request')
        original = child.coordinator.session_state['goal']
        checkpoint.side_effect = OSError('save unavailable')
        with pytest.raises(OSError, match='save unavailable'):
            await child.coordinator.hooks.emit('orchestrator:goal_progress',
                {'state': 'continuing', 'condition': original['condition'], 'turn': 3})
        assert child.coordinator.session_state['goal'] is original and not task.done()
    finally:
        await cleanup(marker, task)


@pytest.mark.asyncio
async def test_older_loop_gets_child_hint_without_new_wake_capability():
    worker, marker, registry, child, task, checkpoint = await fixture()
    worker.runtime.request_maintenance = None
    try:
        install(worker, marker)
        await wake(worker, marker)
        assert not marker.get('maintenanceWake')
        assert not worker.runtime.accepted and not task.done()
        assert (await child.coordinator.hooks.emit('provider:request'))[0].action == 'inject_context'
    finally:
        await cleanup(marker, task)


async def parent_fixture():
    from test_handoff_boundary import boundary_worker
    worker, _, _ = boundary_worker()
    worker.runtime = Runtime()
    await worker.runtime.emit('generation.started', generation_id='original')
    worker.runtime.request_maintenance = AsyncMock(return_value=True)
    worker.session.session_id = 'native'
    worker.session.coordinator.hooks = Hooks()
    worker.session.coordinator.session_state['task'] = {
        'id': 'task', 'revision': 1, 'continuationEpoch': 1, 'status': 'active'}
    await inspect(worker, 'boundary', update=True, arm_only=True,
        expected={'taskId': 'task', 'taskRevision': 1, 'taskContinuationEpoch': 1,
                  'generationId': 'original', 'saveAndYield': True})
    return worker, worker._handoff_boundary


@pytest.mark.asyncio
@pytest.mark.parametrize('change', ['stop', 'shutdown', 'closed', 'stop-requested', 'runtime',
    'generation', 'task', 'revision', 'epoch', 'status', 'user', 'steer', 'boundary', 'cancel'])
async def test_parent_reminder_stops_when_original_intent_changes(change):
    worker, marker = await parent_fixture()
    hooks = worker.session.coordinator.hooks
    runtime = worker.runtime
    try:
        hint = (await hooks.emit('provider:request'))[0]
        assert hint.action == 'inject_context' and hint.ephemeral
        assert hint.context_injection_role == 'system'
        if change == 'stop':
            worker.stop_revision += 1
        elif change == 'shutdown':
            worker.shutdown.set()
        elif change == 'closed':
            runtime.closed = True
        elif change == 'stop-requested':
            runtime.stop_requested = True
        elif change == 'runtime':
            worker.runtime = Runtime()
            worker.runtime.generation = {'id': 'original'}
        elif change == 'generation':
            runtime.generation = {'id': 'successor'}
        elif change in {'task', 'revision', 'epoch', 'status'}:
            key = {'task': 'id', 'revision': 'revision', 'epoch': 'continuationEpoch', 'status': 'status'}[change]
            worker.session.coordinator.session_state['task'][key] = 'changed'
        elif change in {'user', 'steer'}:
            runtime.accepted['new-input'] = Input(change, 'Newer intent', id='new-input')
        elif change == 'boundary':
            worker._handoff_boundary = dict(marker)  # Same ID is insufficient.
        else:
            await inspect(worker, marker['id'], cancel=True)
        assert all(result.action == 'continue' for result in await hooks.emit('provider:request'))
        await wake(worker, marker)
        runtime.request_maintenance.assert_awaited_once_with('boundary', 'original')
        worker.controls.persist.assert_not_called()
    finally:
        if change != 'cancel':
            marker['unregister']()


@pytest.mark.asyncio
async def test_parent_child_result_keeps_reminder_without_reissuing_maintenance():
    worker, marker = await parent_fixture()
    try:
        assert (await worker.session.coordinator.hooks.emit('provider:request'))[0].action == 'inject_context'
        result = Input('service', 'Saved child report', source='amplifier-delegate', id='child-result')
        worker.runtime.accepted[result.id] = result
        await worker.session.coordinator.hooks.emit('tool:post', {'result': 'Saved progress'})
        assert (await worker.session.coordinator.hooks.emit('provider:request'))[0].action == 'inject_context'
        await wake(worker, marker)
        worker.runtime.request_maintenance.assert_awaited_once_with('boundary', 'original')
        assert worker.runtime.accepted == {'child-result': result}
        assert not worker.runtime.stop_requested
    finally:
        marker['unregister']()


@pytest.mark.asyncio
async def test_parent_partial_registration_does_not_inject_or_fail_requests(monkeypatch):
    from test_handoff_boundary import boundary_worker
    worker, _, hooks = boundary_worker()
    worker.runtime.generation = {'id': 'original'}
    worker.session.coordinator.session_state['task'] = {
        'id': 'task', 'revision': 1, 'continuationEpoch': 1, 'status': 'active'}
    monkeypatch.setattr('amplifier_web.handoff_drain._freeze', Mock(side_effect=ValueError('Unconfirmed drain')))
    try:
        with pytest.raises(ValueError, match='Unconfirmed drain'):
            await inspect(worker, 'boundary', update=True, arm_only=True,
                expected={'taskId': 'task', 'taskRevision': 1, 'taskContinuationEpoch': 1,
                          'generationId': 'original', 'saveAndYield': True})
        assert 'maintenanceCurrent' not in worker._handoff_boundary
        assert (await hooks['provider:request']('provider:request', {})).action == 'continue'
    finally:
        await inspect(worker, 'boundary', cancel=True)


@pytest.mark.asyncio
@pytest.mark.parametrize('owner', ['parent', 'child'])
@pytest.mark.parametrize('mode', ['default', 'tail'])
@pytest.mark.parametrize('projected', [False, True], ids=['full-view', 'retained-view'])
async def test_real_requests_keep_maintenance_across_tools_without_history_growth(monkeypatch, tmp_path, owner, mode, projected):
    """Real Core/Live request construction and tools, with a scripted provider."""
    from amplifier_core import AmplifierSession, ToolResult
    from amplifier_core.message_models import ChatResponse, TextBlock, ToolCall
    from amplifier_web.runtime_worker import Worker
    monkeypatch.setenv('AMPLIFIER_HOME', str(tmp_path))
    requests, responses = asyncio.Queue(), asyncio.Queue()
    tools = []

    class Provider:
        async def complete(self, request, **kwargs):
            await requests.put(request)
            return await responses.get()

        def parse_tool_calls(self, response):
            return response.tool_calls or []

        def get_info(self):
            return SimpleNamespace(default_model='fixture')

    class Step:
        name, description, input_schema = 'step', 'Save current progress', {'type': 'object', 'properties': {}}

        async def execute(self, args):
            tools.append(len(tools) + 1)
            return ToolResult(success=True, output={'saved': tools[-1]})

    runtime = Runtime()
    config = {'configured_bundle': True, 'min_delay_between_calls_ms': 0}
    if mode == 'tail':
        config['ephemeral_injection_mode'] = 'tail'
    session = AmplifierSession({'session': {'orchestrator': {'module': 'loop-live', 'config': config},
        'context': {'module': 'context-simple'}}, 'providers': []}, session_id=runtime.session_id)
    task, marker = None, None
    try:
        await session.initialize()
        await session.coordinator.mount('providers', Provider(), name='fixture')
        await session.coordinator.mount('tools', Step(), name='step')
        session.coordinator.register_capability('live.runtime', runtime)
        retained = []
        if projected:
            async def retained_view(*, provider, retain_contents, **kwargs):
                # Existing Context protocol: old reminders may leave the view,
                # while currently requested reminders remain exactly retained.
                retained.append(list(retain_contents))
                rows = await session.coordinator.get('context').get_messages_for_request(provider=provider)
                return [row for row in rows if not (row.get('metadata') or {}).get('ephemeral')
                        or row.get('content') in retain_contents]
            session.coordinator.register_capability('context.request_retention', retained_view)
        task = asyncio.create_task(session.execute(''))
        await runtime.wait_for(lambda e: e['type'] == 'session.ready', 5)
        await runtime.submit(Input('user', 'Complete the original assignment', id='original'))
        first = await asyncio.wait_for(requests.get(), 5)
        assert 'A safe app update is waiting.' not in str(first.messages)
        initial_history = copy.deepcopy(await session.coordinator.get('context').get_messages())
        initial_ordinary = [row for row in initial_history if not (row.get('metadata') or {}).get('ephemeral')]
        generation = runtime.generation['id']
        worker = Worker()
        worker.runtime, worker.session = runtime, session
        worker.controls = SimpleNamespace(persist=Mock())
        if owner == 'parent':
            session.coordinator.session_state['task'] = {
                'id': 'task', 'revision': 1, 'continuationEpoch': 1, 'status': 'active'}
            await inspect(worker, 'boundary', update=True, arm_only=True,
                expected={'taskId': 'task', 'taskRevision': 1, 'taskContinuationEpoch': 1,
                          'generationId': generation, 'saveAndYield': True})
            marker = worker._handoff_boundary
        else:
            session.coordinator.register_capability('web.worker_run', 'run')
            entry = {'sessionId': session.session_id, 'parentSessionId': 'parent', 'runId': 'run', 'task': task}
            registry = SimpleNamespace(admissions={'run': entry}, sessions={session.session_id: session})
            worker.session = SimpleNamespace(coordinator=SimpleNamespace(
                get_capability=lambda name: registry if name == 'live.children' else None))
            marker = {'id': 'boundary', 'saveAndYield': True, 'updateCurrent': lambda: True,
                      'drain': {'children': {'run': entry}}, 'unregister': Mock()}
            worker._handoff_boundary = marker
            install(worker, marker)
        reminder_count = None
        for index in range(4):
            await responses.put(ChatResponse(content=[], tool_calls=[ToolCall(
                id=f'save-{index}', name='step', arguments={})]))
            request = await asyncio.wait_for(requests.get(), 5)
            assert str(request.messages).count('A safe app update is waiting.') == 1
            if projected:
                assert str(retained[-1]).count('A safe app update is waiting.') == (0 if mode == 'tail' else 1)
            assert tools == list(range(1, index + 2))
            assert runtime.generation['id'] == generation and not task.done()
            history = await session.coordinator.get('context').get_messages()
            saved_hints = [row for row in history if 'A safe app update is waiting.' in str(row.get('content', ''))]
            assert len(saved_hints) == (0 if mode == 'tail' else 1)
            reminders = [row for row in history if (row.get('metadata') or {}).get('ephemeral')]
            if reminder_count is None:
                reminder_count = len(reminders)
            assert len(reminders) == reminder_count
            ordinary = [row for row in history if not (row.get('metadata') or {}).get('ephemeral')]
            assert ordinary[:len(initial_ordinary)] == initial_ordinary
            assert [row['role'] for row in ordinary[len(initial_ordinary):]] == ['assistant', 'tool'] * (index + 1)
            if index:
                assert ordinary[:len(previous_ordinary)] == previous_ordinary
            previous_ordinary = copy.deepcopy(ordinary)
        saved_before_removal = copy.deepcopy(history)
        marker['unregister']()
        marker = None
        await responses.put(ChatResponse(content=[], tool_calls=[ToolCall(id='final-save', name='step', arguments={})]))
        request = await asyncio.wait_for(requests.get(), 5)
        if projected:
            assert 'A safe app update is waiting.' not in str(retained[-1])
        # The default mode keeps historical reminders; removing the active
        # producer must not delete already-saved user, tool or reminder rows.
        history = await session.coordinator.get('context').get_messages()
        assert history[:len(saved_before_removal)] == saved_before_removal
        assert str(request.messages).count('A safe app update is waiting.') == (0 if mode == 'tail' or projected else 1)
        await responses.put(ChatResponse(content=[TextBlock(text='Progress saved; returning control')]))
        await runtime.wait_for(lambda e: e['type'] == 'generation.finished' and e['generation_id'] == generation, 5)
        assert tools == [1, 2, 3, 4, 5]
        assert len([event for event in runtime.events if event['type'] == 'generation.started']) == 1
        assert list(runtime.accepted) == ['original']
        assert not runtime.stop_requested
        worker.controls.persist.assert_not_called()
    finally:
        if marker:
            marker['unregister']()
        if task:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        await session.cleanup()
