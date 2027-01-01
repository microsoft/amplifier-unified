"""Stopped projection repair keeps the original native work and update owner."""
import copy
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
from types import SimpleNamespace

import pytest

from amplifier_web import execution_repair, execution_suspension, session_projection, state_records


pytestmark = pytest.mark.skipif(os.name != 'posix', reason='Stopped consumer repair uses POSIX ownership')


@pytest.fixture
def paused(tmp_path, monkeypatch):
    from amplifier_web import consumer_installation, installation_health
    from amplifier_web.history_directory import HistoryDirectory
    root = tmp_path / 'installation'
    locations = {key: tmp_path / key for key in ('home', 'shared', 'workspace', 'ownership')}
    root.mkdir()
    for path in locations.values():
        path.mkdir(mode=0o700)
    monkeypatch.setenv('AMPLIFIER_HOME', str(locations['shared']))
    monkeypatch.setenv('AMPLIFIER_SESSION_STATE_HOME', str(locations['ownership']))
    monkeypatch.setattr(consumer_installation, 'record', lambda home: {
        'root': str(root), 'paths': {key: str(value) for key, value in locations.items()}})
    monkeypatch.setattr(installation_health, 'service_state', lambda home: 'stopped')
    jobs = [{'job_id': 'job-a', 'call_id': 'call-a'}, {'job_id': 'job-b', 'call_id': 'call-b'}]
    record = {'version': 1, 'state': 'paused', 'epoch': 'original-epoch', 'sessionId': 'native',
        'revision': 3, 'interruptionRevision': 0, 'runtime': {'kind': 'generation', 'generation': 'a' * 32},
        'resumeAfterHandoff': True, 'children': [], 'envelope': {
            'version': 1, 'engine': 'loop-live', 'session_id': 'native', 'epoch': 'original-epoch',
            'generation': None, 'turn': None, 'jobs': jobs,
            'boundary': {'history': 'a' * 64, 'configuration': 'b' * 64}}}
    execution_suspension.save(locations['home'], 'native', record, lambda: None)
    session = {'id': 'native', 'workspace': str(locations['workspace']), 'title': 'Keep work',
        'bundle': 'fixture', 'status': 'paused', 'interruptionRevision': 0,
        'executionSuspension': {'state': 'paused', 'epoch': 'original-epoch', 'runtimeOwnerId': 'original-owner'},
        'messages': [{'id': 'input', 'role': 'user', 'text': 'Keep this exact input'}],
        'pendingMessages': [{'id': 'held-input', 'text': 'Keep this unsent direction'}],
        'execution': {'currentTurnId': 'turn', 'turns': [{'id': 'turn', 'phase': 'completed',
            'generationId': 'original-generation', 'endedAt': 1}], 'nodes': []},
        'workers': [{'id': row['job_id'], 'callId': row['call_id'], 'kind': 'job',
            'runtimeOwnerId': 'original-owner', 'status': 'running', 'event': 'job.paused'} for row in jobs]}
    other = {**copy.deepcopy(session), 'id': 'other', 'status': 'idle', 'workers': [],
             'executionSuspension': {}, 'messages': [{'id': 'other-input', 'role': 'user', 'text': 'Untouched'}]}
    state = {'revision': 7, 'sessions': [session, other], 'selectedSessionId': 'other',
        'runtimeControl': {'native': {'configuration.model': {'model': 'retained-model'}},
                           'other': {'task.get': {'task': {'id': 'other-task', 'status': 'active'}}}},
        'updates': {'pendingApp': {'version': '0.141.12', 'revision': 'e5f9839621e3ea4f39b561e53d580859435e0794',
            'generation': '1ff7114ef3a941d7a501c39742e43f19', 'attemptId': 'b2de5fda4ab640d494670f6292362836'},
            'drain': {'phase': 'waiting', 'workers': {'native': {'ready': True, 'epoch': 'original-epoch'}}}}}
    db = sqlite3.connect(locations['home'] / 'app.sqlite3')
    db.execute('CREATE TABLE state (id INTEGER PRIMARY KEY, value TEXT NOT NULL)')
    db.execute('CREATE TABLE state_resources (id TEXT PRIMARY KEY, value TEXT NOT NULL)')
    directory = HistoryDirectory(None, db=db)
    persisted = session_projection.persist(locations['home'], state, {}, db=db)
    state_records.checkpoint(db, persisted)
    directory.sync(state['sessions'], state)
    directory.finish_migration()
    db.commit()
    db.close()
    return SimpleNamespace(home=locations['home'], locations=locations, state=state, session=session, record=record)


def load(paused):
    with sqlite3.connect(paused.home / 'app.sqlite3') as db:
        state = state_records.load(db)
        session_projection.hydrate(paused.home, state, db)
        return copy.deepcopy(state)


def replace_session(paused, edit):
    with sqlite3.connect(paused.home / 'app.sqlite3') as db:
        state = state_records.load(db)
        session_projection.hydrate(paused.home, state, db)
        session = next(row for row in state['sessions'] if row['id'] == 'native')
        edit(session)
        saved = session_projection.persist(paused.home, state, {}, db=db)
        state_records.checkpoint(db, saved)


def files(paused):
    return {path: path.read_bytes() for path in paused.locations['shared'].rglob('*') if path.is_file()}


def test_repair_persists_exact_projection_and_original_update_then_is_noop(paused):
    before = load(paused)
    control = execution_suspension.path(paused.home, 'native').read_bytes()
    result = execution_repair.repair_paused(paused.home, 'native')
    assert result == {'ok': True, 'sessionId': 'native', 'changed': True,
        'workersReconciled': 2, 'serviceStopped': True, 'inputsReplayed': False}
    after = load(paused)
    expected = copy.deepcopy(before)
    expected['revision'] += 1
    for worker in next(row for row in expected['sessions'] if row['id'] == 'native')['workers']:
        worker['status'] = 'paused'
    assert after == expected  # Includes selected chat, runtime control and original pending .12 identity.
    assert execution_suspension.path(paused.home, 'native').read_bytes() == control
    view = json.loads(session_projection.view_path(paused.home, paused.session).read_text())
    assert [row['status'] for row in view['workers']] == ['paused', 'paused']
    snapshot = files(paused)
    assert execution_repair.repair_paused(paused.home, 'native')['changed'] is False
    assert load(paused) == after and files(paused) == snapshot


def test_repair_binds_original_shared_home_without_writing_callers_home(paused, tmp_path, monkeypatch):
    unrelated = tmp_path / 'runtime-home'
    monkeypatch.setenv('AMPLIFIER_HOME', str(unrelated))
    assert execution_repair.repair_paused(paused.home, 'native')['workersReconciled'] == 2
    assert os.environ['AMPLIFIER_HOME'] == str(unrelated)
    assert not unrelated.exists()


@pytest.mark.parametrize('owner', ['service', 'host-lock', 'native', 'child'])
def test_repair_refuses_live_owners_without_changing_projection(paused, monkeypatch, owner):
    from contextlib import ExitStack
    from amplifier_web import installation_health
    from amplifier_web.consumer_adoption import _retained_store
    from amplifier_web.reset import repair_lock
    with ExitStack() as held:
        if owner == 'service':
            monkeypatch.setattr(installation_health, 'service_state', lambda home: 'running')
        elif owner == 'host-lock':
            held.enter_context(repair_lock(paused.home, shared=True))
        else:
            row = paused.session
            if owner == 'child':
                row = {'id': 'child', 'workspace': str(paused.locations['workspace'])}
                delegation = {'parent_session_id': 'native', 'child_session_id': 'child', 'tool_call_id': 'child-call'}
                paused.record['children'] = [{'sessionId': 'child', 'workspace': row['workspace'], 'delegation': delegation}]
                execution_suspension.save(paused.home, 'native', paused.record, lambda: None)
                child = {**paused.record, 'sessionId': 'child', 'kind': 'child', 'children': [],
                         'workspace': row['workspace'], 'delegation': delegation, 'frame': {'id': 'child-frame'}}
                execution_suspension.save(paused.home, 'child', child, lambda: None)
            lease = _retained_store(row, paused.locations).acquire(app='still-running')
            held.callback(lease.release)
        before = load(paused)
        snapshot = files(paused)
        with pytest.raises((ValueError, RuntimeError)):
            execution_repair.repair_paused(paused.home, 'native')
        assert load(paused) == before and files(paused) == snapshot


@pytest.mark.parametrize('field,value', [('runtimeOwnerId', 'other'), ('id', 'other'),
    ('callId', 'other'), ('kind', 'session'), ('status', 'completed'), ('status', 'error')])
def test_unmatched_or_terminal_worker_is_not_rewritten(paused, field, value):
    replace_session(paused, lambda row: row['workers'][0].update({field: value}))
    before = load(paused)
    result = execution_repair.repair_paused(paused.home, 'native')
    after = load(paused)
    a = next(row for row in after['sessions'] if row['id'] == 'native')
    b = next(row for row in before['sessions'] if row['id'] == 'native')
    assert result['workersReconciled'] == 1
    assert a['workers'][0] == b['workers'][0] and a['workers'][1]['status'] == 'paused'


@pytest.mark.parametrize('change', ['epoch', 'generation', 'interruption', 'cancel'])
def test_stale_pause_cannot_change_projection(paused, change):
    def edit(row):
        if change == 'epoch': row['executionSuspension']['epoch'] = 'different'
        elif change == 'generation': row['executionSuspension']['generationId'] = 'different'
        elif change == 'interruption': row['interruptionRevision'] += 1
        else: row['status'] = 'stopped'
    replace_session(paused, edit)
    before = load(paused)
    snapshot = files(paused)
    with pytest.raises(ValueError, match='does not match'):
        execution_repair.repair_paused(paused.home, 'native')
    assert load(paused) == before and files(paused) == snapshot


def test_failed_commit_restores_compatible_view_and_keeps_original_pointer(paused, monkeypatch):
    from amplifier_web.history_directory import HistoryDirectory
    before = load(paused)
    view = session_projection.view_path(paused.home, paused.session)
    original = view.read_bytes()
    def fail(*args, **kwargs):
        raise RuntimeError('controlled directory failure')
    monkeypatch.setattr(HistoryDirectory, 'sync', fail)
    with pytest.raises(RuntimeError, match='controlled directory failure'):
        execution_repair.repair_paused(paused.home, 'native')
    assert load(paused) == before and view.read_bytes() == original


def test_old_host_reload_keeps_repaired_pause_and_requires_native_release(paused):
    from amplifier_web.runtime import RuntimeManager
    from amplifier_web.consumer_adoption import _retained_store
    from amplifier_web.update_blockers import blockers
    execution_repair.repair_paused(paused.home, 'native')
    state = load(paused)
    session = next(row for row in state['sessions'] if row['id'] == 'native')
    original = copy.deepcopy(session)
    control = execution_suspension.path(paused.home, 'native').read_bytes()
    # The .141.10/.12 between-turn restore ends here: it restores the parent
    # from its exact native record and leaves saved worker rows unchanged.
    record = execution_suspension.read(paused.home, 'native')
    marker = session['executionSuspension']
    assert (record['state'], record['epoch'], record['interruptionRevision'], execution_suspension.generation_id(record)) == (
        'paused', marker['epoch'], session['interruptionRevision'], marker.get('generationId'))
    session['status'] = 'paused'
    session['executionSuspension'] = {**marker, 'state': 'paused'}
    assert session == original
    runtime = RuntimeManager()
    runtime.home = paused.home
    service = SimpleNamespace(state=state, runtime=runtime)
    held = _retained_store(session, paused.locations).acquire(app='not-yet-released')
    try:
        assert [row['kind'] for row in blockers(service)] == ['conversation']
    finally:
        held.release()
    assert blockers(service) == []
    assert state['updates'] == paused.state['updates']
    assert execution_suspension.path(paused.home, 'native').read_bytes() == control


def test_explicit_doctor_repair_uses_selected_code_before_active_delegation(paused, monkeypatch, capsys):
    from amplifier_web import cli, application_generations
    calls = []
    monkeypatch.setattr(application_generations, 'delegate', lambda: pytest.fail('Old app must not receive new repair option'))
    def repair(home, identity):
        calls.append((home, identity))
        return {'ok': True, 'workersReconciled': 2}
    monkeypatch.setattr(execution_repair, 'repair_paused', repair)
    monkeypatch.setattr(sys, 'argv', ['amplifier-unified', '--data-dir', str(paused.home),
                                    'doctor', '--repair-paused', 'native', '--json'])
    cli.main()
    assert calls == [(paused.home, 'native')]
    assert json.loads(capsys.readouterr().out) == {'ok': True, 'workersReconciled': 2}


def test_ordinary_doctor_still_delegates(monkeypatch):
    from amplifier_web import cli, application_generations
    monkeypatch.setattr(sys, 'argv', ['amplifier-unified', 'doctor'])
    def delegated():
        raise SystemExit('ordinary active generation')
    monkeypatch.setattr(application_generations, 'delegate', delegated)
    with pytest.raises(SystemExit, match='ordinary active generation'):
        cli.main()


def test_repair_can_run_from_unpacked_selected_code_with_existing_runtime(paused, tmp_path):
    """No install/active pointer, cwd import or dependency environment is needed."""
    from zipfile import ZipFile, ZIP_DEFLATED
    import amplifier_web
    package = Path(amplifier_web.__file__).parent
    archive = tmp_path / 'selected-code.whl'
    selected = tmp_path / 'selected-code'
    with ZipFile(archive, 'w', compression=ZIP_DEFLATED) as zipped:
        for path in [*package.rglob('*.py'), *package.glob('*.json')]:
            zipped.write(path, path.relative_to(package.parent))
    with ZipFile(archive) as zipped:
        zipped.extractall(selected)
    # Identity/service probes are independently qualified by their native owners.
    # Everything after those probes is the selected archive's actual repair.
    script = '''import json, sys
selected, paths = sys.argv.pop(1), json.loads(sys.argv.pop(1))
sys.path.insert(0, selected)
from amplifier_web import cli, consumer_installation, installation_health, execution_repair
assert cli.__file__.startswith(selected + '/') and execution_repair.__file__.startswith(selected + '/')
consumer_installation.record = lambda home: {'root': paths.pop('root'), 'paths': paths}
installation_health.service_state = lambda home: 'stopped'
cli.main()
'''
    paths = {'root': str(tmp_path / 'installation'),
             **{key: str(value) for key, value in paused.locations.items()}}
    result = subprocess.run([sys.executable, '-B', '-I', '-c', script, str(selected), json.dumps(paths),
                             '--data-dir', str(paused.home), 'doctor', '--repair-paused', 'native', '--json'],
                            cwd=tmp_path, capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout)['workersReconciled'] == 2
    assert [row['status'] for row in next(row for row in load(paused)['sessions']
            if row['id'] == 'native')['workers']] == ['paused', 'paused']


def test_repair_paused_supports_mixed_room_with_participant_only_execution_id(paused):
    from amplifier_web.conversation_participants import make_external_participant, make_native_participant
    from amplifier_web.history_directory import HistoryDirectory

    exec_id = 'mixed-exec-only'
    record = execution_suspension.read(paused.home, 'native')
    mixed_record = {**record, 'sessionId': exec_id, 'envelope': {**record['envelope'], 'session_id': exec_id}}
    execution_suspension.save(paused.home, exec_id, mixed_record, lambda: None)

    state = load(paused)
    base = next(row for row in state['sessions'] if row['id'] == 'native')
    mixed = {
        **copy.deepcopy(base),
        'id': 'mixed-chat',
        'status': 'working',
        'participants': [
            make_native_participant(execution_session_id=exec_id, status='working'),
            make_external_participant('soren', 'Soren', status='idle', shared=True),
        ],
        'externalAgent': {
            'label': 'Amplifier, Soren',
            'status': 'idle',
            'participation': 'shared',
            'participants': [{'id': 'soren', 'label': 'Soren', 'status': 'idle'}],
            'capabilities': {'text': True, 'stop': True, 'nativeControls': True},
        },
    }
    state['sessions'].append(mixed)
    with sqlite3.connect(paused.home / 'app.sqlite3') as db:
        result = session_projection.persist(paused.home, state, {}, db=db, pending_execution={})
        refs = {row['id']: row for row in result['sessions']}
        state_records.save(db, state, refs, {'mixed-chat'})
        HistoryDirectory(None, db=db, snapshot=True).sync([mixed], state)
        db.commit()

    # A live ownership lease held on the participant-only executionSessionId MUST refuse repair
    # without modifying the saved projection; releasing that lease allows repair to succeed.
    from amplifier_foundation.session import SessionBusyError, SharedSessionStore
    live_store = SharedSessionStore.from_identity(
        {'version': 1, 'workspace': str(paused.locations['workspace']), 'sessionId': exec_id},
        root=paused.locations['ownership'],
    )
    live_lease = live_store.acquire(app='live-owner-probe')
    try:
        with pytest.raises(SessionBusyError):
            execution_repair.repair_paused(paused.home, 'mixed-chat')
        still_unrepaired = next(row for row in load(paused)['sessions'] if row['id'] == 'mixed-chat')
        assert still_unrepaired['status'] == 'working'
        assert [row['status'] for row in still_unrepaired['workers']] == ['running', 'running']
    finally:
        live_lease.release()

    repaired = execution_repair.repair_paused(paused.home, 'mixed-chat')
    assert repaired['ok'] is True and repaired['changed'] is True and repaired['workersReconciled'] == 2
    saved_mixed = next(row for row in load(paused)['sessions'] if row['id'] == 'mixed-chat')
    assert saved_mixed['status'] == 'paused'
    assert saved_mixed['participants'][0]['status'] == 'paused'
    assert [row['status'] for row in saved_mixed['workers']] == ['paused', 'paused']

    # Consumer adoption's reduced _snapshot() rows must also preserve the participant-only
    # native execution ID so _retained_store() refuses a live lease on exec_id.
    execution_repair.repair_paused(paused.home, 'native')
    (paused.home / 'config').mkdir(parents=True, exist_ok=True)
    (paused.home / 'config' / 'server.yaml').write_text('host: 127.0.0.1\n', encoding='utf-8')
    with sqlite3.connect(paused.home / 'app.sqlite3') as db:
        db.execute("DELETE FROM state_records WHERE kind='global' AND id='updates'")
        db.commit()
    from amplifier_web import consumer_adoption
    snapshot = consumer_adoption._snapshot(paused.home, locations=paused.locations)
    snap_mixed = next(row for row in snapshot['sessions'] if row['id'] == 'mixed-chat')
    assert snap_mixed['nativeExecutionId'] == exec_id
    live_lease = live_store.acquire(app='live-owner-adoption-probe')
    try:
        with pytest.raises(SessionBusyError):
            consumer_adoption._retained_store(snap_mixed, paused.locations).acquire(
                app='amplifier-unified-setup'
            )
    finally:
        live_lease.release()
    adoption_lease = consumer_adoption._retained_store(snap_mixed, paused.locations).acquire(
        app='amplifier-unified-setup'
    )
    adoption_lease.release()

    # An explicit native participant without executionSessionId while stale runtimeSessionId exists
    # must resolve nativeExecutionId to row['id'] (matching runtime) rather than stale runtimeSessionId.
    unbound = {
        **copy.deepcopy(base),
        'id': 'unbound-native',
        'runtimeSessionId': 'stale-runtime-id',
        'status': 'idle',
        'workers': [],
        'participants': [
            {'id': 'local', 'kind': 'native-amplifier', 'label': 'Amplifier', 'status': 'idle', 'capabilities': {}},
        ],
    }
    state_u = load(paused)
    state_u['sessions'].append(unbound)
    with sqlite3.connect(paused.home / 'app.sqlite3') as db:
        result_u = session_projection.persist(paused.home, state_u, {}, db=db, pending_execution={})
        refs_u = {row['id']: row for row in result_u['sessions']}
        state_records.save(db, state_u, refs_u, {'unbound-native'})
        HistoryDirectory(None, db=db, snapshot=True).sync([unbound], state_u)
        db.commit()
    snapshot_u = consumer_adoption._snapshot(paused.home, locations=paused.locations)
    snap_unbound = next(row for row in snapshot_u['sessions'] if row['id'] == 'unbound-native')
    assert snap_unbound['nativeExecutionId'] == 'unbound-native'
