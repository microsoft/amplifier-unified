"""Maintenance reaches existing work without replacing its native execution."""
import asyncio
from collections import deque
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from amplifier_module_loop_live.jobs import JobControl
from amplifier_module_loop_live.runtime import Runtime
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
        assert (await child.coordinator.hooks.emit('provider:request'))[0].action == 'continue'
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
@pytest.mark.parametrize('change', ['stop', 'child-stop', 'replace-child', 'replace-entry', 'new-intent', 'replace-boundary'])
async def test_hint_does_not_cross_stop_or_owner_boundary(change):
    worker, marker, registry, child, task, checkpoint = await fixture()
    try:
        install(worker, marker)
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
        else:
            worker._handoff_boundary = dict(marker)
        assert (await child.coordinator.hooks.emit('provider:request'))[0].action == 'continue'
        await child.coordinator.hooks.emit('orchestrator:goal_progress', {'state': 'continuing'})
        checkpoint.assert_not_awaited()
        assert not task.done()
    finally:
        await cleanup(marker, task)


@pytest.mark.asyncio
async def test_late_admitted_preparation_gets_hint_once_and_removal_restores_observer():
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
