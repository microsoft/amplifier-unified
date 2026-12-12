"""Current work and native owners matter to updates; historical outcomes do not."""
import asyncio
import copy
import shlex
import sqlite3
import sys
import time
from contextlib import ExitStack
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


@pytest.fixture
def native_dependency(prepared, monkeypatch):
    """Use the real native writer exclusion without starting another runtime."""
    from amplifier_web.runtime import RuntimeManager
    runtime = RuntimeManager(command=['unused'])
    runtime.home = prepared.data_dir
    monkeypatch.setattr(prepared, 'runtime', runtime)
    yield runtime
    runtime.workers.clear()
    runtime._preparations.clear()
    runtime._locks.clear()


def journal_bytes(app):
    return {name: list(app.operations.journal.db.execute('SELECT * FROM ' + name))
            for name in ('operations', 'operation_events', 'operation_output')}


async def legacy_ended(app, native=None):
    sid = app._session()['id']
    await app.operations.observe(sid, native or sid, event())
    await app.operations.observe(sid, native or sid, output())
    app.operations.interrupted(sid)
    await app.operations.close()
    app.operations = Operations(app)
    return sid


async def reconcile_replacement(app):
    return await update_drain.prepare(app.update_manager, app.state['updates']['pendingApp'])


async def test_restored_operation_history_is_not_current_update_activity(
        prepared, native_dependency):
    app = prepared
    sid = await legacy_ended(app, 'original-child')
    saved = journal_bytes(app)
    assert not app.operations.active_session_ids()
    assert not app.update_manager.busy()
    assert not app.update_manager.app_busy()
    assert await reconcile_replacement(app)
    assert app.operations.status(sid, 'p1')['state'] == 'outcome_unknown'
    assert journal_bytes(app) == saved


@pytest.mark.parametrize('missing', ['conversation', 'workspace'])
async def test_historical_operation_without_current_location_does_not_hold_update(
        prepared, native_dependency, monkeypatch, tmp_path, missing):
    from amplifier_web.update_blockers import operation_holds, retain_operation_holds
    app = prepared
    sid = await legacy_ended(app, 'original-child')
    saved = journal_bytes(app)
    if missing == 'conversation':
        app.state['sessions'] = []
        resolve = app.directory.resolve
        monkeypatch.setattr(app.directory, 'resolve', lambda identity:
                            None if identity == sid else resolve(identity))
    else:
        workspace = tmp_path / 'removed-workspace'
        workspace.mkdir()
        app._session()['workspace'] = str(workspace)
        workspace.rmdir()

    assert await reconcile_replacement(app)
    expected = operation_holds(app)
    async with app.lock:
        with ExitStack() as holds:
            retain_operation_holds(app, expected, holds)
    assert not app.operations.active_session_ids()
    assert not app.operations.native_blocked_session_ids()
    assert not app.update_manager.app_busy()
    assert journal_bytes(app) == saved
    if missing == 'workspace':
        assert not workspace.exists()


@pytest.mark.parametrize('native', ['current', 'original-child'])
async def test_deleted_workspace_keeps_actual_native_writer_exclusion(
        prepared, native_dependency, tmp_path, native):
    from amplifier_foundation.session import SharedSessionStore, SessionBusyError
    from amplifier_web.update_blockers import operation_holds, retain_operation_holds
    app = prepared
    sid = await legacy_ended(app, 'original-child')
    workspace = tmp_path / 'removed-workspace'
    workspace.mkdir()
    app._session()['workspace'] = str(workspace)
    store = SharedSessionStore(workspace, sid if native == 'current' else native)
    writer = store.acquire(app='actual-native-writer')
    workspace.rmdir()
    saved = journal_bytes(app)
    try:
        assert not await reconcile_replacement(app)
        assert app.operations.native_blocked_session_ids() == {sid}
    finally:
        writer.release()
    assert await reconcile_replacement(app)
    expected = operation_holds(app)
    async with app.lock:
        with ExitStack() as holds:
            retain_operation_holds(app, expected, holds)
            with pytest.raises(SessionBusyError):
                store.acquire(app='late-native-writer')
    assert not workspace.exists()
    assert journal_bytes(app) == saved


@pytest.mark.parametrize('owner', ['worker', 'preparation', 'observation'])
async def test_unresolved_conversation_keeps_actual_current_activity(
        prepared, native_dependency, monkeypatch, owner):
    app = prepared
    sid = await legacy_ended(app, 'original-child')
    app.state['sessions'] = []
    resolve = app.directory.resolve
    monkeypatch.setattr(app.directory, 'resolve', lambda identity:
                        None if identity == sid else resolve(identity))
    if owner == 'worker':
        native_dependency.workers[sid] = {'runtimeOwnerId': 'current-owner'}
    elif owner == 'preparation':
        native_dependency._preparations[sid] = object()
    else:
        app.operations._unobserved[(sid, 'failed-current-observation', 'current-owner', 'original-child', None, None, None)] = True
    saved = journal_bytes(app)
    assert sid in app.operations.native_dependency_holds()
    assert not await reconcile_replacement(app)
    assert app.operations.native_blocked_session_ids() == {sid}
    assert journal_bytes(app) == saved


async def test_legacy_ended_owner_retains_history_and_final_native_exclusion(
        prepared, native_dependency, monkeypatch):
    from amplifier_foundation.session import SharedSessionStore, SessionBusyError
    from amplifier_web.update_blockers import operation_holds, retain_operation_holds
    app = prepared
    original = '0000000000000000-13f9bf2b91564d9f_self'
    sid = await legacy_ended(app, original)
    saved = journal_bytes(app)
    status = app.operations.status(sid, 'p1')
    assert status['state'] == 'outcome_unknown' and status['returncode'] is None
    assert not status['controlAvailable'] and 'hostRuntimeOwnerId' not in status
    assert not app.update_manager.app_busy()
    assert await reconcile_replacement(app)
    assert not app.update_manager.app_busy()
    assert not app.operations.active_session_ids()
    assert not app.update_manager.busy()
    assert journal_bytes(app) == saved
    assert app.operations.status(sid, 'p1') == status

    # Candidate verification may await: reacquire BOTH original and current
    # native identities at final admission, and retain them through replacement.
    expected = operation_holds(app)
    stores = [SharedSessionStore(app._session()['workspace'], identity) for identity in (sid, original)]
    async with app.lock:
        with ExitStack() as holds:
            retain_operation_holds(app, expected, holds)
            for store in stores:
                with pytest.raises(SessionBusyError):
                    store.acquire(app='competing-writer')
    for store in stores:
        store.acquire(app='after-replacement-boundary').release()

    # Display and activation read the projection; no repeated native or journal
    # work, and no reading retained command output/history at publication.
    monkeypatch.setattr(native_dependency, 'stopped_boundary',
                        lambda *args: pytest.fail('Publication must not reacquire native writers'))
    app.operations.journal.db.set_authorizer(lambda *args: sqlite3.SQLITE_DENY)
    try:
        for _ in range(3):
            app.update_manager._derive_state()
            assert not app.update_manager.app_busy()
            assert not app.update_manager.busy()
    finally:
        app.operations.journal.db.set_authorizer(None)
    assert journal_bytes(app) == saved
    assert not app.operations.active_session_ids()
    assert app.operations.status(sid, 'p1')['state'] == 'outcome_unknown'


@pytest.mark.parametrize('guard', ['worker', 'preparation', 'lock', 'current-native',
                                   'original-native', 'failed-observation', 'missing-observer'])
async def test_ended_owner_needs_current_and_original_writer_exclusion(
        prepared, native_dependency, monkeypatch, guard):
    from amplifier_foundation.session import SharedSessionStore
    app = prepared
    original = 'original-child'
    sid = await legacy_ended(app, original)
    saved = journal_bytes(app)
    held = None
    if guard == 'worker':
        native_dependency.workers[sid] = {'runtimeOwnerId': 'new-owner'}
    elif guard == 'preparation':
        native_dependency._preparations[sid] = object()
    elif guard == 'lock':
        native_dependency._locks[sid] = asyncio.Lock()
        await native_dependency._locks[sid].acquire()
    elif guard.endswith('-native'):
        held = SharedSessionStore(app._session()['workspace'],
            original if guard == 'original-native' else sid).acquire(app='independent-writer')
    elif guard == 'failed-observation':
        app.operations._unobserved[(sid, 'unknown-write', 'new-owner', 'original-child', None, None, None)] = True
    else:
        monkeypatch.setattr(native_dependency, 'stopped_boundary', None)
    try:
        assert not await reconcile_replacement(app)
        assert app.operations.active_session_ids() == ({sid} if guard == 'failed-observation' else set())
        assert app.operations.native_blocked_session_ids() == {sid}
        assert journal_bytes(app) == saved
    finally:
        if held:
            held.release()


@pytest.mark.parametrize('change', ['worker', 'preparation', 'current-native', 'original-native'])
async def test_ended_dependency_final_admission_rechecks_after_candidate_awaits(
        prepared, native_dependency, change):
    from amplifier_foundation.session import SharedSessionStore
    from amplifier_web.update_blockers import operation_holds, retain_operation_holds
    app = prepared
    sid = await legacy_ended(app, 'original-child')
    saved = journal_bytes(app)
    assert await reconcile_replacement(app)
    expected = operation_holds(app)
    held = None
    if change == 'worker':
        native_dependency.workers[sid] = {'runtimeOwnerId': 'successor',
                                        'process': SimpleNamespace(returncode=None)}
    elif change == 'preparation':
        native_dependency._preparations[sid] = object()
    else:
        held = SharedSessionStore(app._session()['workspace'],
            'original-child' if change == 'original-native' else sid).acquire(app='late-writer')
    try:
        async with app.lock:
            with ExitStack() as holds, pytest.raises((ValueError, RuntimeError)):
                retain_operation_holds(app, expected, holds)
    finally:
        if held:
            held.release()
    assert journal_bytes(app) == saved


async def test_current_writer_blocks_even_when_another_owner_ended(prepared, native_dependency):
    app = prepared
    sid = app._session()['id']
    await app.operations.observe(sid, sid, event(), runtime_owner_id='original')
    native_dependency.workers[sid] = {'runtimeOwnerId': 'original'}
    app.operations.interrupted(sid, runtime_owner_id='successor')
    saved = journal_bytes(app)
    status = app.operations.status(sid, 'p1')
    assert status['state'] == 'outcome_unknown' and 'hostLifecycleRelease' not in status
    assert not await reconcile_replacement(app)
    native_dependency.workers.pop(sid)
    # The current writer's absence releases the app dependency, without claiming
    # that the original command completed or adopting a successor's receipt.
    assert await reconcile_replacement(app)
    assert app.operations.status(sid, 'p1') == status
    assert journal_bytes(app) == saved
    await app.operations.close()
    app.operations = Operations(app)
    assert not app.update_manager.app_busy()  # History is not current activity.
    assert await reconcile_replacement(app)
    assert journal_bytes(app) == saved


@pytest.mark.parametrize('session_kind', ['root', 'worker'])
async def test_recovered_unknown_child_is_not_presented_as_current_work(
        prepared, native_dependency, session_kind):
    app = prepared
    parent = await legacy_ended(app)
    await app.dispatch('session.create', {'title': 'Historical background task'})
    child = app._session()
    child.update(parentId=parent, sessionKind=session_kind, status='idle')
    sid = child['id']
    await app.operations.observe(sid, sid, event('child-op'))
    await app.operations.observe(sid, sid, output('child-op'))
    await app.operations.close()
    app.operations = Operations(app)
    status = app.operations.status(sid, 'child-op')
    saved = journal_bytes(app)
    assert status['state'] == 'outcome_unknown' and status['returncode'] is None
    assert status['interruptionReason'] == 'The host restarted; work was not replayed.'
    assert not status['controlAvailable'] and 'hostLifecycleRelease' not in status
    blockers = [row for row in app.update_manager.app_blockers() if row['kind'] == 'operation']
    assert blockers == []
    assert await reconcile_replacement(app)
    assert not app.operations.active_session_ids()
    assert not app.update_manager.app_busy() and not app.update_manager.busy()
    assert app.operations.status(sid, 'child-op') == status
    assert journal_bytes(app) == saved


async def test_ordinary_pending_update_checks_native_hints_without_historical_busy_state(
        prepared, native_dependency, monkeypatch):
    app, manager = prepared, prepared.update_manager
    await legacy_ended(app)
    assert not manager.app_busy()
    manager._update_health_initial = manager._storage_policy_due = False
    manager._storage_last_pass = time.time()
    monkeypatch.setattr(manager, 'check_due', lambda: None)
    monkeypatch.setattr('amplifier_web.manual_app_handoff.awaiting_verification', lambda manager: False)
    reached = []
    async def activation(manager):
        reached.append(await update_drain.prepare(manager, app.state['updates']['pendingApp']))
    monkeypatch.setattr('amplifier_web.app_updates.activate', activation)
    await manager.tick()
    assert reached == [True]
    assert not manager.app_busy()




async def test_current_observation_after_ended_owner_reblocks_without_reviving_history(
        prepared, native_dependency, monkeypatch):
    app = prepared
    sid = await legacy_ended(app)
    assert await reconcile_replacement(app)
    original = app.operations.status(sid, 'p1')
    entered, release = asyncio.Event(), asyncio.Event()
    thread = asyncio.to_thread
    async def delayed(*args, **kwargs):
        entered.set()
        await release.wait()
        return await thread(*args, **kwargs)
    monkeypatch.setattr('amplifier_web.operations.asyncio.to_thread', delayed)
    observation = asyncio.create_task(app.operations.observe(sid, sid, event('current'), runtime_owner_id='current'))
    await entered.wait()
    try:
        assert app.update_manager.app_busy()
        assert not await reconcile_replacement(app)
    finally:
        release.set()
        await observation
    assert app.update_manager.app_busy()  # Actual admitted process, not just its callback.
    await app.operations.observe(sid, sid, final('current', sequence=2), runtime_owner_id='current')
    assert await reconcile_replacement(app)
    assert not app.update_manager.app_busy()
    assert not app.operations.active_session_ids() and not app.update_manager.busy()
    assert app.operations.status(sid, 'p1') == original


@pytest.mark.parametrize('written_first', [False, True])
async def test_late_original_observation_retains_end_authority_without_completing_work(
        prepared, native_dependency, monkeypatch, written_first):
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
    observation = asyncio.create_task(app.operations.observe(sid, sid, event(), runtime_owner_id='original'))
    await entered.wait()
    try:
        app.operations.interrupted(sid, runtime_owner_id='original')
        assert not await update_drain.prepare(app.update_manager, app.state['updates']['pendingApp'])
    finally:
        release.set()
        await observation
    status = app.operations.status(sid, 'p1')
    assert status['state'] == 'outcome_unknown' and status['returncode'] is None
    assert status['hostLifecycleRelease'] == {'runtimeOwnerId': 'original', 'kind': 'runtime-observer-ended'}
    saved = journal_bytes(app)
    assert await update_drain.prepare(app.update_manager, app.state['updates']['pendingApp'])
    assert journal_bytes(app) == saved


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
    assert not app.operations.active_session_ids()
    assert app.operations.journal.status(sid, 'p1')['state'] == 'outcome_unknown'
    await app.operations.close()
    app.operations = Operations(app)
    assert not app.update_manager.app_busy()
    assert app.operations.journal.status(sid, 'p1')['state'] == 'outcome_unknown'
    await app.operations.observe(sid, sid, final())
    assert not app.update_manager.app_busy()


async def test_failed_observation_keeps_original_child_identity_after_owner_exit(
        prepared, native_dependency, monkeypatch):
    from amplifier_foundation.session import SharedSessionStore
    app = prepared
    sid = app._session()['id']
    native = 'unrecorded-original-child'
    with monkeypatch.context() as failure:
        def refuse(*args, **kwargs):
            raise OSError('Observation was not recorded')
        failure.setattr(app.operations.journal, 'ingest', refuse)
        with pytest.raises(OSError, match='not recorded'):
            await app.operations.observe(sid, native, event(), runtime_owner_id='original')
    assert app.operations.active_session_ids() == {sid}
    held = SharedSessionStore(app._session()['workspace'], native).acquire(app='surviving-child')
    try:
        app.operations.interrupted(sid, runtime_owner_id='original')
        assert not app.operations.active_session_ids()
        assert not await reconcile_replacement(app)
        assert app.operations.native_blocked_session_ids() == {sid}
    finally:
        held.release()
    assert await reconcile_replacement(app)
    assert app.operations.journal.list(sid) == []


@pytest.mark.parametrize('late_callback', [False, True])
async def test_terminal_observation_releases_failed_observation_with_warm_worker(
        prepared, native_dependency, monkeypatch, late_callback):
    app = prepared
    sid = app._session()['id']
    await app.operations.observe(sid, sid, event(), runtime_owner_id='original')
    native_dependency.workers[sid] = {'runtimeOwnerId': 'original'}
    entered, release = asyncio.Event(), asyncio.Event()
    ingest, thread = app.operations.journal.ingest, asyncio.to_thread

    def fail_output(*args, **kwargs):
        if args[2]['phase'] == 'output':
            raise OSError('Synthetic missing output observation')
        return ingest(*args, **kwargs)

    async def delayed_failure(*args, **kwargs):
        try:
            return await thread(*args, **kwargs)
        except OSError:
            entered.set()
            if late_callback:
                await release.wait()
            raise

    monkeypatch.setattr(app.operations.journal, 'ingest', fail_output)
    monkeypatch.setattr('amplifier_web.operations.asyncio.to_thread', delayed_failure)
    failed = asyncio.create_task(app.operations.observe(sid, sid, output(), runtime_owner_id='original'))
    try:
        await asyncio.wait_for(entered.wait(), 3)
        if not late_callback:
            with pytest.raises(OSError, match='missing output'):
                await failed
            assert not await reconcile_replacement(app)
        await app.operations.observe(sid, sid, final(), runtime_owner_id='original')
    finally:
        release.set()
        if late_callback:
            with pytest.raises(OSError, match='missing output'):
                await failed
    saved = journal_bytes(app)
    assert app.operations.journal.status(sid, 'p1')['state'] == 'completed'
    assert not app.operations.active_session_ids()
    assert not app.operations._activity
    assert await reconcile_replacement(app)
    assert not app.operations.native_dependency_holds()
    assert not app.operations.native_blocked_session_ids()
    assert not app.update_manager.app_busy()
    assert sid in native_dependency.workers  # No worker was killed or retired.
    assert journal_bytes(app) == saved


async def test_rejected_observation_after_completion_does_not_revive_operation(prepared, native_dependency):
    app = prepared
    sid = app._session()['id']
    await app.operations.observe(sid, sid, event(), runtime_owner_id='original')
    await app.operations.observe(sid, sid, final(), runtime_owner_id='original')
    native_dependency.workers[sid] = {'runtimeOwnerId': 'original'}
    saved = journal_bytes(app)
    with pytest.raises(ValueError, match='Out-of-order'):
        await app.operations.observe(sid, sid, output(), runtime_owner_id='original')
    assert not app.operations.active_session_ids()
    assert await reconcile_replacement(app)
    assert not app.operations.native_dependency_holds()
    assert not app.update_manager.app_busy()
    assert not app.operations._activity
    assert journal_bytes(app) == saved


@pytest.mark.parametrize('different', ['operation', 'native', 'runtime', 'mount'])
async def test_terminal_result_does_not_clear_another_failed_observation(
        prepared, native_dependency, different):
    app = prepared
    sid = app._session()['id']
    await app.operations.observe(sid, sid, event(), runtime_owner_id='original')
    await app.operations.observe(sid, sid, final(), runtime_owner_id='original')
    native_dependency.workers[sid] = {'runtimeOwnerId': 'original'}
    late = output()
    native, owner = sid, 'original'
    if different == 'operation':
        late = {**output('unrecorded'), 'chunk': None}
    elif different == 'native':
        native = 'different-native'
    elif different == 'runtime':
        owner = 'different-runtime'
    else:
        late['ownerId'] = 'different-mount'
    saved = journal_bytes(app)
    with pytest.raises(ValueError):
        await app.operations.observe(sid, native, late, runtime_owner_id=owner)
    # A duplicate completion from the first operation cannot settle another
    # binding's unknown work, even when both came from the same warm worker.
    await app.operations.observe(sid, sid, final(), runtime_owner_id='original')
    assert app.operations.active_session_ids() == {sid}
    assert app.operations.native_dependency_holds() == {sid: [native]}
    assert not await reconcile_replacement(app)
    assert app.update_manager.app_busy()
    assert journal_bytes(app) == saved


async def test_withdrawn_app_update_does_not_keep_its_ownership_sample_as_global_busy(
        prepared, native_dependency):
    from amplifier_foundation.session import SharedSessionStore
    app = prepared
    await legacy_ended(app, 'prior-child')
    saved = journal_bytes(app)
    held = SharedSessionStore(app._session()['workspace'], 'prior-child').acquire(app='independent-child')
    try:
        assert not await reconcile_replacement(app)
        assert app.update_manager.app_busy()
        app.state['updates'].pop('pendingApp')
        assert not app.update_manager.busy()
        assert not app.operations.active_session_ids()
        assert journal_bytes(app) == saved
    finally:
        held.release()


async def test_current_native_writer_survives_journal_reopen_then_releases_app_dependency(
        prepared, native_dependency):
    app = prepared
    sid = app._session()['id']
    original_native = 'detached-original'
    # This independent process retains the actual native writer lock. Reopening
    # the operation journal neither terminates it nor proves that it ended.
    process = await asyncio.create_subprocess_exec(
        sys.executable, '-u', '-c',
        "from amplifier_foundation.session import SharedSessionStore\n"
        "import sys\n"
        "held = SharedSessionStore(sys.argv[1], sys.argv[2]).acquire(app='detached-native-writer')\n"
        "try:\n"
        "    print('writer-held', flush=True)\n"
        "    sys.stdin.readline()\n"
        "finally:\n"
        "    held.release()\n",
        app._session()['workspace'], original_native,
        stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
    try:
        assert await asyncio.wait_for(process.stdout.readline(), 10) == b'writer-held\n'
        await app.operations.observe(sid, original_native, event(), runtime_owner_id='original-runtime')
        await app.operations.observe(sid, original_native, output(), runtime_owner_id='original-runtime')
        await app.operations.close()
        app.operations = Operations(app)
        status = app.operations.status(sid, 'p1')
        saved = journal_bytes(app)
        assert status['state'] == 'outcome_unknown' and not status['controlAvailable']
        assert process.returncode is None
        assert not await reconcile_replacement(app)
        assert not app.operations.active_session_ids()
        assert app.operations.native_blocked_session_ids() == {sid}
        process.stdin.write(b'finish\n')
        await process.stdin.drain()
        assert await asyncio.wait_for(process.wait(), 10) == 0
        assert await reconcile_replacement(app)
        assert not app.update_manager.app_busy() and not app.update_manager.busy()
        assert app.operations.status(sid, 'p1') == status  # No invented final event.
        assert journal_bytes(app) == saved
    finally:
        if process.returncode is None:
            process.kill()
        await process.wait()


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
    assert not app.operations.active_session_ids()
    await app.operations.close()
    app.operations = Operations(app)
    assert not app.operations.active_session_ids()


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
