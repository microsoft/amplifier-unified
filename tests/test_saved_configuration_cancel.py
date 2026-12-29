"""Cancel an unfinished mount without undoing or replaying its native save."""
import asyncio
import copy
import json

import pytest

from amplifier_web.configuration_recovery import receipt_path
from amplifier_web.management import Management
from amplifier_web.runtime_controls import override_path
from amplifier_web.service import AppError
from test_queued_configuration_boundary import (
    operation, plan, process_apply, process_boundary, recovery,
)


async def saved_mount_failure(b):
    original = b.runtime.control
    async def lost(sid, name, args, **kwargs):
        if name == 'configuration.inspect':
            raise RuntimeError('Synthetic lost loaded-plan readback')
        return await original(sid, name, args, **kwargs)
    b.runtime.control = lost
    try:
        assert (await process_apply(b))['phase'] == 'error'
    finally:
        b.runtime.control = original
    record = operation(b)
    assert record['state']['effect'] == 'saved_not_mounted'
    return record


async def stop_worker(b):
    stopped = asyncio.Event()
    original = b.runtime.stop
    async def stop(*args, **kwargs):
        await original(*args, **kwargs)
        stopped.set()
    b.runtime.stop = stop
    try:
        await b.app.dispatch('conversation.stop', {'sessionId': b.owner['id']})
        await asyncio.wait_for(stopped.wait(), 10)
    finally:
        b.runtime.stop = original
    assert b.owner['id'] not in b.runtime.workers


async def test_saved_mount_can_be_cancelled_after_stop_without_replaying(process_boundary, monkeypatch):
    b = process_boundary
    original = await saved_mount_failure(b)
    settings = override_path(b.owner['runtimeSessionId']).read_bytes()
    receipt = receipt_path(original['attempts'][-1]).read_bytes()
    await stop_worker(b)
    with pytest.raises(AppError):
        await recovery(b, 'resume')
    with pytest.raises(ValueError, match='stopped or moved'):
        b.app.management.check_configuration_operation(b.owner, original)
    from amplifier_foundation.session import SharedSessionStore, SessionBusyError
    publish = b.app._publish_changes
    def held_through_publication(*args, **kwargs):
        with pytest.raises(SessionBusyError):
            SharedSessionStore(b.owner['workspace'], b.owner['runtimeSessionId']).acquire(app='racing-writer')
        return publish(*args, **kwargs)
    monkeypatch.setattr(b.app, '_publish_changes', held_through_publication)
    drains = []
    async def drain(sid):
        drains.append(sid)
    monkeypatch.setattr(b.app.collaboration, 'drain', drain)
    await b.app.management.perform('configuration.cancel', {'id': b.owner['id']})
    await asyncio.sleep(0)
    assert not drains
    record = b.app.management.configuration_record(b.owner['id'], original['id'])
    assert record['state']['phase'] == 'cancelled'
    assert record['state']['effect'] == 'saved_not_mounted'
    assert record['request'] == original['request']
    assert record['attempts'] == original['attempts']
    assert record['history'][:len(original['history'])] == original['history']
    assert override_path(b.owner['runtimeSessionId']).read_bytes() == settings
    assert receipt_path(original['attempts'][-1]).read_bytes() == receipt
    assert not b.owner['configurationBusy']
    assert 'configurationOperationFence' not in b.owner
    assert 'pendingConfiguration' not in b.owner
    assert not b.app.management.queued_path(b.owner['id']).exists()
    assert not b.runtime.workers


@pytest.mark.parametrize('change', ['running', 'saved', 'receipt', 'native', 'placement', 'refresh', 'writer'])
async def test_saved_cancel_refuses_unproven_or_active_boundary(process_boundary, change):
    b = process_boundary
    original = await saved_mount_failure(b)
    if change != 'running':
        await stop_worker(b)
    held = None
    if change == 'saved':
        override_path(b.owner['runtimeSessionId']).write_text(json.dumps(plan(3)))
    elif change == 'receipt':
        receipt_path(original['attempts'][-1]).unlink()
    elif change == 'native':
        b.owner['runtimeSessionId'] = 'changed-native'
    elif change == 'placement':
        b.owner['executionRevision'] = b.owner.get('executionRevision', 0) + 1
    elif change == 'refresh':
        b.owner['configurationRefresh'] = {'phase': 'applying'}
    elif change == 'writer':
        from amplifier_foundation.session import SharedSessionStore
        held = SharedSessionStore(b.owner['workspace'], b.owner['runtimeSessionId']).acquire(app='other-writer')
    try:
        with pytest.raises((ValueError, RuntimeError)):
            await b.app.management.perform('configuration.cancel', {'id': b.owner['id']})
    finally:
        if held:
            held.release()
    assert operation(b) == original
    assert b.owner['configurationBusy']


@pytest.mark.parametrize('independent', [None, 'refresh', 'fence'])
async def test_saved_cancel_restart_finishes_only_its_durable_cancellation(process_boundary, monkeypatch, independent):
    b = process_boundary
    original = await saved_mount_failure(b)
    await stop_worker(b)
    before = copy.deepcopy(b.owner)
    publish = b.app._publish_changes
    def crash(*args, **kwargs):
        raise OSError('Synthetic crash before host projection publication')
    monkeypatch.setattr(b.app, '_publish_changes', crash)
    with pytest.raises(OSError, match='Synthetic crash'):
        await b.app.management.perform('configuration.cancel', {'id': b.owner['id']})
    monkeypatch.setattr(b.app, '_publish_changes', publish)
    # Operation commit survived; host projection and queue cleanup may lag it.
    b.owner.clear()
    b.owner.update(before)
    if independent == 'refresh':
        b.owner['configurationRefresh'] = {'phase': 'applying'}
    elif independent == 'fence':
        b.owner['configurationOperationFence'] = 'another-operation'
    b.app.management = Management(b.app)
    assert 'pendingConfiguration' not in b.owner
    assert b.owner['configurationBusy'] is bool(independent)
    if independent == 'fence':
        assert b.owner['configurationOperationFence'] == 'another-operation'
    assert b.app.management.configuration_record(b.owner['id'], original['id'])['state']['phase'] == 'cancelled'
    assert json.loads(override_path(b.owner['runtimeSessionId']).read_text()) == plan(2)
    assert not b.runtime.workers


async def saved_readback_mismatch(b):
    """Real native settings save succeeds; loaded-plan readback fails with tools (value)."""
    original = b.runtime.control

    async def mismatched(sid, name, args, **kwargs):
        result = await original(sid, name, args, **kwargs)
        if name == 'configuration.inspect':
            changed = copy.deepcopy(result)
            changed['plan']['tools'][0]['config']['limit'] = 999
            return changed
        return result

    b.runtime.control = mismatched
    try:
        assert (await process_apply(b))['phase'] == 'error'
    finally:
        b.runtime.control = original
    record = operation(b)
    assert record['state']['effect'] == 'saved_not_mounted'
    assert 'Mismatch categories: tools (value).' in record['state']['error']
    assert b.owner['id'] in b.runtime.workers
    b.owner['status'] = 'ready'
    return record


async def test_unresolved_error_reports_truthful_409_and_retains_readback_diagnostic(process_boundary):
    b = process_boundary
    record = await saved_readback_mismatch(b)
    with pytest.raises(AppError, match='failed to apply and remain unresolved') as blocked:
        await b.app.dispatch('conversation.send', {'sessionId': b.owner['id'], 'text': 'Blocked input'})
    assert blocked.value.status == 409
    assert 'Applying or reconciling' not in str(blocked.value)

    view = (await b.app.dispatch('configuration.operation.read', {
        'sessionId': b.owner['id'], 'operationId': record['id'],
        'expectedRevision': record['revision'], 'includeRecovery': True,
        'diagnostic': 'first_failure',
    }))['result']
    assert view['recovery']['canResume'] is True
    assert view['recovery']['canCancel'] is False
    assert view['recovery']['canStopAndCancel'] is True
    assert view['diagnostic']['loadedComparison'] == 'not_observed'
    assert view['diagnostic']['retainedReadbackMismatch'] == 'tools (value)'


async def test_user_stop_and_cancel_recovers_idle_saved_not_mounted_operation(process_boundary, monkeypatch):
    from amplifier_web.configuration_recovery import suppress_input
    b = process_boundary
    original = await saved_readback_mismatch(b)
    settings = override_path(b.owner['runtimeSessionId']).read_bytes()
    receipt_bytes = receipt_path(original['attempts'][-1]).read_bytes()
    messages = copy.deepcopy(b.owner['messages'])
    drains = []

    async def record_drain(sid):
        drains.append(sid)

    monkeypatch.setattr(b.app.collaboration, 'drain', record_drain)
    args = {
        'sessionId': b.owner['id'], 'operationId': original['id'],
        'expectedRevision': original['revision'], 'stopIdleWorker': True,
    }
    response = await b.app.dispatch('configuration.operation.cancel', args, command_id='user-stop-cancel')
    await asyncio.sleep(0)
    assert response['accepted'] is True
    assert response['result']['state']['phase'] == 'cancelled'
    assert response['result']['state']['effect'] == 'saved_not_mounted'
    assert response['result']['stopOutcome'] == {'attempted': True, 'stopped': True}
    assert not drains
    assert b.owner['id'] not in b.runtime.workers
    assert not b.owner['configurationBusy']
    assert 'configurationOperationFence' not in b.owner
    assert not b.app.management.queued_path(b.owner['id']).exists()
    assert override_path(b.owner['runtimeSessionId']).read_bytes() == settings
    assert receipt_path(original['attempts'][-1]).read_bytes() == receipt_bytes
    assert b.owner['messages'] == messages

    final = b.app.management.configuration_record(b.owner['id'], original['id'])
    assert final['request'] == original['request']
    assert final['attempts'] == original['attempts']
    assert final['history'][:len(original['history'])] == original['history']
    assert suppress_input(b.owner, {'acceptedAt': 1, 'dependencyRequestId': None})

    duplicate = await b.app.dispatch('configuration.operation.cancel', args, command_id='user-stop-cancel')
    assert duplicate['duplicate'] is True
    assert duplicate['result']['stopOutcome'] == {'attempted': True, 'stopped': True}

    cmd_read = (await b.app.dispatch('configuration.operation.read', {
        'sessionId': b.owner['id'], 'operationId': original['id'], 'commandId': 'user-stop-cancel',
    }))['result']
    assert cmd_read['command']['accepted'] is True
    assert cmd_read['command']['stopOutcome'] == {'attempted': True, 'stopped': True}


@pytest.mark.parametrize('fault', ['stale-revision', 'changed-payload', 'changed-saved', 'unknown-effect', 'active-turn', 'changed-native'])
async def test_user_stop_and_cancel_refuses_prechecks_before_stopping_worker(process_boundary, monkeypatch, fault):
    from amplifier_web.configuration_recovery import seal
    b = process_boundary
    original = await saved_readback_mismatch(b)
    stops = []
    real_stop = b.runtime.stop

    async def spy_stop(*args, **kwargs):
        stops.append((args, kwargs))
        return await real_stop(*args, **kwargs)

    monkeypatch.setattr(b.runtime, 'stop', spy_stop)
    args = {
        'sessionId': b.owner['id'], 'operationId': original['id'],
        'expectedRevision': original['revision'] + (1 if fault == 'stale-revision' else 0),
        'stopIdleWorker': True,
    }
    if fault == 'changed-payload':
        b.app.management.queued_path(b.owner['id']).write_text(json.dumps(plan(3)))
    elif fault == 'changed-saved':
        override_path(b.owner['runtimeSessionId']).write_text(json.dumps(plan(3)))
    elif fault == 'unknown-effect':
        attempt = original['attempts'][-1]
        receipt_path(attempt).write_text(json.dumps(seal(attempt, 'unknown', terminal=True)))
    elif fault == 'active-turn':
        b.owner['status'] = 'working'
    elif fault == 'changed-native':
        b.owner['runtimeSessionId'] = 'changed-native'

    with pytest.raises(AppError) as refused:
        await b.app.dispatch('configuration.operation.cancel', args, command_id=f'refuse-{fault}')
    assert refused.value.status == 409
    assert not stops
    assert b.owner['id'] in b.runtime.workers
    assert operation(b) == original
    assert b.owner['configurationBusy']


async def test_user_stop_and_cancel_exposes_partial_outcome_when_cancel_fails_after_stop(process_boundary, monkeypatch):
    from amplifier_foundation.session import SharedSessionStore
    b = process_boundary
    original = await saved_readback_mismatch(b)
    settings = override_path(b.owner['runtimeSessionId']).read_bytes()
    held = None
    real_stop = b.runtime.stop

    async def stop_then_race(sid, **kwargs):
        nonlocal held
        await real_stop(sid, **kwargs)
        held = SharedSessionStore(b.owner['workspace'], b.owner['runtimeSessionId']).acquire(app='racing-writer')

    monkeypatch.setattr(b.runtime, 'stop', stop_then_race)
    args = {
        'sessionId': b.owner['id'], 'operationId': original['id'],
        'expectedRevision': original['revision'], 'stopIdleWorker': True,
    }
    try:
        with pytest.raises(AppError, match='idle worker was stopped, but cancelling') as failed:
            await b.app.dispatch('configuration.operation.cancel', args, command_id='partial-stop-cancel')
        assert failed.value.status == 409
    finally:
        if held is not None:
            held.release()
    assert b.owner['id'] not in b.runtime.workers
    assert operation(b) == original
    assert b.owner['configurationBusy']
    assert override_path(b.owner['runtimeSessionId']).read_bytes() == settings

    cmd_read = (await b.app.dispatch('configuration.operation.read', {
        'sessionId': b.owner['id'], 'operationId': original['id'], 'commandId': 'partial-stop-cancel',
    }))['result']
    assert cmd_read['command']['accepted'] is False
    assert cmd_read['command']['errorCategory'] == 'cancel_failed_after_stop'
    assert cmd_read['command']['stopOutcome'] == {'attempted': True, 'stopped': True}


@pytest.mark.parametrize('process_boundary', ['full'], indirect=True)
async def test_agent_cannot_use_stop_idle_worker_cancel_boundary(process_boundary, monkeypatch):
    from test_coordination_generation import agent
    from test_targeted_configuration_recovery import manager
    b = process_boundary
    original = await saved_readback_mismatch(b)
    source = await manager(b)
    stops = []
    real_stop = b.runtime.stop

    async def spy_stop(*args, **kwargs):
        stops.append(args)
        return await real_stop(*args, **kwargs)

    monkeypatch.setattr(b.runtime, 'stop', spy_stop)
    args = {
        'sessionId': b.owner['id'], 'operationId': original['id'],
        'expectedRevision': original['revision'], 'stopIdleWorker': True,
    }
    with pytest.raises(AppError) as refused:
        await agent(b.app, source, 'configuration.operation.cancel', args, 'agent-stop-cancel-denied')
    assert refused.value.status == 403
    assert not stops
    assert b.owner['id'] in b.runtime.workers
    assert operation(b) == original
    assert b.owner['configurationBusy']


async def test_user_stop_and_cancel_rejects_concurrent_duplicate_command_id_without_double_stop(process_boundary, monkeypatch):
    b = process_boundary
    original = await saved_readback_mismatch(b)
    entered, release = asyncio.Event(), asyncio.Event()
    stops = []
    real_stop = b.runtime.stop

    async def gated_stop(sid, **kwargs):
        stops.append((sid, kwargs))
        entered.set()
        await release.wait()
        return await real_stop(sid, **kwargs)

    monkeypatch.setattr(b.runtime, 'stop', gated_stop)
    args = {
        'sessionId': b.owner['id'], 'operationId': original['id'],
        'expectedRevision': original['revision'], 'stopIdleWorker': True,
    }
    first_task = asyncio.create_task(
        b.app.dispatch('configuration.operation.cancel', args, command_id='concurrent-stop-cancel'))
    await asyncio.wait_for(entered.wait(), 5)

    # Concurrent duplicate command_id must refuse cleanly (409) without double-stopping or PK conflict.
    with pytest.raises(AppError, match='already in progress') as dup_conflict:
        await b.app.dispatch('configuration.operation.cancel', args, command_id='concurrent-stop-cancel')
    assert dup_conflict.value.status == 409

    # Concurrent call with a different command_id for the same (sid, operationId) also refuses cleanly (409).
    with pytest.raises(AppError, match='already in progress') as op_conflict:
        await b.app.dispatch('configuration.operation.cancel', args, command_id='concurrent-stop-cancel-other')
    assert op_conflict.value.status == 409
    assert len(stops) == 1

    release.set()
    response = await asyncio.wait_for(first_task, 5)
    assert response['accepted'] is True
    assert response['result']['state']['phase'] == 'cancelled'
    assert response['result']['stopOutcome'] == {'attempted': True, 'stopped': True}
    assert len(stops) == 1

    # Retrying after completion returns the retained accepted receipt without replaying stop.
    duplicate = await b.app.dispatch('configuration.operation.cancel', args, command_id='concurrent-stop-cancel')
    assert duplicate['duplicate'] is True
    assert duplicate['accepted'] is True
    assert duplicate['result']['stopOutcome'] == {'attempted': True, 'stopped': True}
    assert len(stops) == 1


async def test_user_stop_and_cancel_records_uncertain_receipt_on_cancelled_error_during_stop(process_boundary, monkeypatch):
    b = process_boundary
    original = await saved_readback_mismatch(b)
    entered, never = asyncio.Event(), asyncio.Event()
    stops = []
    real_stop = b.runtime.stop

    async def cancellable_stop(sid, **kwargs):
        stops.append((sid, kwargs))
        entered.set()
        await never.wait()
        return await real_stop(sid, **kwargs)

    monkeypatch.setattr(b.runtime, 'stop', cancellable_stop)
    args = {
        'sessionId': b.owner['id'], 'operationId': original['id'],
        'expectedRevision': original['revision'], 'stopIdleWorker': True,
    }
    task = asyncio.create_task(
        b.app.dispatch('configuration.operation.cancel', args, command_id='cancelled-stop-cancel'))
    await asyncio.wait_for(entered.wait(), 5)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    cmd_read = (await b.app.dispatch('configuration.operation.read', {
        'sessionId': b.owner['id'], 'operationId': original['id'], 'commandId': 'cancelled-stop-cancel',
    }))['result']
    assert cmd_read['command']['status'] == 'uncertain'
    assert cmd_read['command']['accepted'] is None
    assert cmd_read['command']['errorCategory'] == 'stop_cancelled'
    assert cmd_read['command']['stopOutcome'] == {'attempted': True, 'stopped': None}

    # Replaying the exact interrupted command_id returns the retained uncertain receipt and does not stop again.
    replay = await b.app.dispatch('configuration.operation.cancel', args, command_id='cancelled-stop-cancel')
    assert replay['duplicate'] is True
    assert replay['accepted'] is None
    assert replay['status'] == 'uncertain'
    assert replay['configurationRecovery']['errorCategory'] == 'stop_cancelled'
    assert len(stops) == 1

    # In-flight reservation is cleared on cancellation, so a fresh explicit command can proceed.
    monkeypatch.setattr(b.runtime, 'stop', real_stop)
    fresh = await b.app.dispatch('configuration.operation.cancel', args, command_id='fresh-stop-cancel-after-interrupt')
    assert fresh['accepted'] is True
    assert fresh['result']['state']['phase'] == 'cancelled'
    assert fresh['result']['stopOutcome'] == {'attempted': True, 'stopped': True}


async def test_user_stop_and_cancel_releases_reservations_on_pending_receipt_db_error(process_boundary, monkeypatch):
    import sqlite3
    b = process_boundary
    original = await saved_readback_mismatch(b)
    stops = []
    real_stop = b.runtime.stop
    real_db = b.app.db
    fail_insert = True

    class FailingPendingDb:
        def execute(self, sql, *args, **kwargs):
            if fail_insert and 'INSERT INTO commands' in sql:
                raise sqlite3.OperationalError('database is locked')
            return real_db.execute(sql, *args, **kwargs)

        def __getattr__(self, name):
            return getattr(real_db, name)

    async def spy_stop(sid, **kwargs):
        stops.append((sid, kwargs))
        return await real_stop(sid, **kwargs)

    monkeypatch.setattr(b.runtime, 'stop', spy_stop)
    monkeypatch.setattr(b.app, 'db', FailingPendingDb())
    args = {
        'sessionId': b.owner['id'], 'operationId': original['id'],
        'expectedRevision': original['revision'], 'stopIdleWorker': True,
    }
    with pytest.raises(sqlite3.OperationalError, match='database is locked'):
        await b.app.dispatch('configuration.operation.cancel', args, command_id='db-err-stop-cancel')

    assert not stops
    assert b.owner['id'] in b.runtime.workers
    assert operation(b) == original
    assert b.owner['configurationBusy']
    assert not b.app._active_stop_cancels
    assert not b.app._active_stop_cancel_commands

    # Once DB recovers, retrying the same command_id succeeds cleanly.
    fail_insert = False
    recovered = await b.app.dispatch('configuration.operation.cancel', args, command_id='db-err-stop-cancel')
    assert recovered['accepted'] is True
    assert recovered['result']['state']['phase'] == 'cancelled'
    assert recovered['result']['stopOutcome'] == {'attempted': True, 'stopped': True}
    assert len(stops) == 1
    assert b.owner['id'] not in b.runtime.workers
    assert not b.app._active_stop_cancels
    assert not b.app._active_stop_cancel_commands
