"""The update safety gate and its user-visible reasons share one source."""

import hashlib
import time

from .execution_working_set import current as current_execution
from .session_navigation import is_top_level


def app_replacement_wait(state):
    """Select the existing visible gate, without granting replacement admission."""
    return bool(state.get('pendingApp') or (
        state.get('application', {}).get('waitingForSettlement')
        and not any(state.get(key) for key in ('pendingRelease', 'pendingRollback', 'pendingSmartTools'))))


def _hold(reason, label, scope='session', *, quiescent=False):
    return {'quiescent': quiescent, 'reasonCode': reason, 'label': label, 'scope': scope}


def _hold_binding(session):
    """Small in-memory binding across validation awaits, never recovery proof.

    App replacement does not consume the operation's outcome. Do not read its
    request, payload, saved plan, native receipts or history here.
    """
    pending = session.get('pendingConfiguration') or {}
    return {
        'operationId': pending.get('operationId'), 'revision': pending.get('revision'),
        'fence': session.get('configurationOperationFence'),
        'refresh': {key: session.get('configurationRefresh', {}).get(key) for key in ('phase', 'revision')},
        'nativeSessionId': session.get('runtimeSessionId') or session.get('nativeIdentity') or session['id'],
        **{key: session.get(key) for key in (
            'workspace', 'workingDirectory', 'executionRevision', 'interruptionRevision',
            'configurationPendingRevision')},
    }


def operation_holds(service):
    """Capture held owners, not a second account of their historical effects."""
    holds = {row['id']: _hold_binding(row) for row in service.state.get('sessions', [])
             if _configuration_owner(row)}
    operations = getattr(service, 'operations', None)
    if operations is not None:
        for sid, revisions in operations.app_dependency_holds().items():
            holds.setdefault(sid, _hold_binding(service._session(sid, hydrate=False)))
            holds[sid]['endedOperations'] = revisions
    return holds


def _configuration_owner(session):
    """Saved adoption and unresolved operations need writer exclusion, not recovery."""
    return bool(session.get('configurationBusy') or session.get('configurationPending')
        or session.get('configurationOperationFence')
        or session.get('pendingConfiguration', {}).get('phase') in {'queued', 'applying', 'error'})


def retain_operation_holds(service, expected, stack):
    """Under final activation lock, keep absent native writers absent until handoff."""
    if operation_holds(service) != expected:
        raise ValueError('The held configuration changed during activation.')
    held = set()
    for sid, binding in expected.items():
        session = service._session(sid, hydrate=False)
        natives = {binding['nativeSessionId']}
        natives.update(row['runtimeSessionId'] for row in binding.get('endedOperations', {}).values())
        for native in sorted(natives):
            key = (session['workspace'], native)
            if key not in held:
                stack.enter_context(service.runtime.stopped_boundary({**session, 'runtimeSessionId': native}))
                held.add(key)
    # No yield occurred: the service lock still owns these same bindings.


def _configuration_activity(service, runtime_observation):
    """Observe actual configuration work once per assessment, without disk IO."""
    runtime = getattr(service, 'runtime', None)
    management = getattr(service, 'management', None)
    tasks = getattr(management, 'pending_config_tasks', None)
    lock = getattr(management, 'lock', None)
    if not isinstance(tasks, dict):
        return _hold('management-tasks-unavailable', 'Update cannot verify configuration task activity', 'global')
    if not callable(getattr(lock, 'locked', None)):
        return _hold('management-lock-unavailable', 'Update cannot observe the configuration management lock', 'global')
    if lock.locked():
        return _hold('management-lock-held', 'Update waits for global configuration management to settle', 'global')
    if any(task.done() is not True for task in tasks.values()):
        return _hold('configuration-task-pending', 'Conversation configuration task has not settled', 'global')
    if (runtime_observation == 'unavailable' or not isinstance(getattr(runtime, 'workers', None), dict)
            or not isinstance(getattr(runtime, '_preparations', None), dict)
            or not callable(getattr(runtime, 'stopped_boundary', None))):
        return _hold('runtime-observer-unavailable', 'Update cannot verify global runtime activity', 'global')
    if runtime_observation == 'pending' or runtime._preparations:
        return _hold('runtime-operations-pending', 'Update waits for global runtime activity to settle', 'global')


def configuration_work(session, runtime=None):
    """Saved recovery is not work; report the conversation's actual activity.

    Setup uses the same row checks, then its stopped-service/native-lease
    boundary. The running updater additionally observes its task owners below.
    """
    if session.get('status') not in {'idle', 'stopped', 'interrupted', 'error', 'paused'}:
        return _hold('session-not-quiescent', 'Conversation has not reached a quiescent state')
    if session.get('status') == 'paused' and _conversation_working(session, runtime):
        return _hold('paused-execution-pending', 'Paused conversation has not released its runtime')
    if any(row.get('phase') == 'pending' for row in session.get('worktreeHandoffs', [])):
        return _hold('checkout-handoff-pending', 'Checkout handoff has not settled')
    if any(turn.get('phase') == 'running' for turn in current_execution(session).get('turns', [])):
        return _hold('running-turn', 'Conversation has a running turn')
    for worker in session.get('workers', []):
        if worker.get('status') in {'queued', 'starting', 'running', 'working', 'stopping'}:
            return _hold('active-worker', 'Conversation has active or queued background work')
        if worker.get('persistent') and worker.get('status') == 'idle':
            return _hold('persistent-worker', 'Conversation has an open persistent background worker')


def _settings_hold(service, session, *, activity=None):
    """Recovery is local to the conversation; only actual work holds an update."""
    work = configuration_work(session, service.runtime)
    if work:
        return work
    if activity:
        return activity
    if session['id'] in service.runtime.workers:
        return _hold('mounted-worker', 'Conversation runtime has not settled')
    return _hold('idle-configuration-hold',
                 'Configuration recovery remains held; no configuration work is executing', quiescent=True)


def _conversation_working(session, runtime=None):
    from .message_delivery import sending_input
    if session.get('status') == 'paused':
        # Display state alone never proves process release. Inspect only this
        # exact paused owner; ordinary status/publication performs no such read.
        if (session['id'] in getattr(runtime, 'workers', {})
                or session['id'] in getattr(runtime, '_preparations', {})):
            return True
        inspect = getattr(runtime, 'execution_status', None)
        if not callable(inspect):
            return True
        try:
            status = inspect(session)
        except (ValueError, OSError, RuntimeError):
            return True
        marker = session.get('executionSuspension') or {}
        return not (status.get('supported') is True and status.get('state') == 'paused'
                    and status.get('released') is True and status.get('epoch') == marker.get('epoch'))
    return session.get('status') in {'working', 'starting', 'stopping', 'pausing', 'resuming'} or (session.get('status') == 'ready' and
        (sending_input(session) or
         any(turn.get('phase') == 'running' for turn in current_execution(session).get('turns', []))))


def _worker_working(worker):
    return worker.get('status') in {'starting', 'running', 'stopping', 'queued', 'pausing', 'resuming'}


def working_sessions(service):
    """Count conversations whose own or background work is running, queued or finishing.

    The same two predicates as the update gate, and the same reads:
    current execution and resident input are read only when status is `ready`.
    The owner's uninstall asks this before a normal stop would interrupt work.
    """
    return sum(_conversation_working(row, getattr(service, 'runtime', None)) or any(_worker_working(worker) for worker in row.get('workers', []))
               for row in service.state.get('sessions', []))


def assess(service, *, session_id=None, app_replacement=False):
    """One synchronous gate evaluation; diagnostic detail never grants recovery."""
    state = service.state
    observed_at = time.time()
    revision = state.get('revision')
    result = []
    holds = []
    hold_count = 0
    hold_reasons = {}
    selected_hold = None
    sessions = {row['id']: row for row in state.get('sessions', [])}

    def add(kind, label, sid=None, **detail):
        session = sessions.get(sid, {})
        target = sid if is_top_level(session) else session.get('parentId') or sid
        parent = sessions.get(target, session)
        row = {'kind': kind, 'label': label, **detail}
        if target:
            row.update(sessionId=target, title=parent.get('title') or 'Open conversation')
        if row not in result:
            result.append(row)

    schedules = getattr(service, 'schedules', None)
    if schedules:
        for (sid,) in schedules.store.db.execute(
                "SELECT DISTINCT session_id FROM schedule_runs WHERE phase IN ('claimed','creating','submitting')"):
            add('schedule', 'An already claimed scheduled occurrence is finishing admission', sid)
    drain = state.get('updates', {}).get('drain') or {}
    if drain.get('phase') in {'waiting', 'draining'}:
        for sid, row in drain.get('workers', {}).items():
            if not row.get('ready') and not row.get('suppressed'):
                add('update-boundary', 'Finishing existing work before the app update', sid,
                    waitingFor=row.get('waitingFor', ['native-boundary']))
    if state.get('voicePreviewBusy'):
        add('voice', 'Voice preview is playing')
    runtime = getattr(service, 'runtime', None)
    pending = getattr(runtime, 'has_pending_operations', None)
    runtime_observation = 'unavailable'
    try:
        runtime_active = pending() if callable(pending) else None
    except (OSError, ValueError, TypeError, AttributeError, RuntimeError):
        runtime_active = None
    if type(runtime_active) is bool:
        runtime_observation = 'pending' if runtime_active else 'clear'
    elif callable(pending):
        add('runtime', 'Update cannot verify global runtime activity',
            reasonCode='runtime-observer-unavailable', scope='global')
    if runtime_active:
        identify = getattr(runtime, 'pending_session_ids', None)
        ids = identify() if identify else []
        for sid in ids:
            add('runtime', 'Preparing or finishing conversation work', sid)
        if not ids:
            add('runtime', 'Preparing or finishing background runtime work')
    operation_owner = getattr(service, 'operations', None)
    if operation_owner is not None:
        for sid in sorted(operation_owner.active_session_ids(app_replacement=app_replacement)):
            add('operation', 'Background command or computation has not finished', sid)
    activity = _configuration_activity(service, runtime_observation) if any(
        _configuration_owner(row) for row in sessions.values()) else None
    operations = [op for op in state.get('smartTools', {}).get('operations', []) if op.get('status') in {'queued', 'running'}]
    if operations or any(not task.done() for task in getattr(service, 'smart_tool_tasks', ())):
        add('smart-tools', 'A Smart Tool operation is still running')
    for key in ('requests', 'followups'):
        if any(row.get('status') in {'queued', 'sending'} for row in state.get('feedback', {}).get(key, [])):
            add('feedback', 'Feedback delivery is in progress')
    if state.get('voice', {}).get('status') not in {None, 'disconnected', 'idle', 'ended', 'error'}:
        add('voice', 'A voice call is active', state['voice'].get('sessionId'))
    for session in sessions.values():
        sid = session['id']
        if _configuration_owner(session):
            unknown = any(row.get('phase') == 'unknown' for row in session.get('worktreeHandoffs', []))
            if unknown:
                hold = _hold('checkout-handoff-unknown', 'Checkout handoff needs inspection; restarting will not resolve it')
                add('checkout-handoff', 'Checkout handoff needs inspection; restarting will not resolve it', sid)
            else:
                hold = _settings_hold(service, session, activity=activity)
                # The sampled runtime already has its public reason. Keep this
                # configuration observation below without another warning/count.
                if not hold['quiescent'] and not (
                        runtime_observation == 'pending' and hold['scope'] == 'global'
                        and hold['reasonCode'] == 'runtime-operations-pending'):
                    add('configuration', hold['label'], sid if hold['scope'] == 'session' else None,
                        reasonCode=hold['reasonCode'], scope=hold['scope'])
            hold_count += 1
            if sid == session_id:
                selected_hold = hold
            code = hold['reasonCode']
            hold_reasons[code] = hold_reasons.get(code, 0) + 1
            if len(holds) < 100:
                # Support reports never include chat names, IDs, paths or values.
                holds.append({'sessionRef': hashlib.sha256(sid.encode()).hexdigest()[:16],
                              **{key: hold[key] for key in ('quiescent', 'reasonCode', 'scope')}})
        if _conversation_working(session, runtime):
            add('conversation', 'Conversation work is running or finishing', sid)
        for worker in session.get('workers', []):
            if _worker_working(worker):
                add('worker', 'Background worker work is running or queued', sid)
            elif worker.get('persistent') and worker.get('status') == 'idle':
                add('worker', 'A persistent background worker is still open', sid)
    observation = {'schemaVersion': 1, 'observedAt': observed_at, 'basis': 'first-failing-predicate',
                   'initialRuntimeObservation': runtime_observation,
                   'blocked': bool(result), 'configurationHolds': holds,
                   'configurationHoldCount': hold_count, 'configurationReasonCounts': hold_reasons,
                   'omittedConfigurationHolds': hold_count - len(holds)}
    if type(revision) is int and 0 <= revision < 10**15:
        observation['stateRevision'] = revision
    return {'blockers': result, 'observation': observation, 'selectedHold': selected_hold}


def blockers(service, *, app_replacement=False):
    return assess(service, app_replacement=app_replacement)['blockers']
