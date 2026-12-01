"""Only a known pre-effect lifecycle refusal allows retry of a retained safe update."""
import asyncio
import copy
from unittest.mock import AsyncMock

import pytest

from amplifier_web.service import AppError
from amplifier_web.safe_update import retry_proof
from amplifier_web.update_restart import target
from test_owner_update_wait import waiting  # noqa: F401 -- real service and update owner


class Harness:
    """The `waiting` fixture's service, with the staged application attempt on record."""

    def __init__(self, app):
        self.app, self.manager = app, app.update_manager
        self.sid = app._session()['id']
        self.release = app.state['updates']['pendingApp']
        # Staging records the attempt. A later failure carries its kind,
        # revision and attempt, which the retry proof compares with the target.
        self.manager.diagnostics.begin('application', self.release['revision'], self.release['attemptId'])


async def failed(h):
    await h.app.dispatch('updates.safeResume', target(h.manager), origin='ui',
        command_id='safe-update', include_state=False)
    h.manager.diagnostics.record('background-update', 'failed', errorType='RuntimeError',
        failureLocation='amplifier_web.service:runtime_lifecycle:1849')
    h.app.state['updates'].update(phase='error', error='Runtime host is closing.')
    return retry_proof(h.manager)


@pytest.mark.parametrize('origin', ['ui', 'agent'])
async def test_explicit_retry_keeps_same_target_and_stop_without_duplicate_effects(waiting, monkeypatch, origin):
    h = Harness(waiting)
    proof = await failed(h)
    assert proof
    state = h.app.state['updates']
    before = copy.deepcopy(state['drain'])
    stop = h.app._session(h.sid).get('interruptionRevision', 0)
    app = AsyncMock()
    monkeypatch.setattr(h.manager, 'app', app)
    receipt = await h.app.dispatch('updates.install', {}, origin=origin,
        command_id='retry-known-refusal', include_state=False)
    await asyncio.gather(*list(h.app.tasks))
    assert receipt['accepted'] and app.await_count == 1
    assert state['phase'] == 'app-staged' and state['error'] is None
    duplicate = await h.app.dispatch('updates.install', {}, origin=origin,
        command_id='retry-known-refusal', include_state=False)
    assert duplicate['duplicate'] and app.await_count == 1
    assert state['drain'] == before
    assert h.app._session(h.sid).get('interruptionRevision', 0) == stop
    assert h.manager.diagnostics.state['lastFailure']['id'] == proof['failureId']
    # A separately queued command with the old proof cannot repeat the effect
    # or replace the active operation's diagnostic state with another error.
    phase = state['phase']
    await h.manager.command('install', {}, 'stale-queued-retry', proof)
    assert app.await_count == 1 and state['phase'] == phase
    assert state['safeUpdateRetryResult']['status'] == 'rejected'


@pytest.mark.parametrize('change', ['unknown', 'replacement', 'restart', 'preparing',
    'revision', 'attempt', 'generation', 'interrupted', 'other-failure'])
async def test_retry_refuses_unknown_active_or_changed_effects(waiting, change):
    h = Harness(waiting)
    assert await failed(h)
    state = h.app.state['updates']
    failure = h.manager.diagnostics.state['latest']
    if change == 'unknown': failure.pop('failureLocation')
    elif change == 'replacement': state['pendingReplacement'] = {'attemptId': h.release['attemptId']}
    elif change == 'restart': state['pendingRestart'] = {'attemptId': h.release['attemptId']}
    elif change == 'preparing': await h.manager.lock.acquire()
    elif change in {'revision', 'attempt', 'generation'}:
        state['pendingApp'][{'attempt': 'attemptId'}.get(change, change)] = 'changed'
    elif change == 'interrupted': state['phase'] = 'interrupted'
    elif change == 'other-failure': failure['failureLocation'] = 'amplifier_web.app_updates:_activate:900'
    try:
        with pytest.raises(AppError):
            await h.app.dispatch('updates.install', {}, origin='ui',
                command_id='refused-retry', include_state=False)
        assert not state.get('safeUpdateRetryResult')
    finally:
        if change == 'preparing': h.manager.lock.release()


async def test_target_changed_after_admission_never_calls_activation(waiting, monkeypatch):
    h = Harness(waiting)
    proof = await failed(h)
    app = AsyncMock()
    monkeypatch.setattr(h.manager, 'app', app)
    h.app.state['updates']['pendingApp']['generation'] = 'another-target'
    await h.manager.command('install', {}, 'changed-target', proof)
    app.assert_not_awaited()
    assert h.app.state['updates']['safeUpdateRetryResult']['status'] == 'rejected'
