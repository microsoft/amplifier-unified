"""Explicit update request delegates execution continuity to each agent."""

from .errors import AppError
from .update_restart import target


def idle_wait(state):
    """An explicit wait closes new work; ordinary staging never does."""
    drain = state.get('drain') or {}
    return bool(drain.get('phase') == 'waiting' and drain.get('waitForIdle'))


def _request_target(manager, args, origin):
    if origin not in {'ui', 'user'}:
        raise AppError('Choose this update from Updates.', 403)
    if getattr(manager, '_manual_handoff_commit_unknown', False) or manager.lock.locked():
        raise AppError('An update operation is already settling. Try again shortly.', 409)
    if not args or args != target(manager):
        raise AppError('The prepared update changed. Open Updates to see its current state.', 409)
    if manager.service.state['updates']['pendingApp'].get('featureSelection'):
        raise AppError('This action requires a prepared application update.', 409)


def wait_for_idle(manager, args, origin, request_id):
    """Persist only this target's admission fence with its command receipt."""
    _request_target(manager, args, origin)
    state = manager.service.state['updates']
    prior = state.get('drain') or {}
    if prior.get('phase') not in {None, 'released'}:
        raise AppError('Another update decision is already in progress.', 409)
    state['pendingApp'].pop('cancelledWait', None)
    state['drain'] = {'phase': 'waiting', 'workers': {}, 'messages': [],
        'target': {key: args[key] for key in ('revision', 'generation', 'attemptId')},
        'attemptId': args['attemptId'], 'hostInstanceId': args['hostInstanceId'],
        'waitForIdle': {'requestId': request_id}}
    manager._derive_state()
    manager.wakeup.set()


def cancel_target(manager):
    state = manager.service.state['updates']
    drain = state.get('drain') or {}
    if (not idle_wait(state) or manager.closed or manager.awaiting_restart()
            or getattr(manager, '_manual_handoff_commit_unknown', False)
            or drain.get('safeUpdate') or drain.get('workers') or drain.get('messages')
            or any(state.get(key) for key in ('pendingReplacement', 'pendingRestart'))):
        return None
    prepared = target(manager)
    if prepared is not None:
        if any(prepared.get(key) != value for key, value in drain['target'].items()):
            return None
        base = prepared
    elif state.get('phase') in {'staging', 'validating'} and state.get('pendingApp'):
        # Keep Cancel usable while a superseding release downloads; cancelling
        # only clears the idle-wait admission fence without disturbing staging.
        base = {'hostInstanceId': manager.service.instance_id, **drain['target']}
    else:
        return None
    return {**base, 'requestId': drain['waitForIdle']['requestId']}


def cancel_wait(manager, args, origin):
    if origin not in {'ui', 'user'}:
        raise AppError('Cancel this update wait from Updates.', 403)
    if not args or args != cancel_target(manager):
        raise AppError('This update wait changed or installation has begun. Check its current status.', 409)
    state = manager.service.state['updates']
    drain = state['drain']
    # No input was queued by this wait, and no execution was paused. Restore
    # ordinary work admission, without releasing any person's held input or
    # invoking resume/finish. Retain a decision about this exact candidate so
    # the next automatic tick cannot immediately undo Cancel.
    pending = state.get('pendingApp')
    if isinstance(pending, dict) and all(pending.get(key) == value for key, value in drain['target'].items()):
        pending['cancelledWait'] = {
            **drain['target'], 'requestId': drain['waitForIdle']['requestId']}
    drain.update(phase='released', result='cancelled')
    manager._derive_state()


def carry_cancelled_wait(state, pending, wait_request_id):
    """Carry a mid-download Cancel decision onto the newly staged candidate."""
    if not wait_request_id or not isinstance(pending, dict):
        return False
    drain = state.get('drain') or {}
    if (drain.get('phase') != 'released' or drain.get('result') != 'cancelled'
            or (drain.get('waitForIdle') or {}).get('requestId') != wait_request_id):
        return False
    keys = ('revision', 'generation', 'attemptId')
    if not all(pending.get(key) for key in keys):
        return False
    marker = {**{key: pending[key] for key in keys}, 'requestId': wait_request_id}
    if pending.get('cancelledWait') == marker:
        return False
    pending['cancelledWait'] = marker
    return True


def cancelled_for_candidate(pending):
    if not isinstance(pending, dict):
        return False
    cancelled = pending.get('cancelledWait')
    return bool(isinstance(cancelled, dict) and cancelled
                and all(pending.get(key) == cancelled.get(key)
                        for key in ('revision', 'generation', 'attemptId')))


def start(manager, args, origin):
    """Called under the action lock, in the same commit as the command receipt."""
    if origin not in {'ui', 'user'}:
        raise AppError('Start a safe update from Updates.', 403)
    state = manager.service.state['updates']
    if getattr(manager, '_manual_handoff_commit_unknown', False) or manager.lock.locked():
        raise AppError('An update operation is already settling. Try again shortly.', 409)
    if not args or args != target(manager):
        raise AppError('The prepared update changed. Open Updates to see its current state.', 409)
    pending = state['pendingApp']
    if pending.get('featureSelection') or not pending.get('generation'):
        raise AppError('This action requires a prepared application update.', 409)
    prior = state.get('drain') or {}
    selected = {k: args[k] for k in ('revision', 'attemptId', 'generation')}
    if prior.get('phase') == 'waiting' and prior.get('target') == selected:
        drain = prior
    elif prior.get('phase') in {None, 'released'}:
        from .update_drain import pending_waiters
        drain = {'phase': 'waiting', 'workers': pending_waiters(prior), 'messages': [],
                 'target': selected, 'attemptId': args['attemptId'], 'hostInstanceId': args['hostInstanceId']}
    else:
        raise AppError('Another update is still settling.', 409)
    if drain.get('safeUpdate'):
        return
    pending.pop('cancelledWait', None)
    drain['safeUpdate'] = True
    state['drain'] = drain
    # The explicit whole-update gesture also covers the included-component tier.
    state['applicationIntent'] = None
    pending.pop('updateIntent', None)
    state['sequence'] = {**(state.get('sequence') or {}), 'install': True}
    manager.wakeup.set()


def retry_proof(manager):
    """Recognize a known refusal before the runtime lifecycle was entered.

    No missing replacement marker alone proves absence of effects. The retained
    failure must also identify the lifecycle admission guard, which raises before
    yielding to activation. Unknown failures and active operations stay held.
    """
    state = manager.service.state['updates']
    drain, pending = state.get('drain') or {}, state.get('pendingApp') or {}
    failure = manager.diagnostics.state.get('latest') or {}
    target = drain.get('target') or {}
    if (manager.closed or manager.lock.locked() or manager.awaiting_restart()
            or state.get('phase') != 'error' or not drain.get('safeUpdate')
            or drain.get('phase') != 'waiting' or not pending.get('generation')
            or pending.get('featureSelection')
            or any(state.get(k) for k in ('pendingReplacement', 'pendingRestart', 'pendingRelease'))
            or set(target) != {'revision', 'generation', 'attemptId'}
            or any(not value or pending.get(key) != value for key, value in target.items())
            or failure.get('kind') != 'application' or failure.get('status') != 'failed'
            or failure.get('phase') != 'background-update'
            or failure.get('errorType') != 'RuntimeError'
            or not str(failure.get('failureLocation', '')).startswith('amplifier_web.service:runtime_lifecycle:')
            or not failure.get('id')
            or any(failure.get(k) != target[k] for k in ('revision', 'attemptId'))):
        return None
    return {**target, 'failureId': failure['id']}


def waiting(state):
    """True only when active worker suspension owns the drain target.

    A plain waitForIdle hold pauses new work without pausing any worker or
    pinning an older staged release, so it keeps following newer releases.
    """
    drain = state.get('drain') or {}
    return bool(drain.get('phase') == 'waiting' and (drain.get('safeUpdate') or drain.get('workers')))


def retarget_idle_wait(state, release):
    """Advance an active plain waitForIdle hold to a newly verified candidate."""
    drain = state.get('drain') or {}
    if (drain.get('phase') != 'waiting' or not drain.get('waitForIdle')
            or drain.get('safeUpdate') or drain.get('workers') or drain.get('messages')):
        return False
    if not all(release.get(key) for key in ('revision', 'generation', 'attemptId')):
        return False
    desired = {key: release[key] for key in ('revision', 'generation', 'attemptId')}
    if drain.get('target') == desired and drain.get('attemptId') == release['attemptId']:
        return False
    drain['target'] = desired
    drain['attemptId'] = release['attemptId']
    return True


def release_idle_wait(state, *, result='failed'):
    """Release an active plain waitForIdle hold so a staging error never deadlocks new work."""
    drain = state.get('drain') or {}
    if (drain.get('phase') != 'waiting' or not drain.get('waitForIdle')
            or drain.get('safeUpdate') or drain.get('workers') or drain.get('messages')):
        return False
    drain.update(phase='released', result=result)
    return True


async def enroll(manager):
    """One pause per active instance; the agent owns checkpoints and children."""
    from .update_drain import request_pause
    service = manager.service
    state = service.state['updates']
    if not waiting(state) or not (state.get('drain') or {}).get('safeUpdate'):
        return
    drain = state['drain']
    staged = target(manager)
    if not staged or any(staged.get(k) != v for k, v in drain['target'].items()):
        return
    from .participant_capabilities import capabilities_for
    for sid in list(getattr(service.runtime, 'workers', {})):
        session = service._session(sid, hydrate=False)
        if (sid not in drain['workers'] and session.get('status') == 'working'
                and capabilities_for(session).update_drain_pause and not service.assignments.blocked(session)):
            await request_pause(manager, sid)


def adoption_target(drain):
    return drain.get('target', {})
