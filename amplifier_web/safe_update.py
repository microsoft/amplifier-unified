"""Explicit update request delegates execution continuity to each agent."""

from .errors import AppError
from .update_restart import target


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
    drain = state.get('drain') or {}
    return bool(drain.get('safeUpdate') and drain.get('phase') == 'waiting')


async def enroll(manager):
    """One pause per active instance; the agent owns checkpoints and children."""
    from .update_drain import request_pause
    service = manager.service
    state = service.state['updates']
    if not waiting(state):
        return
    drain = state['drain']
    staged = target(manager)
    if not staged or any(staged.get(k) != v for k, v in drain['target'].items()):
        return
    for sid in list(getattr(service.runtime, 'workers', {})):
        session = service._session(sid, hydrate=False)
        if (sid not in drain['workers'] and session.get('status') == 'working'
                and not session.get('externalAgent') and not service.assignments.blocked(session)):
            await request_pause(manager, sid)


def adoption_target(drain):
    return drain.get('target', {})
