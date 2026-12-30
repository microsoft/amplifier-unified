"""Explicit consent for one qualified application restart, never a replay policy."""
import re
import sys


class RestartRejected(ValueError):
    pass


def target(manager):
    state = manager.service.state['updates']
    release = state.get('pendingApp') or {}
    if (manager.closed or manager.awaiting_restart() or state.get('phase') != 'app-staged'
            or state.get('application', {}).get('canInstall') is False
            or not re.fullmatch('[a-f0-9]{40}', str(release.get('revision', '')))
            or not re.fullmatch('[a-f0-9]{32}', str(release.get('generation', '')))
            or not isinstance(release.get('attemptId'), str) or not release['attemptId']):
        return None
    return {'hostInstanceId': manager.service.instance_id,
            **{key: release[key] for key in ('revision', 'generation', 'attemptId')}}


def publish_targets(manager, *, blockers=None):
    state = manager.service.state['updates']
    prepared = target(manager)
    state['forceRestartTarget'] = prepared
    drain = state.get('drain') or {}
    state['safeResumeTarget'] = prepared if (prepared
        and not (state.get('pendingApp') or {}).get('featureSelection')
        and not (drain.get('safeUpdate') and drain.get('phase') != 'released')) else None
    from .safe_update import idle_wait, cancel_target
    available = bool(prepared and not manager.lock.locked()
        and not getattr(manager, '_manual_handoff_commit_unknown', False)
        and not (state.get('pendingApp') or {}).get('featureSelection')
        and (drain.get('phase') in {None, 'released'} or idle_wait(state))
        and not (drain.get('safeUpdate') and drain.get('phase') != 'released'))
    blockers = (manager.app_blockers() if blockers is None else blockers) if available else []
    workers = getattr(manager.service.runtime, 'workers', {})
    # A session.ready event binds this capability to its live runtime owner;
    # startup clears it. Finite native jobs and children belong to that same
    # root owner. Pause still revalidates their native boundary itself.
    can_suspend = bool(available and blockers and all(
        row.get('kind') in {'conversation', 'worker'}
        and workers.get(row.get('sessionId'), {}).get('executionSuspensionSupported') is True
        and workers.get(row.get('sessionId'), {}).get('runtimeOwnerId')
        for row in blockers))
    if can_suspend:
        # Reuse the session owner's index only for these current blockers, not
        # another full-history mapping on every update-status publication.
        from .participant_capabilities import capabilities_for
        from .update_blockers import _worker_working
        sessions = manager.service.projections.sessions(manager.service.state).by_id
        can_suspend = all(row.get('sessionId') in sessions
            and capabilities_for(sessions[row['sessionId']]).update_drain_pause
            and (row['kind'] != 'worker' or (
                sessions[row['sessionId']].get('status') == 'working'
                # Persistent children have no native continuation route. Do
                # not borrow the root's finite-work capability for them.
                and not any(worker.get('persistent') and (
                    _worker_working(worker) or worker.get('status') == 'idle')
                    for worker in sessions[row['sessionId']].get('workers', []))))
            for row in blockers)
    cancellation = cancel_target(manager)
    action_target = prepared if prepared is not None else (
        {key: cancellation[key] for key in ('hostInstanceId', 'revision', 'generation', 'attemptId')}
        if cancellation is not None else None)
    state['updateAction'] = {
        'target': action_target, 'impact': 'host-restart',
        'phase': 'waiting' if cancellation is not None or (idle_wait(state) and available) else
                 'ready' if available else
                 'applying' if manager.awaiting_restart() else 'unavailable',
        'canApply': bool(available and not blockers and not idle_wait(state)),
        'canWait': bool(available and blockers and not idle_wait(state)),
        'canSuspend': can_suspend, 'canCancelWait': cancellation is not None,
        'blockingWorkCount': len({row['sessionId'] for row in blockers if row.get('sessionId')})
            + sum(not row.get('sessionId') for row in blockers),
        'cancelTarget': cancellation,
        **({'requestId': drain['waitForIdle']['requestId']} if cancellation is not None or (idle_wait(state) and available) else {})}


WINDOWS_REFUSAL = 'Amplifier on Windows cannot interrupt work to restart. The update was not changed.'


def require(manager, args):
    if sys.platform == 'win32':
        # Windows activation refuses every forced restart (app_updates._activate),
        # and that refusal ends the automatic update with an error. Refuse here:
        # dispatch calls this before it records the request, and activation
        # calls it before its Windows check. The update state then stays as it is.
        raise RestartRejected(WINDOWS_REFUSAL)
    drain = manager.service.state['updates'].get('drain') or {}
    if drain.get('safeUpdate') and drain.get('phase') != 'released':
        raise RestartRejected('A safe update is already in progress.')
    expected = target(manager)
    if (not expected or args.get('confirm') is not True
            or any(args.get(key) != value for key, value in expected.items())):
        raise RestartRejected('The staged update or host changed. Review the current update and confirm again.')
    return expected
