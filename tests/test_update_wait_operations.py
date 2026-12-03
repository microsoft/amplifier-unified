"""Detached work remains an update blocker after its transport reply."""
import asyncio
import copy
import shlex
import sqlite3
import sys
from types import SimpleNamespace

import pytest

from amplifier_web import update_drain
from amplifier_web.operations import Operations
from amplifier_web.update_restart import publish_targets
from amplifier_web.updates import UpdateManager
from test_kernels import host as computation_host, host_done
from test_operations import event, final, output
from test_runtime import windows_runtime_model
from test_update_wait_intent import prepared, wait


async def test_real_detached_process_finishes_before_wait_can_replace(prepared):
    BashTool = pytest.importorskip('amplifier_module_tool_bash').BashTool
    app, manager = prepared, prepared.update_manager
    sid = app._session()['id']
    app._session()['status'] = 'ready'
    app.runtime.has_pending_operations = lambda: False
    tool = BashTool({'managed_processes': True, 'managed_stdin': True, 'safety_profile': 'unrestricted'})
    tool._processes.observer = lambda: lambda value: app.operations.observe(sid, sid, value)
    try:
        command = f'{shlex.quote(sys.executable)} -u -c ' + shlex.quote('import sys; sys.stdin.readline()')
        result = await tool.execute({'action': 'start', 'command': command})
        assert result.success
        process = result.output['process_id']
        assert app._session()['status'] == 'ready' and not app.runtime.has_pending_operations()
        publish_targets(manager)
        action = app.state['updates']['updateAction']
        assert action['canWait'] and not action['canApply'] and not action['canSuspend']
        await wait(app)
        assert not await update_drain.prepare(manager, app.state['updates']['pendingApp'])
        await tool.execute({'action': 'write', 'process_id': process, 'stdin': 'finish\n'})
        async with asyncio.timeout(5):
            while app.operations.active_session_ids():
                changed = app.operations.changed
                if app.operations.active_session_ids():
                    await changed.wait()
        assert app.operations.journal.status(sid, process)['returncode'] == 0
        assert await update_drain.prepare(manager, app.state['updates']['pendingApp'])
        assert not app.runtime.sent and not app.runtime.stopped
    finally:
        await tool.close()


async def test_idle_kernel_retains_variables_and_blocks_until_explicit_close(computation_host):
    app = computation_host
    sid = app._session()['id']
    app._session()['status'] = 'ready'
    app.update_manager = UpdateManager(app)
    kernel = (await app.dispatch('kernels.create', {'sessionId': sid, 'language': 'python'}))['result']
    cell = (await app.dispatch('kernels.execute', {'sessionId': sid, 'kernelId': kernel['id'],
        'generation': kernel['generation'], 'code': 'saved = 42; saved'}))['result']
    assert (await host_done(app, sid, cell['id']))['evidence']['result'] == '42'
    assert app.runtime.controls.kernels.get(kernel['id'])['state'] == 'idle'
    assert app.operations.active_session_ids() == {sid}
    assert any(row['kind'] == 'operation' for row in app.update_manager.app_blockers())
    await app.dispatch('kernels.close', {'sessionId': sid, 'kernelId': kernel['id'],
                                       'generation': kernel['generation']})
    assert not app.operations.active_session_ids() and not app.update_manager.app_busy()


async def test_missing_start_and_failed_observation_never_infer_completion(prepared):
    app = prepared
    sid = app._session()['id']
    await app.operations.observe(sid, sid, output())
    assert app.operations.active_session_ids() == {sid}
    assert app.operations.journal.status(sid, 'p1')['captureComplete'] is False
    with pytest.raises(ValueError, match='owner or producer changed'):
        await app.operations.observe(sid, sid, {**final(), 'ownerId': 'another-owner'})
    assert app.update_manager.app_busy()
    app.operations.interrupted(sid)
    assert app.operations.active_session_ids() == {sid}
    assert app.operations.journal.status(sid, 'p1')['state'] == 'outcome_unknown'
    await app.operations.close()
    app.operations = Operations(app)
    assert app.update_manager.app_busy()
    assert app.operations.journal.status(sid, 'p1')['state'] == 'outcome_unknown'
    await app.operations.observe(sid, sid, final())
    assert not app.update_manager.app_busy()


async def test_real_detached_process_survives_host_journal_reopen_until_its_final_event(prepared):
    BashTool = pytest.importorskip('amplifier_module_tool_bash').BashTool
    app = prepared
    sid = app._session()['id']
    app._session()['status'] = 'ready'
    app.runtime.has_pending_operations = lambda: False
    tool = BashTool({'managed_processes': True, 'managed_stdin': True, 'safety_profile': 'unrestricted'})
    tool._processes.observer = lambda: lambda value: app.operations.observe(
        sid, sid, value, runtime_owner_id='original-runtime')
    try:
        command = f'{shlex.quote(sys.executable)} -u -c ' + shlex.quote('import sys; sys.stdin.readline()')
        result = await tool.execute({'action': 'start', 'command': command})
        assert result.success
        identity = result.output['process_id']
        before = list(app.operations.journal.db.execute('SELECT * FROM operation_events'))
        await app.operations.close()
        app.operations = Operations(app)
        assert app.operations.journal.status(sid, identity)['state'] == 'outcome_unknown'
        assert app.operations.active_session_ids() == {sid}
        await wait(app)
        assert not await update_drain.prepare(app.update_manager, app.state['updates']['pendingApp'])
        # An authenticated successor process ending does not own the original
        # command; even a real containment proof for it cannot clear that work.
        app.operations.interrupted(sid, runtime_owner_id='successor-runtime', owned_operations_released=True)
        assert app.update_manager.app_busy()
        assert list(app.operations.journal.db.execute('SELECT * FROM operation_events')) == before
        await tool.execute({'action': 'write', 'process_id': identity, 'stdin': 'finish\n'})
        async with asyncio.timeout(5):
            while app.operations.active_session_ids():
                changed = app.operations.changed
                if app.operations.active_session_ids():
                    await changed.wait()
        assert app.operations.journal.status(sid, identity)['returncode'] == 0
        assert await update_drain.prepare(app.update_manager, app.state['updates']['pendingApp'])
        assert not app.runtime.sent and not app.runtime.stopped
    finally:
        await tool.close()


async def test_containment_release_is_bound_to_host_owner_and_preserves_unknown_evidence(prepared):
    app = prepared
    sid = app._session()['id']
    # Tool-supplied release/owner fields, including metadata, confer no authority.
    forged = {**event(), 'hostRuntimeOwnerId': 'forged',
        'hostLifecycleRelease': {'runtimeOwnerId': 'actual', 'kind': 'windows-job-settled'},
        'metadata': {'hostRuntimeOwnerId': 'forged', 'ownedOperationsReleased': True}}
    await app.app_bridge('operations.observe', {'runtimeSessionId': sid, 'event': forged,
                                              '_runtimeOwnerId': 'actual'}, sid)
    saved = app.operations.journal.status(sid, 'p1')
    assert saved['hostRuntimeOwnerId'] == 'actual' and 'hostLifecycleRelease' not in saved
    assert app.update_manager.app_busy()
    await app.operations.observe(sid, sid, event('legacy-unbound'))
    evidence = list(app.operations.journal.db.execute('SELECT * FROM operation_events'))
    with pytest.raises(ValueError, match='runtime owner changed'):
        await app.operations.observe(sid, sid, final(sequence=2), runtime_owner_id='successor')
    app.operations.interrupted(sid, runtime_owner_id='actual', owned_operations_released=True)
    saved = app.operations.journal.status(sid, 'p1')
    assert saved['state'] == 'outcome_unknown' and saved['returncode'] is None
    assert saved['hostLifecycleRelease'] == {'runtimeOwnerId': 'actual', 'kind': 'windows-job-settled'}
    assert list(app.operations.journal.db.execute('SELECT * FROM operation_events')) == evidence
    # Original unbound receipts can never be adopted by a new runtime's release.
    assert app.operations.active_session_ids() == {sid}
    await app.operations.observe(sid, sid, final('legacy-unbound', sequence=2))
    # Refused successor evidence is not a new operation, and exact release of
    # the actual owner must not clear an unrelated uncertain observation.
    assert app.update_manager.app_busy()
    await app.operations.observe(sid, sid, final(sequence=2), runtime_owner_id='actual')
    assert app.update_manager.app_busy()  # Another run's failed observation is not this final event.
    app.operations.interrupted(sid, runtime_owner_id='successor', owned_operations_released=True)
    assert not app.update_manager.app_busy()
    await app.operations.close()
    app.operations = Operations(app)
    assert not app.update_manager.app_busy()


async def test_positive_release_survives_reopen_without_a_fabricated_final_event(prepared):
    app = prepared
    sid = app._session()['id']
    await app.operations.observe(sid, sid, event(), runtime_owner_id='original')
    app.operations.interrupted(sid, runtime_owner_id='original', owned_operations_released=True)
    assert not app.update_manager.app_busy()
    await app.operations.close()
    app.operations = Operations(app)
    assert not app.update_manager.app_busy()
    saved = app.operations.journal.status(sid, 'p1')
    assert saved['state'] == 'outcome_unknown' and saved['returncode'] is None
    assert app.operations.journal.db.execute('SELECT count(*) FROM operation_events').fetchone() == (1,)


async def test_runtime_empty_windows_job_releases_only_its_bound_operations(
        prepared, windows_runtime_model, monkeypatch):
    app, model = prepared, windows_runtime_model
    sid = app._session()['id']
    model.identify()
    try:
        await model.manager.start({'id': sid}, model.emit)
        row = model.manager.workers[sid]
        owner = row['runtimeOwnerId']
        model.manager.app_bridge = app.app_bridge
        await model.manager._bridge(sid, row, {'id': 'observe', 'operation': 'operations.observe',
            'args': {'runtimeSessionId': sid, 'event': event('original'), '_runtimeOwnerId': 'forged'}})
        assert app.operations.journal.status(sid, 'original')['hostRuntimeOwnerId'] == owner
        # A past run's unknown receipt is not settled by this run's release.
        await app.operations.observe(sid, sid, event('past'), runtime_owner_id='past-runtime')
        before = list(app.operations.journal.db.execute('SELECT * FROM operation_events'))
        async def emit(kind, payload):
            await model.emit(kind, payload)
            if kind == 'runtime.ended':
                assert model.job.tree_empty and model.job.io_finalized
                await app.on_runtime_event(kind, payload)
        row['emit'] = emit
        with monkeypatch.context() as patch:
            patch.setattr(app, 'runtime', model.manager)
            await model.manager.stop(sid)
        ended = [payload for kind, payload in model.events if kind == 'runtime.ended']
        assert len(ended) == 1 and ended[0]['ownedOperationsReleased'] is True
        assert ended[0]['runtimeOwnerId'] == owner
        saved = app.operations.journal.status(sid, 'original')
        assert saved['state'] == 'outcome_unknown' and saved['returncode'] is None
        assert saved['hostLifecycleRelease']['runtimeOwnerId'] == owner
        assert 'hostLifecycleRelease' not in app.operations.journal.status(sid, 'past')
        assert app.update_manager.app_busy()
        # Repeated authenticated end is idempotent, not new terminal evidence.
        app.operations.interrupted(sid, runtime_owner_id=owner, owned_operations_released=True)
        assert app.operations.journal.status(sid, 'original') == saved
        assert list(app.operations.journal.db.execute('SELECT * FROM operation_events')) == before
    finally:
        await model.manager.close()


@pytest.mark.parametrize('missing', ['posix', 'owner', 'process', 'exit', 'result', 'processes', 'tree', 'io'])
async def test_runtime_end_cannot_claim_unverified_operation_release(windows_runtime_model, missing):
    from amplifier_web.runtime import _WindowsWorkerOwner
    model = windows_runtime_model
    # This exercises only the emitter's authority projection. The previous
    # integration test drives _WindowsWorkerOwner._record and actual stop path.
    owner = object.__new__(_WindowsWorkerOwner)
    owner.process = SimpleNamespace(returncode=0)
    owner.result = SimpleNamespace(active_processes=0)
    owner.job = SimpleNamespace(tree_empty=True, io_finalized=True)
    row = {'process': owner.process, 'windows_owner': owner,
           'runtimeOwnerId': 'original', 'emit': model.emit}
    if missing == 'posix':
        row.pop('windows_owner')
    elif missing == 'owner':
        row['windows_owner'] = copy.copy(owner.__dict__)
    elif missing == 'process':
        row['process'] = SimpleNamespace(returncode=0)
    elif missing == 'exit':
        owner.process.returncode = None
    elif missing == 'result':
        owner.result = None
    elif missing == 'processes':
        owner.result.active_processes = 1
    elif missing == 'tree':
        owner.job.tree_empty = False
    else:
        owner.job.io_finalized = False
    await model.manager._execution_ended('session', row, 'interrupted')
    assert 'ownedOperationsReleased' not in model.events[-1][1]


def test_worker_cannot_supply_runtime_end_or_operation_release():
    from amplifier_web.runtime import normalize_event
    fields = {'runtimeOwnerId': 'forged', 'ownedOperationsReleased': True}
    assert normalize_event({'type': 'runtime.ended', **fields}, 'session') is None
    _, closed = normalize_event({'type': 'session.closed', **fields}, 'session')
    assert 'runtimeOwnerId' not in closed and 'ownedOperationsReleased' not in closed


async def test_update_publication_reads_only_live_projection_not_saved_operation_history(prepared, monkeypatch):
    app = prepared
    sid = app._session()['id']
    for index in range(15):
        identity = f'finished-{index}'
        await app.operations.observe(sid, sid, event(identity))
        await app.operations.observe(sid, sid, final(identity, sequence=2))
    assert not app.operations._activity
    await app.operations.observe(sid, sid, event('current'))
    def unavailable(*args, **kwargs):
        raise AssertionError('Publication cannot read retained operation history')
    monkeypatch.setattr(app.operations.journal, 'status', unavailable)
    monkeypatch.setattr(app.operations.journal, 'list', unavailable)
    app.operations.journal.db.set_authorizer(lambda *args: sqlite3.SQLITE_DENY)
    try:
        for _ in range(3):
            app.update_manager._derive_state()
            assert app.state['updates']['updateAction']['canWait']
    finally:
        app.operations.journal.db.set_authorizer(None)
    assert len(app.operations._activity) == 1


@pytest.mark.parametrize('runtime_ended', [False, True])
async def test_late_start_callback_cannot_revive_a_finished_operation(prepared, monkeypatch, runtime_ended):
    app = prepared
    sid = app._session()['id']
    written, release = asyncio.Event(), asyncio.Event()
    thread = asyncio.to_thread
    calls = 0
    async def delayed(*args, **kwargs):
        nonlocal calls
        calls += 1
        first = calls == 1
        result = await thread(*args, **kwargs)
        if first:
            written.set()
            await release.wait()
        return result
    monkeypatch.setattr('amplifier_web.operations.asyncio.to_thread', delayed)
    task = asyncio.create_task(app.operations.observe(sid, sid, event()))
    try:
        await asyncio.wait_for(written.wait(), 3)
        await app.operations.observe(sid, sid, final(sequence=2))
        if runtime_ended:
            app.operations.interrupted(sid)
        assert app.update_manager.app_busy()  # Earlier observer has not settled.
    finally:
        release.set()
        await task
    assert not app.operations.active_session_ids() and not app.operations._activity


@pytest.mark.parametrize('written_first', [False, True])
async def test_runtime_end_fences_pending_observer_before_and_after_its_write(prepared, monkeypatch, written_first):
    app = prepared
    sid = app._session()['id']
    entered, release = asyncio.Event(), asyncio.Event()
    thread = asyncio.to_thread
    async def delayed(*args, **kwargs):
        result = await thread(*args, **kwargs) if written_first else None
        entered.set()
        await release.wait()
        return result if written_first else await thread(*args, **kwargs)
    monkeypatch.setattr('amplifier_web.operations.asyncio.to_thread', delayed)
    task = asyncio.create_task(app.operations.observe(sid, sid, event()))
    await asyncio.wait_for(entered.wait(), 3)
    assert app.update_manager.app_busy()
    app.operations.interrupted(sid)
    release.set()
    await task
    assert app.operations.journal.status(sid, 'p1')['state'] == 'outcome_unknown'
    assert app.operations.active_session_ids() == {sid}
    await app.operations.close()
    app.operations = Operations(app)
    assert app.operations.active_session_ids() == {sid}


@pytest.mark.parametrize('written_first', [False, True])
async def test_proved_containment_release_fences_pending_observer(prepared, monkeypatch, written_first):
    app = prepared
    sid = app._session()['id']
    entered, release = asyncio.Event(), asyncio.Event()
    thread = asyncio.to_thread
    async def delayed(*args, **kwargs):
        result = await thread(*args, **kwargs) if written_first else None
        entered.set()
        await release.wait()
        return result if written_first else await thread(*args, **kwargs)
    monkeypatch.setattr('amplifier_web.operations.asyncio.to_thread', delayed)
    task = asyncio.create_task(app.operations.observe(sid, sid, event(), runtime_owner_id='original'))
    await asyncio.wait_for(entered.wait(), 3)
    app.operations.interrupted(sid, runtime_owner_id='original', owned_operations_released=True)
    release.set()
    if written_first:
        await task
        assert app.operations.journal.status(sid, 'p1')['state'] == 'outcome_unknown'
    else:
        with pytest.raises(ValueError, match='runtime ended'):
            await task
        assert app.operations.journal.list(sid) == []
    assert not app.operations.active_session_ids()
