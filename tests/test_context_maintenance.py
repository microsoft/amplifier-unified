"""An inspection never becomes session admission, maintenance or Stop recovery."""
import asyncio
import copy
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from amplifier_web import context_maintenance, runtime_worker
from amplifier_web.runtime import RuntimeManager
from amplifier_web.runtime_worker import Worker
from amplifier_web.service import AppError, AppService


STATUS = {"maintenance": {
    "lastAdmission": {"revision": 19, "mode": "waiting", "accepted": True, "reason": "accepted"},
    "active": {"revision": 19, "mode": "waiting", "phase": "counting", "countCalls": 1, "paidCalls": 0,
               "checkpointSaved": False, "checkpointPublished": False}}}


def ready_row():
    future = asyncio.get_running_loop().create_future()
    future.set_result(None)
    return {"process": SimpleNamespace(returncode=None, pid=123), "ready": future,
            "pending": {}, "inflight": set(), "started_at": 1, "start_session": {"interruptionRevision": 7}}


def mounted(monkeypatch, value=None):
    manager, worker, row = RuntimeManager(), Worker(), ready_row()
    getter = Mock(return_value=value if value is not None else copy.deepcopy(STATUS))
    worker.session = SimpleNamespace(coordinator=SimpleNamespace(get_capability=lambda name: getter))
    worker.stop_revision = 7
    worker.acquire_for_mutation = AsyncMock(side_effect=AssertionError("No writer acquisition"))
    worker.bind_activation = Mock(side_effect=AssertionError("No activation"))
    worker.runtime = SimpleNamespace(generation={"id": "still-running"}, queued_inputs=0,
                                    submit=AsyncMock(side_effect=AssertionError("No loop input")))
    manager._start_locked = AsyncMock(side_effect=AssertionError("No worker start"))
    manager._admission = Mock(side_effect=AssertionError("No lifecycle admission"))
    manager._check_execution = Mock(side_effect=AssertionError("No saved execution/history projection"))
    manager.workers['s'] = row
    def reply(message):
        assert message['op'] == 'reply' and 'error' not in message
        future = row['pending'].get(message['id'])
        if future is not None and not future.done():
            future.set_result(message['result'])
        row['inflight'].discard(message['id'])
    monkeypatch.setattr(runtime_worker, 'publish', reply)
    async def write(current, data):
        assert current is row and data['op'] == 'dependencies'
        assert data['interruptionRevision'] == 7
        await worker.command(data)
    manager._write = AsyncMock(side_effect=write)
    return manager, worker, row, getter


async def test_current_worker_is_inspected_during_turn_and_stop_stays_sticky(monkeypatch):
    manager, worker, row, getter = mounted(monkeypatch)
    row['update_pending'] = True  # Ordinary lifecycle admission could retire it.
    generation = worker.runtime.generation
    memory = worker.memory_task = asyncio.create_task(asyncio.Event().wait())
    try:
        async with worker.command_lock:  # A tool/turn need not release this for a read.
            result = await asyncio.wait_for(manager.context_maintenance('s'), 1)
        assert result == {"version": 1, "status": "observed", **STATUS}
        assert worker.runtime.generation is generation and not memory.done()
        assert worker.stop_revision == 7 and not worker.shutdown.is_set()
        worker.runtime.submit.assert_not_awaited()
        getter.assert_called_once_with()
        assert not row['pending'] and not row['inflight']
        result['maintenance']['active']['phase'] = 'changed'
        assert getter.return_value['maintenance']['active']['phase'] == 'counting'
    finally:
        memory.cancel()
        await asyncio.gather(memory, return_exceptions=True)


@pytest.mark.parametrize('state', ['cold', 'retired', 'loading', 'failed', 'exited', 'stopping', 'yielded'])
async def test_unready_workers_never_start_or_resume(state):
    manager = RuntimeManager()
    manager._start_locked = AsyncMock(side_effect=AssertionError("No worker start"))
    manager._request = AsyncMock(side_effect=AssertionError("No request admission"))
    if state == 'retired':
        manager._retired['s'] = ({'id': 's'}, None)
    elif state != 'cold':
        row = manager.workers['s'] = ready_row()
        if state == 'loading': row['ready'] = asyncio.get_running_loop().create_future()
        elif state == 'failed':
            row['ready'] = asyncio.get_running_loop().create_future()
            row['ready'].set_exception(ValueError('private startup detail'))
        elif state == 'exited': row['process'].returncode = 0
        elif state == 'stopping': row['stop_task'] = object()
        elif state == 'yielded': row['yielded'] = True
    assert await manager.context_maintenance('s') == context_maintenance.unavailable()
    manager._request.assert_not_awaited()
    manager._start_locked.assert_not_awaited()


async def test_worker_replacement_while_waiting_for_lock_is_not_inspected(monkeypatch):
    manager, _, _, getter = mounted(monkeypatch)
    lock = manager._locks['s'] = asyncio.Lock()
    async with lock:
        pending = asyncio.create_task(manager.context_maintenance('s'))
        await asyncio.sleep(0)
        manager.workers['s'] = ready_row()
    assert (await pending)['reason'] == 'worker_changed'
    getter.assert_not_called()
    manager._write.assert_not_awaited()


async def test_replacement_after_reply_invalidates_the_observation(monkeypatch):
    manager, _, row, _ = mounted(monkeypatch)
    write = manager._write.side_effect
    async def replaced(current, data):
        await write(current, data)
        manager.workers['s'] = ready_row()
    manager._write.side_effect = replaced
    assert (await manager.context_maintenance('s'))['reason'] == 'worker_changed'
    assert not row['pending'] and not row['inflight']


async def test_passive_transport_cannot_bypass_effectful_command_admission():
    manager = RuntimeManager()
    manager._write = AsyncMock(side_effect=AssertionError('No write'))
    with pytest.raises(ValueError, match='limited to context maintenance'):
        await manager._admit('s', 'control', {'operation': 'task.resume'}, passive=True)
    manager._write.assert_not_awaited()


@pytest.mark.parametrize('at_write', [False, True])
async def test_unresponsive_inspection_is_bounded_and_does_not_keep_other_work_busy(monkeypatch, at_write):
    manager, worker, row, getter = mounted(monkeypatch)
    monkeypatch.setattr(context_maintenance, 'TIMEOUT', .02)
    row['inflight'].add('actual-generation')
    async def unresponsive(current, data):
        if at_write: await asyncio.Event().wait()
    manager._write.side_effect = unresponsive
    result = await asyncio.wait_for(manager.context_maintenance('s'), 1)
    assert result['reason'] == 'inspection_timeout'
    assert row['inflight'] == {'actual-generation'} and not row['pending']
    assert worker.stop_revision == 7 and worker.runtime.generation['id'] == 'still-running'
    getter.assert_not_called()
    worker.runtime.submit.assert_not_awaited()


async def test_lost_inspection_caller_does_not_cancel_generation(monkeypatch):
    manager, worker, row, _ = mounted(monkeypatch)
    entered = asyncio.Event()
    async def unresponsive(current, data): entered.set()
    manager._write.side_effect = unresponsive
    row['inflight'].add('actual-generation')
    pending = asyncio.create_task(manager.context_maintenance('s'))
    await entered.wait()
    pending.cancel()
    with pytest.raises(asyncio.CancelledError): await pending
    assert row['inflight'] == {'actual-generation'} and not row['pending']
    worker.runtime.submit.assert_not_awaited()


def test_projection_does_not_traverse_payload_or_publish_unbounded_values():
    class Secret:
        def __repr__(self): raise AssertionError("Do not inspect payloads")
        def __deepcopy__(self, memo): raise AssertionError("Do not copy payloads")
    value = {"payload": Secret(), "lastAttempt": {"messages": Secret(), "revision": float('inf'),
        "phase": 'secret' * 100000, "countCalls": True, "paidCalls": -1,
        "outcome": 'failed', "checkpointSaved": False,
        "failure": {"kind": 'count_unavailable', "category": 'request_error', "statusCode": 400,
                    "retryable": False, "message": Secret(), "code": 'secret' * 100000},
        "reportedCount": {"estimated_input_tokens": 42, "input_limit_tokens": float('nan'), "raw": Secret()},
        "budget": {"source_messages": 100, "semantic_trigger": .7, "raw": Secret()}}}
    result = context_maintenance.project(value)
    assert result['maintenance']['lastAttempt'] == {
        "outcome": "failed", "checkpointSaved": False,
        "failure": {"kind": "count_unavailable", "category": "request_error", "statusCode": 400, "retryable": False},
        "reportedCount": {"estimated_input_tokens": 42}, "budget": {"source_messages": 100, "semantic_trigger": .7}}
    assert len(json.dumps(result)) < 1024


@pytest.mark.parametrize('status', [None, {}, {"summary": "secret"}, {"maintenance": {}}])
def test_absent_metadata_is_not_evidence_of_no_attempt(status):
    session = SimpleNamespace(coordinator=SimpleNamespace(get_capability=lambda name: lambda: status))
    assert context_maintenance.observe(session) == context_maintenance.unavailable('not_reported')


def test_getter_exception_is_safe():
    def fail(): raise ValueError('private provider/request detail')
    session = SimpleNamespace(coordinator=SimpleNamespace(get_capability=lambda name: fail))
    assert context_maintenance.observe(session) == context_maintenance.unavailable('observation_failed')


async def test_public_action_is_authenticated_and_keeps_cold_and_stop_defaults(tmp_path, authenticated_client, monkeypatch):
    from amplifier_web.server import create_app
    manager = RuntimeManager()
    manager._start_locked = AsyncMock(side_effect=AssertionError("No start"))
    app = await create_app(tmp_path, preload_providers=False, workspace=tmp_path, runtime=manager,
                           voice=False, background_work=False, background_updates=False)
    client = await authenticated_client(app)
    service = app['service']
    sid = (await service.dispatch('session.create', {}))['sessionId']
    service.history.refresh = AsyncMock(side_effect=AssertionError('No history refresh'))
    stopped = service._session(sid, hydrate=False)
    stopped['interruptionRevision'] = 8
    service._admit_session = Mock(side_effect=AssertionError('No dormant overlay admission'))
    task_before = (await service.dispatch('runtime.control', {'sessionId': sid, 'operation': 'task.get'}))['result']
    manager._retired[sid] = ({'id': sid}, None)
    result = await client.post('/api/actions', json={"action": "context.maintenance.status", "args": {"sessionId": sid}})
    assert result.status == 200
    assert (await result.json())['result'] == {"sessionId": sid, **context_maintenance.unavailable()}
    assert stopped['interruptionRevision'] == 8 and not manager.workers
    task = (await service.dispatch('runtime.control', {'sessionId': sid, 'operation': 'task.get'}))['result']
    assert task == task_before and task['status'] == 'unavailable'
    rejected = await client.post('/api/actions', headers={'Origin': 'https://untrusted.example'},
        json={"action": "context.maintenance.status", "args": {"sessionId": sid}})
    assert rejected.status == 403
    with pytest.raises(AppError, match='calling conversation'):
        await service.dispatch('context.maintenance.status', {'sessionId': sid}, origin='agent', caller_session_id='peer')
    with pytest.raises(AppError):
        await service.dispatch('context.maintenance.status', {'sessionId': 'unknown'})
    manager._start_locked.assert_not_awaited()
    service.history.refresh.assert_not_awaited()


async def test_public_action_rechecks_binding_and_projects_worker_reply(tmp_path):
    runtime = SimpleNamespace(close=AsyncMock(), context_maintenance=AsyncMock(return_value={
        "version": 1, "status": "observed", **STATUS, "payload": "secret"}))
    service = AppService(tmp_path, runtime, workspace=tmp_path)
    try:
        sid = (await service.dispatch('session.create', {}))['sessionId']
        result = (await service.dispatch('context.maintenance.status', {'sessionId': sid}))['result']
        assert result == {"sessionId": sid, "version": 1, "status": "observed", **STATUS}
        async def changed(sid):
            service._session(sid, hydrate=False)['interruptionRevision'] = 99
            return {"version": 1, "status": "observed", **STATUS}
        runtime.context_maintenance.side_effect = changed
        with pytest.raises(AppError, match='changed during maintenance'):
            await service.dispatch('context.maintenance.status', {'sessionId': sid})
    finally:
        await service.close()


async def test_agent_read_never_admits_overlay_flushes_history_or_builds_snapshot(tmp_path, monkeypatch):
    runtime = SimpleNamespace(close=AsyncMock(), context_maintenance=AsyncMock(return_value={
        "version": 1, "status": "observed", **STATUS}))
    service = AppService(tmp_path, runtime, workspace=tmp_path)
    try:
        sid = (await service.dispatch('session.create', {}))['sessionId']
        with monkeypatch.context() as patch:
            for name in ('_admit_session', '_session', 'browser_state'):
                patch.setattr(service, name, Mock(side_effect=AssertionError('No hydration or snapshot')))
            patch.setattr(service, '_flush_pending_progress', AsyncMock(side_effect=AssertionError('No flush')))
            patch.setattr(service.history, 'refresh', AsyncMock(side_effect=AssertionError('No history read')))
            result = await service.app_bridge('dispatch', {'action': 'context.maintenance.status',
                'args': {'sessionId': sid}}, sid)
            assert result == {'accepted': True, 'result': {
                'sessionId': sid, 'version': 1, 'status': 'observed', **STATUS}}
    finally:
        await service.close()


async def test_public_read_without_runtime_is_unavailable(tmp_path):
    service = AppService(tmp_path, None, workspace=tmp_path)
    try:
        sid = (await service.dispatch('session.create', {}))['sessionId']
        assert (await service.dispatch('context.maintenance.status', {'sessionId': sid}))['result'] == {
            'sessionId': sid, **context_maintenance.unavailable()}
    finally:
        await service.close()


def test_count_correlation_is_passed_without_confusing_success_and_failure():
    successful = "f17d2b46-86b0-46f9-8edc-cb1f0ce2c19f"
    failed = "0549909e-f3d0-45a6-9269-afba13c603fd"
    status = context_maintenance.project({"lastAttempt": {
        "phase": "counting", "outcome": "failed",
        "reportedCount": {"countId": successful, "measured_input_tokens": 123},
        "failure": {"kind": "count_unavailable", "countId": failed, "statusCode": 400,
                    "request_id": "private", "message": "private"}}})
    record = status['maintenance']['lastAttempt']
    assert record['reportedCount'] == {'countId': successful, 'measured_input_tokens': 123}
    assert record['failure'] == {'kind': 'count_unavailable', 'countId': failed, 'statusCode': 400}
    assert 'private' not in json.dumps(status)


@pytest.mark.parametrize('identity', [None, True, [], 'private',
    'F17D2B46-86B0-46F9-8EDC-CB1F0CE2C19F', 'f17d2b4686b046f98edccb1f0ce2c19f',
    '{f17d2b46-86b0-46f9-8edc-cb1f0ce2c19f}', 'f17d2b46-86b0-46f9-8edc-cb1f0ce2c19f\n', 'x' * 100000],
    ids=['missing', 'boolean', 'list', 'prose', 'uppercase', 'compact', 'braces', 'newline', 'oversized'])
def test_invalid_provider_ids_do_not_escape_the_worker_or_host_projection(identity):
    status = {'lastAttempt': {'reportedCount': {'countId': identity},
        'failure': {'kind': 'count_unavailable', 'countId': identity}}}
    record = context_maintenance.project(status)['maintenance']['lastAttempt']
    assert record['reportedCount'] == {} and record['failure'] == {'kind': 'count_unavailable'}
