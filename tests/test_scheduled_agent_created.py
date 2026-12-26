"""Regressions for scheduled new_task agentCreated tagging and v5 backfill migration."""
from __future__ import annotations

import json
import sqlite3

import pytest

import amplifier_web.history_directory as hd
from amplifier_web import chat_navigation
from amplifier_web.history_directory_query import chats as directory_chats
from amplifier_web.service import AppService
from amplifier_web.session_navigation import is_agent_created, valid_scheduled_origin
from test_schedule_new_tasks import ConfiguredRuntime, create, fixture
from test_schedules import finish, schedule


def test_scheduled_origin_validation_and_is_agent_created_bounds():
    valid = {'sessionId': 'owner-1', 'scheduleId': 'sched-1', 'runId': 'run-1'}
    assert valid_scheduled_origin(valid) is True
    assert is_agent_created({'id': 's1', 'sessionKind': 'root', 'scheduledOrigin': valid}) is True
    assert is_agent_created({'id': 's1', 'sessionKind': 'root', 'agentCreated': False, 'scheduledOrigin': valid}) is True
    assert is_agent_created({'id': 'w1', 'sessionKind': 'worker', 'scheduledOrigin': valid}) is False
    assert is_agent_created({'id': 'i1', 'sessionKind': 'internal', 'scheduledOrigin': valid}) is False
    for bad in (
        None,
        'not-a-dict',
        [],
        {},
        {'sessionId': '', 'scheduleId': 's', 'runId': 'r'},
        {'sessionId': '   ', 'scheduleId': 's', 'runId': 'r'},
        {'sessionId': 'o', 'scheduleId': 's', 'runId': 'r' * 201},
        {'sessionId': 'o', 'scheduleId': 123, 'runId': 'r'},
    ):
        assert valid_scheduled_origin(bad) is False
        assert is_agent_created({'id': 's-bad', 'sessionKind': 'root', 'scheduledOrigin': bad}) is False


@pytest.mark.parametrize('managed', [False, True])
async def test_scheduled_new_task_tagged_agent_created_and_hidden_by_default(tmp_path, monkeypatch, managed):
    app, runtime, now, owner_id = await fixture(tmp_path, monkeypatch, managed=managed)
    try:
        await create(app, owner_id, now[0])
        now[0] += 61
        await app.schedules.tick()
        run, = app.schedules.store.runs(owner_id)
        dest_id = run['destinationSessionId']
        await finish(app, dest_id, run)

        dest = app._session(dest_id)
        assert dest.get('agentCreated') is True
        assert is_agent_created(dest) is True
        assert is_agent_created(app._session(owner_id)) is False

        row = app.db.execute(
            'SELECT agent_created, summary FROM history_local_rows WHERE id=?', (dest_id,)
        ).fetchone()
        assert row[0] == 1
        summary = json.loads(row[1])
        assert summary.get('agentCreated') is True
        assert 'scheduledOrigin' not in summary
        assert app.db.execute(
            'SELECT agent_created FROM history_local_rows WHERE id=?', (owner_id,)
        ).fetchone()[0] == 0

        app.state['view']['navChatScope'] = 'all'
        app.state['view']['navShowAgentCreated'] = False
        hidden_ids = {item['id'] for item in directory_chats(app.directory, app.state, section='recent')['items']}
        assert owner_id in hidden_ids and dest_id not in hidden_ids
        assert dest_id not in {item['id'] for item in chat_navigation.snapshot(app.state, section='recent')['items']}

        app.state['view']['navShowAgentCreated'] = True
        shown_ids = {item['id'] for item in directory_chats(app.directory, app.state, section='recent')['items']}
        assert {owner_id, dest_id} <= shown_ids
    finally:
        await app.close()

    reopened = AppService(tmp_path / 'app', ConfiguredRuntime(), workspace=tmp_path)
    try:
        reloaded = reopened._session(dest_id)
        assert reloaded.get('agentCreated') is True
        assert is_agent_created(reloaded) is True
        assert reopened.db.execute(
            'SELECT agent_created FROM history_local_rows WHERE id=?', (dest_id,)
        ).fetchone()[0] == 1
        reopened.state['view']['navChatScope'] = 'all'
        reopened.state['view']['navShowAgentCreated'] = False
        recent_ids = {item['id'] for item in directory_chats(reopened.directory, reopened.state, section='recent')['items']}
        assert owner_id in recent_ids and dest_id not in recent_ids
    finally:
        await reopened.close()


async def test_same_task_schedule_does_not_mark_owner_agent_created(tmp_path, monkeypatch):
    app, runtime, now, owner_id = await fixture(tmp_path, monkeypatch)
    try:
        await app.dispatch(
            'task.create',
            {'sessionId': owner_id, 'expectedRevision': 0, 'objective': 'Check status'},
            command_id='create-same-task',
        )
        await schedule(app, owner_id, now[0])
        now[0] += 61
        await app.schedules.tick()
        run, = app.schedules.store.runs(owner_id)
        await finish(app, owner_id, run)

        assert app._session(owner_id).get('agentCreated') is not True
        assert is_agent_created(app._session(owner_id)) is False
        assert app.db.execute(
            'SELECT agent_created FROM history_local_rows WHERE id=?', (owner_id,)
        ).fetchone()[0] == 0
    finally:
        await app.close()


def _strip_persisted_agent_created(app, dest_ids):
    for dest_id in dest_ids:
        sess = app._session(dest_id)
        assert valid_scheduled_origin(sess.get('scheduledOrigin'))
        sess.pop('agentCreated', None)
    app._save(session_ids=set(dest_ids))


def _seed_corrupt_and_edge_runs(schedules_path, owner_id, extras, internal_id):
    sched_db = sqlite3.connect(str(schedules_path))
    try:
        due = [1800000100.0]

        def insert_run(run_id, sched_id, sid, phase, payload):
            due[0] += 1.0
            encoded = payload if isinstance(payload, str) else json.dumps(payload)
            sched_db.execute(
                'INSERT INTO schedule_runs(id, schedule_id, session_id, due, phase, value) VALUES(?,?,?,?,?,?)',
                (run_id, sched_id, sid, due[0], phase, encoded),
            )

        insert_run('bad-self', 's-bad', owner_id, 'completed', {
            'id': 'bad-self', 'scheduleId': 's-bad', 'sessionId': owner_id,
            'phase': 'completed', 'creationConfirmed': True, 'destinationSessionId': owner_id,
        })
        insert_run('bad-skipped', 's-bad', owner_id, 'skipped', {
            'id': 'bad-skipped', 'scheduleId': 's-bad', 'sessionId': owner_id,
            'phase': 'skipped', 'destinationSessionId': extras['skipped'],
        })
        insert_run('bad-claimed', 's-bad', owner_id, 'claimed', {
            'id': 'bad-claimed', 'scheduleId': 's-bad', 'sessionId': owner_id,
            'phase': 'claimed', 'destinationSessionId': extras['claimed'],
        })
        for idx in (1, 2):
            insert_run(f'bad-ambig-{idx}', 's-bad', owner_id, 'completed', {
                'id': f'bad-ambig-{idx}', 'scheduleId': 's-bad', 'sessionId': owner_id,
                'phase': 'completed', 'creationConfirmed': True, 'destinationSessionId': extras['ambiguous'],
            })
        insert_run('bad-mismatch', 's-bad', owner_id, 'completed', {
            'id': 'bad-mismatch', 'scheduleId': 's-bad', 'sessionId': owner_id,
            'phase': 'skipped', 'creationConfirmed': True, 'destinationSessionId': extras['mismatch'],
        })
        insert_run('bad-internal', 's-bad', owner_id, 'completed', {
            'id': 'bad-internal', 'scheduleId': 's-bad', 'sessionId': owner_id,
            'phase': 'completed', 'creationConfirmed': True, 'destinationSessionId': internal_id,
        })
        insert_run('bad-json', 's-bad', owner_id, 'completed', '{not valid')
        insert_run('bad-array', 's-bad', owner_id, 'completed', '[]')
        insert_run('valid-unknown', 's-ok', owner_id, 'unknown', {
            'id': 'valid-unknown', 'scheduleId': 's-ok', 'sessionId': owner_id,
            'phase': 'unknown', 'destinationSessionId': extras['unknown_dest'],
        })
        sched_db.commit()
    finally:
        sched_db.close()


async def _setup_preupgrade_scheduled_db(tmp_path, monkeypatch):
    app, runtime, now, owner_id = await fixture(tmp_path, monkeypatch, managed=True)
    try:
        await create(app, owner_id, now[0])
        now[0] += 61
        await app.schedules.tick()
        run1, = app.schedules.store.runs(owner_id)
        dest1 = run1['destinationSessionId']
        await finish(app, dest1, run1)

        now[0] += 61
        await app.schedules.tick()
        run2 = next(r for r in app.schedules.store.runs(owner_id) if r['id'] != run1['id'])
        dest2 = run2['destinationSessionId']
        await finish(app, dest2, run2)

        extras = {}
        for label in ('human', 'skipped', 'claimed', 'ambiguous', 'mismatch', 'unknown_dest'):
            created = await app.dispatch(
                'session.create',
                {'title': f'Chat {label}', 'location': {'kind': 'managed'}, 'select': False},
            )
            extras[label] = created['sessionId']
        internal_id = (await app.dispatch(
            'session.create',
            {'title': 'Internal chat', 'purpose': 'terminal-tool', 'select': False},
        ))['sessionId']

        assert app.state['selectedSessionId'] == owner_id
        app._save()
        _strip_persisted_agent_created(app, (dest1, dest2))
    finally:
        await app.close()

    _seed_corrupt_and_edge_runs(tmp_path / 'app' / 'schedules.sqlite3', owner_id, extras, internal_id)
    return owner_id, dest1, dest2, extras, internal_id


async def test_legacy_scheduled_backfill_migration_atomicity_and_hydration(tmp_path, monkeypatch):
    owner_id, dest1, dest2, extras, internal_id = await _setup_preupgrade_scheduled_db(tmp_path, monkeypatch)

    db = sqlite3.connect(str(tmp_path / 'app' / 'app.sqlite3'))
    try:
        for sid in (dest1, dest2, extras['unknown_dest']):
            db.execute(
                "UPDATE history_local_rows SET agent_created=0, summary=json_remove(summary,'$.agentCreated') WHERE id=?",
                (sid,),
            )
        db.execute('DELETE FROM navigation_fact_versions WHERE version=5')
        db.commit()

        obs_before = dict(db.execute('SELECT collection, revision FROM history_observation_revisions').fetchall())
        layout_before = db.execute('SELECT revision FROM history_directory_layout WHERE version=1').fetchone()[0]

        # Mid-migration failure rolls back flags, revisions, and marker atomically
        real_apply = hd._apply_scheduled_agent_created
        calls = [0]

        def fail_second(conn, target_id):
            calls[0] += 1
            if calls[0] == 2:
                raise RuntimeError('injected scheduled migration failure')
            return real_apply(conn, target_id)

        with monkeypatch.context() as patch:
            patch.setattr(hd, '_apply_scheduled_agent_created', fail_second)
            with pytest.raises(RuntimeError, match='injected scheduled migration failure'):
                hd.refresh_scheduled_agent_created(db)

        assert not db.execute('SELECT 1 FROM navigation_fact_versions WHERE version=5').fetchone()
        assert dict(db.execute('SELECT collection, revision FROM history_observation_revisions').fetchall()) == obs_before
        assert db.execute('SELECT revision FROM history_directory_layout WHERE version=1').fetchone()[0] == layout_before
        assert all(
            r[0] == 0
            for r in db.execute(
                'SELECT agent_created FROM history_local_rows WHERE id IN (?,?,?)',
                (dest1, dest2, extras['unknown_dest']),
            ).fetchall()
        )

        # Clean run with SQL trace: must never scan state_records or commands
        reads = []
        db.set_trace_callback(reads.append)
        hd.refresh_scheduled_agent_created(db)
        db.set_trace_callback(None)
        db.commit()
        assert not any('state_records' in sql or 'FROM commands' in sql for sql in reads)
        assert db.execute('SELECT 1 FROM navigation_fact_versions WHERE version=5').fetchone()

        flags = dict(
            db.execute(
                'SELECT id, agent_created FROM history_local_rows WHERE id IN (?,?,?,?,?,?,?,?,?)',
                (
                    dest1, dest2, extras['unknown_dest'], owner_id, extras['human'],
                    extras['skipped'], extras['claimed'], extras['ambiguous'], extras['mismatch'],
                ),
            ).fetchall()
        )
        assert flags == {
            dest1: 1, dest2: 1, extras['unknown_dest']: 1, owner_id: 0, extras['human']: 0,
            extras['skipped']: 0, extras['claimed']: 0, extras['ambiguous']: 0, extras['mismatch']: 0,
        }
        assert db.execute(
            'SELECT agent_created FROM history_local_rows WHERE id=?', (internal_id,)
        ).fetchone()[0] == 0

        for sid in (dest1, dest2):
            summary = json.loads(
                db.execute('SELECT summary FROM history_local_rows WHERE id=?', (sid,)).fetchone()[0]
            )
            assert summary.get('agentCreated') is True
            assert 'scheduledOrigin' not in summary
            obs_session = json.loads(
                db.execute('SELECT sessions FROM history_observation_rows WHERE id=?', (sid,)).fetchone()[0]
            )[0]
            assert obs_session['agentCreated'] is True

        obs_after = dict(db.execute('SELECT collection, revision FROM history_observation_revisions').fetchall())
        for collection in ('sessions', 'attention', 'navigation', 'workspace', 'root_navigation'):
            assert obs_after[collection] > obs_before[collection], collection
        assert db.execute('SELECT revision FROM history_directory_layout WHERE version=1').fetchone()[0] > layout_before

        # Idempotent second call: early return without scanning history_local_rows
        reads = []
        db.set_trace_callback(reads.append)
        hd.refresh_scheduled_agent_created(db)
        db.set_trace_callback(None)
        assert not any('history_local_rows' in sql for sql in reads)

        # Reset dest2 & v5 marker so real AppService startup exercises the migration end-to-end
        db.execute(
            "UPDATE history_local_rows SET agent_created=0, summary=json_remove(summary,'$.agentCreated') WHERE id=?",
            (dest2,),
        )
        db.execute('DELETE FROM navigation_fact_versions WHERE version=5')
        db.commit()
    finally:
        db.close()

    reopened = AppService(tmp_path / 'app', ConfiguredRuntime(), workspace=tmp_path)
    try:
        assert reopened.db.execute('SELECT 1 FROM navigation_fact_versions WHERE version=5').fetchone()
        assert reopened.db.execute(
            'SELECT agent_created FROM history_local_rows WHERE id=?', (dest2,)
        ).fetchone()[0] == 1

        reopened.state['view']['navChatScope'] = 'all'
        reopened.state['view']['navShowAgentCreated'] = False
        recent_ids = {item['id'] for item in directory_chats(reopened.directory, reopened.state, section='recent')['items']}
        assert {owner_id, extras['human'], extras['skipped'], extras['claimed'], extras['ambiguous'], extras['mismatch']} <= recent_ids
        assert dest1 not in recent_ids and dest2 not in recent_ids and extras['unknown_dest'] not in recent_ids

        # Delete schedule_runs and admit dormant dest1: hydration still preserves agentCreated via scheduledOrigin
        reopened.schedules.store.db.execute('DELETE FROM schedule_runs')
        reopened.schedules.store.db.commit()
        admitted = reopened._session(dest1)
        assert admitted.get('agentCreated') is True
        assert is_agent_created(admitted) is True
        reopened._save(session_ids={dest1})
        assert reopened.db.execute(
            'SELECT agent_created FROM history_local_rows WHERE id=?', (dest1,)
        ).fetchone()[0] == 1
    finally:
        await reopened.close()


def test_refresh_scheduled_agent_created_without_schedules_db_creates_no_file(tmp_path):
    db_path = tmp_path / 'app.sqlite3'
    schedules_path = tmp_path / 'schedules.sqlite3'
    db = sqlite3.connect(str(db_path))
    try:
        hd.initialize(db, data_dir=tmp_path)
        assert db.execute('SELECT 1 FROM navigation_fact_versions WHERE version=5').fetchone()
        assert not schedules_path.exists()
    finally:
        db.close()

    mem = sqlite3.connect(':memory:')
    try:
        hd.initialize(mem)
        assert mem.execute('SELECT 1 FROM navigation_fact_versions WHERE version=5').fetchone()
    finally:
        mem.close()
