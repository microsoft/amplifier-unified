"""Thin caller of the agent's pause/release/resume boundary.

Steering remains open while waiting. Actual replacement holds new admission;
the agent owns its execution and this caller never recreates a turn.
"""
import copy
import json
import logging
import uuid
from contextlib import ExitStack


def _failure(operation, disposition, error):
    """Keep bounded internal cause facts; diagnostics grant no retry authority."""
    from .worker_diagnostics import command_failure_facts, runtime_failure_witness
    witness = runtime_failure_witness(error)
    logging.getLogger(__name__).warning('Agent maintenance %s failed (%s): %s',
        operation, disposition, json.dumps(witness if witness is not None else
            {'origin': 'local', **command_failure_facts(error)}, sort_keys=True))


class UpdateDeferred(Exception):
    """Raised only before transport admission, never after a partial write."""
    def __init__(self, attempt_id):
        super().__init__("Message saved while the app update finishes.")
        self.attempt_id = attempt_id


def held(service):
    """Pause leaves steering open; only actual replacement holds admission."""
    return (service.state.get('updates', {}).get('drain') or {}).get('phase') in {
        'draining', 'replacing', 'releasing'}


def new_work(action, args):
    """The updater's existing new-work categories, shared by both phases."""
    return (action in {'question.answer', 'conversation.send', 'conversation.retry', 'session.takeover',
        'worker.spawn', 'worker.steer', 'worker.message', 'call.start', 'feedback.submit', 'feedback.comment',
        'feedback.get', 'feedback.reconcile', 'feedback.update', 'feedback.close', 'feedback.reopen',
        'feedback.attachments.review', 'feedback.attachments.add', 'feedback.attachments.reconcile'}
        or action == 'session.naming' and args.get('regenerate') or action == 'session.naming.backfill'
        or action.startswith('smartTools.') and action not in {'smartTools.context', 'smartTools.readResult'})


def wait_admission(service, action, args, origin, caller=None, command_id=None):
    """Refuse a new request before effects, leaving existing work free to finish.

    Descendants of an executing native caller and already accepted callbacks
    remain under their existing admission owners. This is not replacement's
    broader transport fence, and it never puts a human message in a new queue.
    """
    from .safe_update import idle_wait
    if not idle_wait(service.state.get('updates', {})):
        return
    starts = new_work(action, args) or action in {
        'conversation.resume', 'message.edit', 'session.warm', 'session.handoff.start',
        'coordination.send', 'coordination.create', 'coordination.followup',
        'conversation.queue.sendNow', 'conversation.queue.resume', 'operations.submit',
        'kernels.create', 'kernels.execute', 'kernels.reset'} or (
            action == 'runtime.control' and args.get('operation') == 'tool.invoke')
    if not starts or action in {'question.answer', 'worker.steer'}:
        return
    if (action == 'conversation.send' and command_id and service.handoffs.execution(
            action, args, origin, command_id, caller, including_review=True) is not None):
        return  # This exact opening brief already belongs to a committed handoff.
    if action == 'operations.submit':
        from .errors import AppError
        try:
            if service.operations.requests.existing(args['sessionId'], action, args, origin) is not None:
                return  # The operation owner only observes an existing request.
        except ValueError as exc:
            raise AppError(str(exc), 409) from None
    if action == 'coordination.send' and args.get('mode') in {'notify', 'steer'}:
        return  # Existing peer authority still validates the anchored recipient.
    if origin not in {'ui', 'user', 'scheduler'} and caller:
        from .update_blockers import _conversation_working
        session = service._session(caller, hydrate=False)
        if _conversation_working(session, service.runtime):
            return  # Existing turn may still delegate, call a tool or finish.
    sid = args.get('sessionId') or service.state.get('selectedSessionId')
    if action == 'worker.message' and sid:
        workers = service._session(sid, hydrate=False).get('workers', [])
        if any(row.get('id') == args.get('id') and row.get('status') in {'running', 'starting'}
               for row in workers):
            return
    if action == 'conversation.send' and sid:
        from .queued_delivery import steering_now
        if steering_now(service._session(sid, hydrate=False), args):
            return
    if action == 'conversation.queue.sendNow' and sid:
        from .queued_delivery import active_generation
        if active_generation(service._session(sid, hydrate=False)):
            return  # The native admission owner still fences a new idle turn.
    from .errors import AppError
    raise AppError('Amplifier is waiting to update. Existing work can finish; cancel the update wait to start new work.',
                   409, code='update_waiting_for_idle')


def input_gate(service, sid=None, identity=None, *, new_turn=False):
    current = service.state.get('updates', {}).get('drain') or {}
    if (sid and identity and current.get('phase') == 'releasing'
            and current.get('releasingInput') == [sid, identity]):
        return
    if held(service):
        raise UpdateDeferred(service.state['updates']['drain']['attemptId'])
    if new_turn:
        from .safe_update import idle_wait
        if idle_wait(service.state.get('updates', {})):
            from .runtime import RuntimeStartupError
            raise RuntimeStartupError('Amplifier is waiting to update. Existing work can finish; '
                                      'cancel the update wait to start new work. Nothing was sent.')


def retains_worker(service, runtime, sid):
    current = service.state.get('updates', {}).get('drain') or {}
    row = current.get('workers', {}).get(sid) or {}
    worker = getattr(runtime, 'workers', {}).get(sid) or {}
    return bool(current.get('phase') == 'waiting' and row.get('epoch') and not row.get('ready')
                and worker.get('runtimeOwnerId') == row.get('owner'))


def bind(service, runtime):
    if runtime is None:
        return
    runtime.update_input_gate = lambda sid=None, identity=None, **kwargs: input_gate(service, sid, identity, **kwargs)
    def message_guard(sid, message):
        proof = message.get('updateAdmission')
        if proof and proof['interruptionRevision'] != service._session(sid).get('interruptionRevision', 0):
            from .runtime import RuntimeStartupError
            raise RuntimeStartupError('Stopped after this message was saved. Nothing was sent.')
    runtime.update_message_guard = message_guard
    if retention := getattr(runtime, 'retention', None):
        existing = retention.protected
        retention.protected = lambda sid: existing(sid) or retains_worker(service, runtime, sid)


def wait_receipt(service, sid, identity):
    saved = service.db.execute('SELECT receipt FROM commands WHERE id=?', (identity,)).fetchone()
    receipt = json.loads(saved[0]) if saved else {}
    if receipt.get('commandAction') != 'task.waitForUpdate' or receipt.get('arguments', {}).get('sessionId') != sid:
        return
    boundary = receipt.get('boundary') or {}
    source = boundary.get('continuationSourceRequestId')
    if source:
        request = service.collaboration.receipt(source)
        wait = request.get('subscription') or {}
        revision = wait.get('lastClaimedRevision', 0)
        receipt['continuation'] = {'status': wait.get('status', 'unknown')}
        if revision:
            identity = service.collaboration.continuation_identity(wait, revision)
            receipt['continuation'].update(inputId=identity,
                resultRef={'action': 'coordination.result', 'args': {'requestId': identity}})
    elif boundary.get('continuationRequestId'):
        identity = boundary['continuationRequestId']
        receipt['continuation'] = {'inputId': identity,
            'resultRef': {'action': 'coordination.result', 'args': {'requestId': identity}}}
    return {'status': 'recorded', 'receipt': receipt}


def save_wait(service, row, status):
    """Keep the owner's existing command receipt after the global drain advances."""
    if not row.get('explicit'):
        return
    record = wait_receipt(service, row['sessionId'], row['commandId'])
    if record:
        receipt = record['receipt']
        receipt.update(status=status, boundary=copy.deepcopy(row))
        service.collaboration.save(row['commandId'], receipt)


def pending_waiters(current):
    return current.get('workers', {}) if current.get('phase') == 'waiting' else {}


def _guard(service, current, row, *, resume=False):
    """Update identity only; execution/settings authority belongs to the agent."""
    from .errors import AppError
    session = service._session(row['sessionId'])
    worker = getattr(service.runtime, 'workers', {}).get(row['sessionId'])
    if (service.state['updates'].get('drain') is not current
            or current['workers'].get(row['sessionId']) is not row
            or current.get('phase') != ('releasing' if resume else 'waiting')
            or not resume and worker and worker.get('runtimeOwnerId') != row['owner']
            or session.get('interruptionRevision', 0) != row['interruptionRevision']
            or service.assignments.blocked(session)):
        raise AppError('This update pause was cancelled or its owner changed.', 409)
    if resume and current.get('result') == 'installed' and not verified_target(service.update_manager, current):
        raise AppError('The requested replacement is not confirmed.', 409)


async def _status(service, session):
    if session['id'] in getattr(service.runtime, 'workers', {}):
        return await service.runtime.control(session['id'], 'execution.status', {})
    return service.runtime.execution_status(session)


async def request_pause(manager, sid, *, command_id=None):
    service = manager.service
    async with service.lock:
        current = service.state['updates'].get('drain') or {}
        if current.get('phase') != 'waiting' or sid in current.get('workers', {}):
            return
        session = service._session(sid)
        worker = getattr(service.runtime, 'workers', {}).get(sid) or {}
        if not worker.get('runtimeOwnerId'):
            return
        epoch = str(uuid.uuid5(uuid.NAMESPACE_URL,
            f"update-pause:{current['attemptId']}:{sid}:{worker['runtimeOwnerId']}"))
        row = {'sessionId': sid, 'owner': worker['runtimeOwnerId'], 'epoch': epoch,
               'interruptionRevision': session.get('interruptionRevision', 0),
               'ready': False, 'waitingFor': ['agent-pause'], 'initializing': True}
        if command_id:
            row.update(commandId=command_id, explicit=True)
        current['workers'][sid] = row
        service._publish_changes(globals={'updates'})
    try:
        # Observation has no pause effect. Unsupported owners finish naturally.
        status = await _status(service, session)
        _guard(service, current, row)
        if not status.get('supported') or status.get('canPause') is False:
            row.update(ready=True, naturalFinish=True, waitingFor=[])
        else:
            row['pauseRequested'] = True
            async with service.lock:
                _guard(service, current, row)
                service._publish_changes(globals={'updates'})
            status = await service.runtime.control(sid, 'execution.pause',
                {'epoch': epoch, 'resumeAfterHandoff': True},
                guard=lambda: _guard(service, current, row))
            row['state'] = status.get('state')
    except Exception as error:
        _failure('execution.pause' if row.get('pauseRequested') else 'execution.status',
                 'outcome-unknown' if row.get('pauseRequested') else 'natural-finish', error)
        if row.get('pauseRequested'):
            # After admission inspect this epoch; never reissue Pause.
            row.update(unknown=True, waitingFor=['pause-outcome-unknown'],
                       pauseErrorType=type(error).__name__)
        else:
            # A failed read-only query has no pause effect. Actual work still
            # blocks replacement through ordinary readiness.
            row.update(ready=True, naturalFinish=True, waitingFor=[], capabilityUnavailable=True)
    finally:
        async with service.lock:
            row['initializing'] = False
            save_wait(service, row, 'unknown' if row.get('unknown') else 'waiting')
            service._publish_changes(globals={'updates'})
    manager.wakeup.set()


async def wait_for_update(service, args, command_id, *, origin, guard=None):
    """Translate the existing public action; never recreate a goal or input."""
    from .errors import AppError
    from .update_restart import target
    if not isinstance(command_id, str) or not command_id:
        raise AppError('An update wait requires a stable command ID.', 400)
    manager = service.update_manager
    async with service.lock:
        if guard:
            guard()
        saved = service.db.execute('SELECT receipt FROM commands WHERE id=?', (command_id,)).fetchone()
        if saved:
            receipt = json.loads(saved[0])
            if receipt.get('commandAction') != 'task.waitForUpdate' or receipt.get('arguments') != args:
                raise AppError('This command ID already has different contents.', 409)
            return {'accepted': True, 'result': receipt, 'duplicate': True}
        if not manager or target(manager) != args['target']:
            raise AppError('The staged update or host changed. Inspect its current target.', 409)
        session = service._session(args['sessionId'])
        task = session.get('task') or service.coordination.task(session['id'])
        worker = getattr(service.runtime, 'workers', {}).get(session['id']) or {}
        if origin not in {'ui', 'user'}:
            transport, _ = service.collaboration.active_binding(session)
            if transport.get('_runtimeOwnerId') != worker.get('runtimeOwnerId'):
                raise AppError('The requesting runtime owner changed.', 409)
        if (not task or task.get('status') != 'active' or task.get('revision') != args['expectedRevision']
                or args.get('expectedTaskId', task['id']) != task['id']
                or session.get('status') != 'working' or not worker.get('runtimeOwnerId')
                or session.get('configurationBusy') or service.assignments.blocked(session)):
            raise AppError('An exact active task and its running owner are required.', 409)
        current = service.state['updates'].get('drain') or {}
        expected = {key: args['target'][key] for key in ('attemptId', 'revision', 'generation')}
        if current.get('phase') not in {None, 'released', 'waiting'} or (
                current.get('phase') == 'waiting' and current['target'] != expected):
            raise AppError('Another update is still settling.', 409)
        if current.get('phase') != 'waiting':
            current = {'attemptId': expected['attemptId'], 'target': expected, 'phase': 'waiting',
                       'hostInstanceId': service.instance_id, 'workers': {}, 'messages': []}
            service.state['updates']['drain'] = current
        if session['id'] in current['workers']:
            raise AppError('This owner already has a saved update wait.', 409)
        receipt = {'commandAction': 'task.waitForUpdate', 'requestId': command_id,
                   'origin': origin, 'arguments': copy.deepcopy(args), 'status': 'waiting',
                   'readRef': {'action': 'task.receipt', 'args': {'sessionId': session['id'], 'commandId': command_id}}}
        service.collaboration.insert(command_id, command_id, receipt)
        service._publish_changes(globals={'updates'})
    await request_pause(manager, session['id'], command_id=command_id)
    return {'accepted': True, 'result': wait_receipt(service, session['id'], command_id)['receipt']}


async def _close_legacy_wait(service, row):
    """End an old hook or prove its writer absent; never recreate its input."""
    worker = getattr(service.runtime, 'workers', {}).get(row['sessionId']) or {}
    if worker.get('runtimeOwnerId') != row.get('owner'):
        boundary = getattr(service.runtime, 'stopped_boundary', None)
        if not callable(boundary):
            return False
        # A restarted host cannot ask an ended process to remove its hook.
        # Use the existing native writer boundary, including its preparation
        # and ownership checks, and commit withdrawal while that lease is held.
        async with service.lock:
            with ExitStack() as held:
                try:
                    held.enter_context(boundary(service._session(row['sessionId'])))
                except (OSError, ValueError, RuntimeError):
                    return False
                row.update(ready=True, waitingFor=[],
                           suppressed='The earlier update wait ended; no input was replayed.')
                save_wait(service, row, 'withdrawn')
                service._publish_changes(globals={'updates'})
        return True
    result = await service.runtime.handoff_boundary(row['sessionId'], row['boundaryId'], cancel=True)
    if result.get('cancelled') is not True:
        return False
    row.update(ready=True, waitingFor=[], suppressed='The earlier update wait ended; no input was replayed.')
    save_wait(service, row, 'withdrawn')
    return True


async def observe_waiters(manager):
    service = manager.service
    state = service.state['updates']
    current = state.get('drain') or {}
    if current.get('phase') != 'waiting' or any(state.get(k) for k in ('pendingRestart', 'pendingReplacement')):
        return
    original_host = current.get('hostInstanceId') == service.instance_id
    for sid, row in list(current['workers'].items()):
        if service.state['updates'].get('drain') is not current:
            return
        if row.get('ready') and (original_host or not row.get('naturalFinish')):
            continue
        if not original_host and row.get('naturalFinish'):
            # A new host rechecks natural settlement; a saved display fact
            # cannot prove that no native continuation remains now.
            row.update(ready=False, quiescent=False)
        if row.get('initializing'):
            if current.get('hostInstanceId') == service.instance_id:
                continue
            row.update(initializing=False, unknown=True)
        session = service._session(sid)
        if row.get('epoch'):
            worker = getattr(service.runtime, 'workers', {}).get(sid)
            cancelled = session.get('interruptionRevision', 0) != row['interruptionRevision']
            status = ({'state': 'cancelled'} if cancelled
                      else await _status(service, session))
            if service.state['updates'].get('drain') is not current or current['workers'].get(sid) is not row:
                return
            if worker is not getattr(service.runtime, 'workers', {}).get(sid):
                continue
            same_owner = not worker or worker.get('runtimeOwnerId') == row['owner']
            if status.get('quiescent') is True and not status.get('epoch'):
                # Current native quiescence settles the need for a handoff,
                # not the earlier request's unknown historical outcome.
                row.update(ready=True, naturalFinish=True, quiescent=True,
                           state=status.get('state'), waitingFor=[])
            elif (same_owner or cancelled) and status.get('state') in {'cancelled', 'completed'}:
                row.update(ready=True, state=status.get('state'), waitingFor=[], resumeRequested=True)
            elif same_owner and status.get('epoch') == row['epoch'] and status.get('state') == 'paused':
                if not status.get('released'):
                    status = await service.runtime.control(sid, 'execution.release', {'epoch': row['epoch']},
                        guard=lambda: _guard(service, current, row))
                _guard(service, current, row)
                if status.get('released') is True:
                    row.update(ready=True, state='paused', unknown=False, waitingFor=[])
            else:
                row['state'] = status.get('state')
        elif not row.get('suppressed'):
            await _close_legacy_wait(service, row)
        async with service.lock:
            save_wait(service, row, 'paused' if row.get('state') == 'paused' and row.get('ready') else 'waiting')
            service._publish_changes(globals={'updates'})
    async with service.lock:
        if state.get('drain') is not current or any(state.get(k) for k in ('pendingRestart', 'pendingReplacement')):
            return
        pending = state.get('pendingApp') or {}
        no_continuation = all(row.get('ready') and row.get('quiescent') and row.get('naturalFinish')
                              for row in current['workers'].values())
        from .app_updates import version_tuple
        running_version = version_tuple(manager.running_identity.get('version'))
        pending_version = version_tuple(pending.get('latest') or pending.get('version'))
        superseded = (not original_host and no_continuation and not pending.get('featureSelection')
                      and all(pending.get(k) == v for k, v in current['target'].items())
                      and running_version and pending_version and running_version > pending_version)
        changed = current.get('restartRefused') or any(pending.get(k) != v for k, v in current['target'].items())
        # Only the original host may resume on a pre-effect withdrawal. A new
        # host may end an obsolete wait with fresh proof that nothing can resume.
        if not ((changed or superseded) and (original_host or no_continuation and not manager.lock.locked())
                and all(row.get('ready') for row in current['workers'].values())):
            return
        if superseded:
            # A normal manual upgrade may have replaced the bootstrap.
            # Keep the old candidate files/diagnostics, never downgrade to it.
            state['pendingApp'] = None
            if state.get('phase') == 'app-staged':
                state.update(phase='idle', detail='The running application is newer than the prepared update.')
        current.update(phase='releasing', result='withdrawn')
        service._publish_changes(globals={'updates'})
    await finish(manager, 'withdrawn')



def hold_message(service, session, message):
    """Called under the host lock, before this input's first transport attempt."""
    drain = service.state['updates']['drain']
    identity = message['inputId']
    key = [session['id'], identity]
    if key not in drain['messages']:
        drain['messages'].append(key)
    message.pop('steering', None)  # Only ordinary allow-next-turn messages enter.
    message['updateAdmission'] = {'interruptionRevision': session.get('interruptionRevision', 0)}
    message['delivery'] = {'status': 'queued_for_update', 'attemptId': drain['attemptId'],
                           'interruptionRevision': session.get('interruptionRevision', 0)}
    # A preceding dispatch may have published a not-yet-admitted turn before
    # the drain began. It is not native work and must not block its own update.
    turn = next((row for row in session.get('execution', {}).get('turns', []) if row['id'] == identity), None)
    if turn and not any(node.get('turnId') == identity for node in session['execution'].get('nodes', [])):
        turn['phase'] = 'queued'
    active = session.get('collaborationGeneration') or {}
    if not active.get('id') or active.get('terminal'):
        session['status'] = 'idle'
    receipt = service.db.execute('SELECT receipt FROM commands WHERE id=?', (identity,)).fetchone()
    if receipt:
        value = json.loads(receipt[0]); value['delivery'] = 'queued_for_update'
        service.db.execute('UPDATE commands SET receipt=? WHERE id=?', (json.dumps(value), identity))


async def prepare(manager, release):
    service = manager.service
    operations = getattr(service, 'operations', None)
    if operations is not None:
        async with service.lock:
            operations.reconcile_app_dependencies()
    prior = service.state['updates'].get('drain') or {}
    if prior.get('phase') == 'draining':
        await finish(manager, 'withdrawn')
        return False
    if prior.get('phase') == 'waiting':
        await observe_waiters(manager)
        if prior.get('phase') != 'waiting' or any(not row.get('ready') for row in prior['workers'].values()):
            return False
        return all(release.get(k) == v for k, v in prior['target'].items()) and not manager.app_busy()
    return not held(service) and not manager.app_busy()


def begin_replacement(manager, release):
    """Close admission at the actual process handoff, under its final lock."""
    service = manager.service
    identity = manager.diagnostics.state['attemptId']
    prior = service.state['updates'].get('drain') or {}
    if prior.get('phase') == 'waiting':
        if prior['target'] != {k: release.get(k) for k in ('attemptId', 'generation', 'revision')} or identity != prior['attemptId']:
            raise ValueError('The prepared update changed before replacement.')
        if any(not row.get('ready') for row in prior['workers'].values()):
            raise ValueError('An agent has not confirmed its update pause.')
        prior['phase'] = 'replacing'
        return
    service.state['updates']['drain'] = {
        'attemptId': identity, 'target': {'attemptId': identity, 'revision': release['revision'],
        'generation': release.get('generation')}, 'phase': 'replacing',
        'hostInstanceId': service.instance_id, 'workers': {}, 'messages': []}



def hold_for_restart(service, identity, target):
    """Close admission for a launcher restart, preserving its saved inputs."""
    prior = service.state['updates'].get('drain') or {}
    service.state['updates']['drain'] = {
        'attemptId': identity, 'launcher': identity, 'target': target,
        'phase': 'replacing', 'hostInstanceId': service.instance_id,
        'workers': pending_waiters(prior),
        'messages': prior.get('messages', []) if (
            prior.get('launcher') == identity and prior.get('phase') == 'replacing') else []}


def latest_input(session, excluding_request=None, *, service=None):
    # The existing bounded message view is enough: a new saved input appears
    # before native generation events. Ignore only positively unsent inputs
    # and this update's own deterministic retained-outcome message.
    for message in reversed(session.get('messages', [])):
        if (message.get('role') != 'user' or not message.get('inputId')
                or message.get('delivery', {}).get('status') in {'failed', 'held', 'queued_for_update'}
                or excluding_request and (message.get('peerEnvelope') or {}).get('replyToRequestId') == excluding_request):
            continue
        if service and message.get('peerEnvelope'):
            saved = service.db.execute('SELECT receipt FROM commands WHERE id=?', (message['inputId'],)).fetchone()
            if saved and json.loads(saved[0]).get('delivery') in {'queued', 'notified', 'suppressed', 'expired', 'not_sent'}:
                continue  # A saved, unsubmitted peer report cannot undo the owner's yield.
        return message['inputId']


def owner_waiting(service, sid):
    # New steering reaches the paused agent. Old waits retain their exclusion
    # until their original hook acknowledges withdrawal.
    current = service.state.get('updates', {}).get('drain') or {}
    row = current.get('workers', {}).get(sid) or {}
    return bool(row.get('explicit') and not row.get('epoch') and not row.get('suppressed')
                and current.get('phase') in {'waiting', 'draining'})


def continuation_guard(service, request, *, authority_only=False):
    return 'This earlier update continuation is retained for inspection. No new turn was sent.'


def verified_target(manager, drain):
    state = manager.service.state['updates']
    result = state.get('applicationResult') or {}
    return (result.get('phase') == 'restart-ack'
        and all(result.get(key) == drain.get('target', {}).get(key) for key in ('attemptId', 'revision'))
        and manager.running_identity.get('revision') == result.get('revision')
        and manager.running_identity.get('version') == result.get('version')
        and manager.service.instance_id != drain.get('hostInstanceId')
        and not any(state.get(key) for key in ('pendingApp', 'pendingRestart', 'pendingReplacement')))


async def finish(manager, reason):
    """Resume exact saved executions, then release never-dispatched inputs."""
    service = manager.service
    drain = service.state['updates'].get('drain')
    if (not drain or drain.get('phase') not in {'draining', 'replacing', 'releasing'}
            or getattr(manager, '_releasing_update_inputs', False)):
        return
    if reason == 'installed':
        result = service.state['updates'].get('applicationResult') or {}
        if any(result.get(k) != drain.get('target', {}).get(k) for k in ('attemptId', 'revision')):
            return
        if any(row.get('epoch') for row in drain['workers'].values()) and not verified_target(manager, drain):
            return
    else:
        from .updates import work_paused
        if work_paused(service.state) or (drain.get('safeUpdate') and not (
                drain.get('phase') == 'releasing' and drain.get('result') == 'withdrawn')):
            return
    manager._releasing_update_inputs = True
    try:
        for row in drain['workers'].values():
            if not row.get('epoch') and not row.get('suppressed'):
                if not await _close_legacy_wait(service, row):
                    return
        async with service.lock:
            drain.update(phase='releasing', result=reason)
            service._publish_changes(globals={'updates'})
        for sid, row in drain['workers'].items():
            if not row.get('epoch') or row.get('resumeRequested') or row.get('naturalFinish'):
                continue
            async with service.lock:
                # The instance consumes the plan before dispatch. This owner
                # also records its one call before awaiting a potentially lost reply.
                row['resumeRequested'] = True
                service._publish_changes(globals={'updates'})
            try:
                _guard(service, drain, row, resume=True)
                result = await service.runtime.resume_planned(service._session(sid), service.on_runtime_event,
                    row['epoch'], guard=lambda: _guard(service, drain, row, resume=True))
                row['resumeResult'] = result
                save_wait(service, row, 'resumed' if result.get('resumed') else result.get('state', 'observed'))
            except Exception as error:
                _failure('resume_planned', 'outcome-unknown', error)
                row['resumeResult'] = {'state': 'unconfirmed'}
                save_wait(service, row, 'unconfirmed')
            async with service.lock:
                service._publish_changes(globals={'updates'})
        from .message_delivery import find_message
        from .execution import ensure_turn
        from .external_conversation import is_shared
        for sid, identity in drain['messages']:
            async with service.lock:
                session = service._session(sid)
                message = find_message(session, identity)
                if not message or message.get('delivery', {}).get('status') != 'queued_for_update':
                    continue
                if (message['delivery'].get('interruptionRevision') != session.get('interruptionRevision', 0)
                        or service.assignments.blocked(session)):
                    service._delivery(session, identity, 'held')
                    message['delivery']['reason'] = 'Stopped after this message was saved. Nothing was sent.'
                    service._publish_changes(sessions={sid})
                    continue
                # Claim only this first admission before the await. A crash
                # leaves this input uncertain and the remaining inputs queued.
                drain['releasingInput'] = [sid, identity]
                service._delivery(session, identity, 'sending')
                if not is_shared(session):
                    session['status'] = 'working'
                    if session.get('externalAgent'):
                        ensure_turn(session, identity, message['text'])
                service._publish_changes(sessions={sid}, globals={'updates'})
                captured = ({'id': sid, 'externalAgent': {'participation': 'shared'},
                             'interruptionRevision': session.get('interruptionRevision', 0)}
                            if is_shared(session) else copy.deepcopy(session))
            try:
                await service._send(captured, message['text'], identity, preserve_draft=True)
            except Exception:
                # _send records its exact failure/unknown disposition. Never
                # retry that input or prevent other saved messages from settling.
                pass
        async with service.lock:
            drain.pop('releasingInput', None)
            drain['phase'] = 'released'
            service._publish_changes(globals={'updates'})
        service._task(service.external_conversations.resume_pending())
        targets = service.db.execute("""SELECT DISTINCT json_extract(receipt,'$.target.sessionId') FROM commands
            WHERE json_extract(receipt,'$.commandAction')='coordination.send'
            AND json_extract(receipt,'$.delivery')='queued'""").fetchall()
        for (sid,) in targets:
            service._task(service.collaboration.drain(sid))
    finally:
        manager._releasing_update_inputs = False


async def defer_send(service, sid, identity, preserve_draft=False):
    from .message_delivery import find_message
    async with service.lock:
        session = service._session(sid)
        message = find_message(session, identity)
        if held(service):
            # Adopt the currently owning attempt only while its gate is active.
            # The earlier exception proves no transport attempt has occurred.
            hold_message(service, session, message)
            service._clear_sent_draft(session, message, message['text'], preserve_draft)
            service._publish_changes(sessions={sid}, globals={'updates'})
            return {'accepted': True, 'inputId': identity, 'delivery': 'queued_for_update'}
        # The gate released while we awaited the commit lock. Continue that
        # same first admission; never append to an already released drain.
        captured = copy.deepcopy(session)
    return await service._send(captured, message['text'], identity, preserve_draft=preserve_draft)
