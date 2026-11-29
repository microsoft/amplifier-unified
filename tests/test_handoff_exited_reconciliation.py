"""An explicit source recovery can prove release after its old worker exited."""
import asyncio
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from amplifier_web.runtime import RuntimeManager
from test_handoff_refusal import checkout
from test_worktrees import fixture, settle


async def failed_move(tmp_path, monkeypatch):
    app, adapter, root, sid = await fixture(tmp_path, monkeypatch)
    monkeypatch.setenv('AMPLIFIER_SESSION_STATE_HOME', str(tmp_path / 'locks'))
    target = await checkout(app, sid)
    adapter.quiesce_for_handoff.side_effect = RuntimeError('lost release confirmation')
    pending = (await app.dispatch('worktree.handoff', {'sessionId': sid,
        'id': target['id'], 'expectedExecutionRevision': 0}, command_id='original'))['result']
    await settle(app)
    original = app.worktrees.read(sid, pending['id'])
    assert original['phase'] == 'unknown' and original['step'] == 'releasing'
    session = app._session(sid)
    session.update(status='error', interruptionRevision=4,
        task={'id': 'release', 'revision': 7, 'status': 'active'},
        messages=[{'id': 'saved-child-result', 'role': 'assistant', 'text': 'Planning completed.'}])
    app.worktrees.changed()
    manager = RuntimeManager()
    manager.stop = AsyncMock()
    manager.start = AsyncMock(side_effect=AssertionError('recovery must not start work'))
    manager.workers[sid] = {'process': SimpleNamespace(returncode=1),
        'runtimeOwnerId': 'original-owner', 'executionEnded': True, 'bridge_tasks': set()}
    app.runtime = manager
    app.worktrees.bind_runtime()
    return app, manager, root, sid, target, original


async def reconcile(app, sid, original, destination='source'):
    response = await app.dispatch('worktree.reconcile', {'sessionId': sid,
        'id': original['id'], 'expectedRevision': original['revision'],
        'destination': destination, 'evidence': 'Original worker exited; preserve saved source.'},
        command_id='deliberate-recovery')
    await asyncio.wait_for(settle(app), 5)
    return app.worktrees.read(sid, response['result']['id'])


async def close(app, manager):
    manager.workers.clear()
    manager._preparations.clear()
    await app.close()


async def test_exited_source_reconciliation_proves_lease_without_replay(tmp_path, monkeypatch):
    from amplifier_foundation.session import SharedSessionStore
    app, manager, root, sid, target, original = await failed_move(tmp_path, monkeypatch)
    try:
        result = await reconcile(app, sid, original)
        assert result['phase'] == 'applied'
        assert result['recoveryBoundary']['workerAbsent'] is True
        assert result['release']['quiesced'] is True
        assert result['release']['releaseOwner']['acquisition_id']
        assert result['release']['releaseOwner']['acquisition_id'] != result['recoveryBoundary']['ownershipAcquisitionId']
        assert app.worktrees.read(sid, original['id'])['phase'] == 'reconciled'
        assert not app.worktrees.execution_state(sid)['fenced']
        session = app._session(sid)
        assert session['workingDirectory'] == str(root)
        assert session['interruptionRevision'] == 4
        assert session['task'] == {'id': 'release', 'revision': 7, 'status': 'active'}
        assert session['messages'] == [{'id': 'saved-child-result', 'role': 'assistant', 'text': 'Planning completed.'}]
        assert not result['inputsReplayed'] and not result['resumeRequested']
        assert (Path(target['path']) / 'a.txt').read_text() == 'original\n'
        manager.start.assert_not_awaited()
        manager.stop.assert_awaited_once_with(sid)
        held = SharedSessionStore(root, sid).acquire(app='next-owner')
        held.release()
    finally:
        await close(app, manager)


@pytest.mark.parametrize('blocker', ['unfinished-exit', 'bridge', 'preparation', 'live-worker', 'foreign-writer', 'target-choice'])
async def test_source_choice_does_not_bypass_unsettled_or_foreign_owner(tmp_path, monkeypatch, blocker):
    from amplifier_foundation.session import SharedSessionStore
    app, manager, root, sid, _, original = await failed_move(tmp_path, monkeypatch)
    held = None
    pending = None
    try:
        row = manager.workers[sid]
        if blocker == 'unfinished-exit':
            row['executionEnded'] = False
        elif blocker == 'bridge':
            pending = asyncio.create_task(asyncio.Event().wait())
            row['bridge_tasks'].add(pending)
        elif blocker == 'preparation':
            manager._preparations[sid] = {}
        elif blocker == 'live-worker':
            row['process'].returncode = None
        elif blocker == 'foreign-writer':
            held = SharedSessionStore(root, sid).acquire(app='another-writer')
        # The ordinary boundary remains authoritative whenever the proof fails.
        manager.handoff_boundary = AsyncMock(side_effect=RuntimeError('ordinary boundary remains required'))
        result = await reconcile(app, sid, original,
            'target' if blocker == 'target-choice' else 'source')
        assert result['phase'] in {'rejected', 'unknown'}
        assert 'recoveryBoundary' not in result
        assert app.worktrees.read(sid, original['id'])['phase'] == 'unknown'
        assert app.worktrees.execution_state(sid)['fenced']
        assert app._session(sid).get('workingDirectory', str(root)) == str(root)
        manager.handoff_boundary.assert_awaited()
        manager.stop.assert_not_awaited()
        manager.start.assert_not_awaited()
    finally:
        if held:
            held.release()
        if pending:
            pending.cancel()
            await asyncio.gather(pending, return_exceptions=True)
        await close(app, manager)


@pytest.mark.parametrize('change', ['stop', 'replacement', 'lost-proof'])
async def test_recovery_rechecks_authority_owner_and_positive_release(tmp_path, monkeypatch, change):
    app, manager, root, sid, _, original = await failed_move(tmp_path, monkeypatch)
    quiesce = manager.quiesce_for_handoff
    async def changed(session, request_id, **kwargs):
        if change == 'stop':
            app._session(sid).update(status='stopped', interruptionRevision=5)
        elif change == 'replacement':
            manager.workers[sid] = dict(manager.workers[sid])
        elif change == 'lost-proof':
            return {'quiesced': False}
        return await quiesce(session, request_id, **kwargs)
    manager.quiesce_for_handoff = changed
    try:
        result = await reconcile(app, sid, original)
        assert result['phase'] in {'rejected', 'unknown'}
        assert result['recoveryBoundary']['workerAbsent']
        assert not result.get('release')
        assert app.worktrees.read(sid, original['id'])['phase'] == 'unknown'
        assert app.worktrees.execution_state(sid)['fenced']
        assert app._session(sid).get('workingDirectory', str(root)) == str(root)
        if change == 'stop':
            assert app._session(sid)['status'] == 'stopped'
            assert app._session(sid)['interruptionRevision'] == 5
        manager.stop.assert_not_awaited()
        manager.start.assert_not_awaited()
    finally:
        await close(app, manager)
