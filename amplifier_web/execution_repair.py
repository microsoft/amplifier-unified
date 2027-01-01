"""Explicit stopped-host repair of a saved native pause's presentation only."""
from contextlib import ExitStack, closing, contextmanager
import copy
import os
from pathlib import Path
import sqlite3


@contextmanager
def _released(home, session, locations):
    from .consumer_adoption import _retained_store
    from . import execution_suspension as suspension

    seen, records, owners = set(), {}, []
    with ExitStack() as held:
        def acquire(row, parent=None, reference=None):
            from .conversation_participants import native_execution_id
            identity = native_execution_id(row) or row['id']
            if identity in seen:
                raise ValueError('Saved child ownership contains a cycle; the pause was kept.')
            seen.add(identity)
            owner = _retained_store(row, locations).acquire(app='amplifier-unified-pause-repair')
            held.callback(owner.release)
            owners.append(owner)
            owner.check()
            record = suspension.read(home, identity)
            if not record or record['state'] != 'paused':
                raise ValueError('This execution has no released saved pause to reconcile.')
            if parent is not None:
                suspension._check_child_binding(parent, reference, record)
            records[identity] = record
            for child in suspension.child_references(record):
                workspace = suspension.child_workspace(child)
                acquire({'id': child['sessionId'], 'workspace': str(workspace)}, record, child)

        acquire(session)

        def check():
            for owner in owners:
                owner.check()
            if any(suspension.read(home, identity) != record for identity, record in records.items()):
                raise ValueError('The saved pause changed; no projection was reconciled.')

        check()
        yield check


def _save(home, db, state, session):
    """Use the same view, record and directory owners as an ordinary scoped save."""
    from . import session_projection, state_records
    from .history_directory import HistoryDirectory
    undo = []
    try:
        state['revision'] += 1
        result = session_projection.persist(home, state, {}, db=db, undo=undo,
                                            pending_execution={})
        references = {row['id']: row for row in result['sessions']}
        state_records.save(db, state, references, {session['id']})
        HistoryDirectory(None, db=db, snapshot=True).sync([session], state)
        db.commit()
    except BaseException:
        db.rollback()
        from .presentation_files import atomic_write, remove
        for path, original in reversed(undo):
            if original is None:
                remove(path, missing_ok=True)
            else:
                atomic_write(path, original)
        raise


def repair_paused(home, identity):
    """Reconcile one POSIX consumer chat; never activate, resume or rewrite work."""
    from . import consumer_installation, installation_health, session_projection, state_records
    from .consumer_adoption import _database, _directory
    from .consumer_ownership import inspect
    from .execution import restore_suspension
    from .history_directory import ready
    from .reset import repair_lock
    from .session_files import validate_id
    from .cold_display import saved

    if os.name != 'posix':
        raise ValueError('Saved-pause repair currently supports installed Linux, WSL and macOS hosts.')
    validate_id(identity)
    home = _directory(Path(home))
    if installation_health.service_state(home) != 'stopped':
        raise ValueError('Stop this installation through its normal service owner before repairing a saved pause.')
    with repair_lock(home), ExitStack() as held:
        installed = consumer_installation.record(home)
        locations = consumer_installation.paths(Path(installed['root']), installed)
        _, ownership = inspect(locations['ownership'])
        if ownership['state'] != 'present':
            raise ValueError('The original native ownership folder is missing; the pause was kept.')
        # Both saved view readers and writers use this installation's shared
        # home, not the one belonging to the runtime supplying the repair code.
        previous = os.environ.get('AMPLIFIER_HOME')
        if previous is None:
            held.callback(os.environ.pop, 'AMPLIFIER_HOME', None)
        else:
            held.callback(os.environ.__setitem__, 'AMPLIFIER_HOME', previous)
        os.environ['AMPLIFIER_HOME'] = str(locations['shared'])
        # Validate the existing private database before opening its normal writer.
        with closing(_database(home)):
            pass
        db = held.enter_context(closing(sqlite3.connect((home / 'app.sqlite3').as_uri() + '?mode=rw', uri=True)))
        db.execute('BEGIN IMMEDIATE')
        if not ready(db):
            raise ValueError('This saved-state layout needs its normal host migration before pause repair.')
        state = state_records.load_working(db, [identity])
        state['sessions'] = [row for row in state['sessions'] if row['id'] == identity]
        if len(state['sessions']) != 1:
            raise ValueError('Choose the exact saved conversation to repair.')
        session_projection.hydrate(home, state, db)
        session = state['sessions'][0]
        from .participant_capabilities import capabilities_for
        if not capabilities_for(session).native_runtime or session.get('historyManaged'):
            raise ValueError('This conversation does not have a local native pause projection.')
        with _released(home, session, locations) as check:
            before_workers = [row.get('status') if isinstance(row, dict) else None
                              for row in session.get('workers', [])]
            original = copy.deepcopy(saved(session))
            if not restore_suspension(session, home):
                raise ValueError('The saved pause does not match this conversation; nothing was changed.')
            from .conversation_participants import is_mixed_conversation, mixed_room_status
            if is_mixed_conversation(session):
                # Repair runs strictly on a stopped host (no live external turns/dispatch).
                session['status'] = mixed_room_status(session, external_active=False, external_pending=False)
            changed = saved(session) != original
            count = sum(before != (row.get('status') if isinstance(row, dict) else None)
                        for before, row in zip(before_workers, session.get('workers', [])))
            check()
            if (inspect(locations['ownership'])[1] != ownership
                    or installation_health.service_state(home) != 'stopped'):
                raise ValueError('The stopped installation owner changed; nothing was reconciled.')
            if changed:
                _save(home, db, state, session)
            else:
                db.rollback()
    return {'ok': True, 'sessionId': identity, 'changed': changed,
            'workersReconciled': count, 'serviceStopped': True, 'inputsReplayed': False}
