"""Detached work remains an update blocker after its transport reply."""
import asyncio
import shlex
import sys

import pytest

from amplifier_web import update_drain
from amplifier_web.operations import Operations
from amplifier_web.update_restart import publish_targets
from amplifier_web.updates import UpdateManager
from test_kernels import host as computation_host, host_done
from test_operations import event, final, output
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
    assert not app.operations.active_session_ids()
    assert app.operations.journal.status(sid, 'p1')['state'] == 'outcome_unknown'
    await app.operations.close()
    app.operations = Operations(app)
    assert not app.update_manager.app_busy()
    assert app.operations.journal.status(sid, 'p1')['state'] == 'outcome_unknown'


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
    for _ in range(3):
        app.update_manager._derive_state()
        assert app.state['updates']['updateAction']['canWait']
    assert len(app.operations._activity) == 1


async def test_late_start_callback_cannot_revive_a_finished_operation(prepared, monkeypatch):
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
    if written_first:
        await task
        assert app.operations.journal.status(sid, 'p1')['state'] == 'outcome_unknown'
    else:
        with pytest.raises(ValueError, match='runtime ended'):
            await task
        assert app.operations.journal.list(sid) == []
    assert not app.operations.active_session_ids()
