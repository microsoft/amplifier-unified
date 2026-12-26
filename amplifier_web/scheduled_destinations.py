"""One fresh conversation per occurrence, with no automatic creation/input replay."""
import asyncio
import uuid

from .managed_chats import is_managed


def destination_session_id(run_id: str) -> str:
    """Deterministic conversation UUID reserved for one scheduled new_task occurrence."""
    return str(uuid.uuid5(uuid.NAMESPACE_URL, 'unified-scheduled-task:' + run_id))


def creation_guard(schedules, source, identity, destination, *, stage='conversation creation'):
    """Runs under the same app lock as shared session.create."""
    run = schedules.store.run(source, identity)
    record = schedules.store.get(source, run['scheduleId'])
    if not schedules.store.owns(schedules.clock()) or run['owner'] != schedules.store.owner:
        raise ValueError(f'The scheduler lease expired or changed owner before {stage}.')
    if run['phase'] != 'creating' or run.get('destinationSessionId') != destination:
        raise ValueError('This occurrence has no matching new-task reservation')
    if record['status'] != 'active' or record['revision'] != run['scheduleRevision']:
        raise ValueError('The schedule changed before conversation creation')
    reason = schedules.dependency_reason(schedules.app._session(source), None, record)
    if reason: raise ValueError(reason)


async def create_destination(schedules, current, run):
    app, sid, identity = schedules.app, current['sessionId'], run['destinationSessionId']
    config = current['newTaskConfiguration']
    location = {'location': {'kind': 'managed'}} if is_managed(config) else {'workspace': config['workspace']}
    raw_selection = config.get('selection')
    selection = {key: value for key, value in raw_selection.items() if value is not None} if isinstance(raw_selection, dict) else None
    rejected = False
    def guard():
        nonlocal rejected
        try:
            creation_guard(schedules, sid, run['id'], identity,
                           stage='task creation' if run.get('creationConfirmed') else 'conversation creation')
            if run.get('creationConfirmed'):
                destination = app._session(identity, hydrate=False)
                if (destination.get('interruptionRevision', 0) != run['destinationInterruptionRevision']
                        or destination.get('executionRevision', 0) != run['destinationExecutionRevision']
                        or destination.get('configurationBusy') or destination.get('fileAccessPending')):
                    raise ValueError('The destination changed or stopped before task creation.')
        except ValueError:
            rejected = True
            raise
    try:
        create_args = {
            'id': identity, 'select': False, 'title': current['newTaskTitle'],
            **location, 'bundle': config['bundle'],
            'agentCreated': True,
            'scheduledRun': {'sessionId': sid, 'runId': run['id']},
        }
        if selection:
            create_args['selection'] = selection
        await app.dispatch('session.create', create_args,
            origin='scheduler', command_id=run['id'] + ':create', include_state=False, admission_check=guard)
        async with app.lock:
            destination = app._session(identity)
            run = schedules.store.transition(sid, run['id'], ['creating'], 'creating', schedules.clock(),
                destinationInterruptionRevision=0, destinationExecutionRevision=0, creationConfirmed=True)
            schedules.changed()
        result = await app.dispatch('task.create', {'sessionId': identity, 'expectedRevision': 0,
            'objective': current['prompt'], 'maxTurns': current['newTaskMaxTurns']},
            origin='scheduler', command_id=run['id'] + ':task', include_state=False, admission_check=guard)
        task = result['result']['task']
        async with app.lock:
            run = schedules.store.transition(sid, run['id'], ['creating'], 'creating', schedules.clock(), taskId=task['id'], taskRevision=task['revision'])
            schedules.changed()
        return run, destination, task
    except BaseException as exc:
        # Creation or task configuration can have committed before a connection
        # failed. Save the reserved identity, never guess that a retry is safe.
        async with app.lock:
            pre_effect = rejected or getattr(exc, 'code', None) in (
                'scheduled_workspace_unavailable',
                'scheduled_precondition_failed',
            )
            phase = 'skipped' if pre_effect else 'unknown'
            detail = ('New-task preparation stopped before the next effect: ' if pre_effect else
                      'New-task preparation outcome requires inspection; no automatic retry: ') + str(exc)[:500]
            saved = schedules.store.transition(sid, run['id'], ['creating'], phase, schedules.clock(), detail=detail)
            schedules.store.review(sid, current['id'], detail, schedules.clock())
            schedules.decide_notification(app._session(sid), saved)
            schedules.changed()
        if isinstance(exc, asyncio.CancelledError): raise
        return None
