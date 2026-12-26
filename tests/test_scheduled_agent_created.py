"""Regressions for scheduled new_task agentCreated tagging and v5 backfill migration."""
from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

import amplifier_web.history_directory as hd
from amplifier_web import chat_navigation
from amplifier_web.history_directory_query import chats as directory_chats
from amplifier_web.scheduled_destinations import destination_session_id
from amplifier_web.service import AppService
from amplifier_web.session_navigation import is_agent_created, valid_scheduled_origin
from amplifier_web.session_projection import _backfill_scheduled_agent_created
from test_task_continuity import controls


class ConfiguredRuntime:
    def __init__(self):
        self.workers, self.inputs = {}, []

    async def start(self, *args, guard=None):
        if guard is not None:
            guard()

    async def control(self, sid, operation, args, *, guard=None):
        if sid not in self.workers:
            control = self.workers[sid] = controls(sid)
            path = control.state_path().with_name('configuration.json')
            if path.exists():
                control.coordinator.config = json.loads(path.read_text())
            original = control.coordinator.get
            control.coordinator.get = lambda name: {'synthetic': SimpleNamespace()} if name == 'providers' else original(name)
            await control.restore()
        if guard is not None:
            guard()
        return await self.workers[sid].perform(operation, args)

    async def scheduled_input(self, sid, args, guard):
        reason = guard()
        if reason:
            return {'accepted': False, 'reason': reason}
        task = self.workers[sid].tasks.record()
        if task['id'] != args['taskId'] or task['revision'] != args['taskRevision'] or task['status'] != 'active':
            return {'accepted': False, 'reason': 'Task changed before worker admission'}
        self.inputs.append((sid, args))
        return {'accepted': True, 'inputId': args['inputId']}

    async def stop(self, sid, *, reason='stopped'):
        worker = self.workers.pop(sid, None)
        if worker is not None:
            await worker.close()

    async def close(self):
        for worker in self.workers.values():
            await worker.close()


def _schedule_config(now, kind='monitor'):
    return {
        'prompt': 'Check the report and compare its state.',
        'spec': {
            'kind': 'interval',
            'timezone': 'UTC',
            'startAt': datetime.fromtimestamp(now + 60, timezone.utc).isoformat(),
            'intervalSeconds': 60,
        },
        'kind': kind,
        'missedRunPolicy': 'latest',
        'notificationPolicy': 'changes',
    }


async def fixture(tmp_path, monkeypatch, *, managed=False):
    data = tmp_path / 'app'
    monkeypatch.setenv('AMPLIFIER_WEB_HOME', str(data))
    monkeypatch.setenv('AMPLIFIER_HOME', str(tmp_path / 'native'))
    runtime, now = ConfiguredRuntime(), [1800000000.0]
    app = AppService(data, runtime, workspace=tmp_path)
    app.management = SimpleNamespace(
        ensure_runtime=AsyncMock(),
        notifications=SimpleNamespace(send=AsyncMock()),
        setup_manager=None,
        global_setup_manager=None,
        workspace_setup_managers={},
        provider_catalog=SimpleNamespace(close=AsyncMock()),
    )
    app.schedules.clock = lambda: now[0]
    app.runtime = runtime
    await app.dispatch('session.create', {'title': 'Schedule owner', **({'location': {'kind': 'managed'}} if managed else {})})
    sid = app._session()['id']
    directory = data / 'sessions' / sid
    directory.mkdir(exist_ok=True, parents=True)
    plan = {
        'session': {'context': {'module': 'context-simple'}},
        'providers': [{'module': 'synthetic', 'config': {'api_key': 'synthetic-private-value', 'default_model': 'test-model'}}],
    }
    (directory / 'effective-configuration.json').write_text(json.dumps(plan))
    control = controls(sid)
    control.coordinator.config = plan
    control.selection = {'instance': 'synthetic', 'model': 'test-model', 'effort': 'high'}
    control.persist()
    await control.close()
    app._session(sid)['selection'] = dict(control.selection)
    return app, runtime, now, sid


async def create(app, sid, now, **extra):
    args = {'sessionId': sid, **_schedule_config(now, 'task'), 'destination': 'new_task', 'newTaskTitle': 'Scheduled review', 'newTaskMaxTurns': 1, **extra}
    preview = (await app.dispatch('schedule.preview', args))['result']
    created = (await app.dispatch('schedule.create', {**args, 'expectedRevision': 0, 'previewHash': preview['previewHash']}, command_id='create-new-task'))['result']['schedule']
    return created, preview


async def schedule(app, sid, now, **extra):
    args = {'sessionId': sid, **_schedule_config(now), **extra}
    preview = (await app.dispatch('schedule.preview', args))['result']
    result = await app.dispatch('schedule.create', {**args, 'expectedRevision': 0, 'previewHash': preview['previewHash']}, command_id='create')
    return result['result']['schedule']


async def finish(app, sid, run, *, outcome='unchanged'):
    args = {'sessionId': sid, 'runId': run['id'], 'expectedRevision': run['revision'], 'outcome': outcome, 'detail': 'The reported comparison is unchanged.'}
    await app.app_bridge('dispatch', {'action': 'schedule.report', 'id': 'report-' + run['id'], 'args': args}, sid)
    await app.on_runtime_event('runtime.generation', {'sessionId': sid, 'event': 'generation.finished', 'generation_id': 'generation-' + run['id'], 'input_ids': [run['inputId']], 'text': 'Compared the current report.', 'active_job_ids': []})
    await app.on_runtime_event('runtime.status', {'sessionId': sid, 'status': 'idle'})


def test_scheduled_origin_validation_and_is_agent_created_bounds():
    dest_id = destination_session_id('run-1')
    valid = {'sessionId': 'owner-1', 'scheduleId': 'sched-1', 'runId': 'run-1'}
    assert valid_scheduled_origin(valid, dest_id) is True
    assert valid_scheduled_origin(valid, None) is False
    assert valid_scheduled_origin(valid, '') is False
    assert valid_scheduled_origin(valid, 'owner-1') is False
    assert valid_scheduled_origin(valid, 'unrelated-human-root') is False
    assert is_agent_created({'id': dest_id, 'sessionKind': 'root', 'scheduledOrigin': valid}) is True
    assert is_agent_created({'id': dest_id, 'sessionKind': 'root', 'agentCreated': False, 'scheduledOrigin': valid}) is True
    assert is_agent_created({'sessionKind': 'root', 'scheduledOrigin': valid}) is False
    assert is_agent_created({'id': None, 'sessionKind': 'root', 'scheduledOrigin': valid}) is False
    assert is_agent_created({'id': 'owner-1', 'sessionKind': 'root', 'scheduledOrigin': valid}) is False
    assert is_agent_created({'id': 'unrelated-human-root', 'sessionKind': 'root', 'scheduledOrigin': valid}) is False
    assert is_agent_created({'id': dest_id, 'sessionKind': 'worker', 'scheduledOrigin': valid}) is False
    assert is_agent_created({'id': dest_id, 'sessionKind': 'internal', 'scheduledOrigin': valid}) is False

    # Isolated self-target where origin['sessionId'] equals the correctly derived destination UUID
    self_origin = {'sessionId': dest_id, 'scheduleId': 'sched-1', 'runId': 'run-1'}
    assert valid_scheduled_origin(self_origin, dest_id) is False
    assert is_agent_created({'id': dest_id, 'sessionKind': 'root', 'scheduledOrigin': self_origin}) is False
    self_session = {'id': dest_id, 'sessionKind': 'root', 'scheduledOrigin': self_origin}
    _backfill_scheduled_agent_created(self_session)
    assert self_session.get('agentCreated') is not True

    # Unpaired Unicode surrogates in ANY identifier (runId, sessionId, scheduleId, dest_id) must be rejected without raising
    for field, bad_val in (
        ('runId', 'run-\ud800'),
        ('sessionId', 'owner-\ud800'),
        ('scheduleId', 'sched-\ud800'),
    ):
        surrogate_origin = {'sessionId': 'owner-1', 'scheduleId': 'sched-1', 'runId': 'run-1', field: bad_val}
        assert valid_scheduled_origin(surrogate_origin, dest_id) is False
        assert is_agent_created({'id': dest_id, 'sessionKind': 'root', 'scheduledOrigin': surrogate_origin}) is False
        surrogate_session = {'id': dest_id, 'sessionKind': 'root', 'scheduledOrigin': surrogate_origin}
        _backfill_scheduled_agent_created(surrogate_session)
        assert surrogate_session.get('agentCreated') is not True
        run_id_val = surrogate_origin['runId']
        sched_id_val = surrogate_origin['scheduleId']
        source_id_val = surrogate_origin['sessionId']
        assert hd._valid_scheduled_run(run_id_val, sched_id_val, source_id_val, 'completed', {
            'id': run_id_val, 'scheduleId': sched_id_val, 'sessionId': source_id_val,
            'phase': 'completed', 'creationConfirmed': True, 'destinationSessionId': dest_id,
        }) is False
    surrogate_dest = 'dest-\ud800'
    assert valid_scheduled_origin(valid, surrogate_dest) is False
    assert is_agent_created({'id': surrogate_dest, 'sessionKind': 'root', 'scheduledOrigin': valid}) is False
    assert hd._valid_scheduled_run('run-1', 'sched-1', 'owner-1', 'completed', {
        'id': 'run-1', 'scheduleId': 'sched-1', 'sessionId': 'owner-1',
        'phase': 'completed', 'creationConfirmed': True, 'destinationSessionId': surrogate_dest,
    }) is False

    for bad_session in (
        {'sessionKind': 'root', 'scheduledOrigin': valid},
        {'id': None, 'sessionKind': 'root', 'scheduledOrigin': valid},
        {'id': 'owner-1', 'sessionKind': 'root', 'scheduledOrigin': valid},
        {'id': 'unrelated-human-root', 'sessionKind': 'root', 'scheduledOrigin': valid},
    ):
        _backfill_scheduled_agent_created(bad_session)
        assert bad_session.get('agentCreated') is not True

    matching_session = {'id': dest_id, 'sessionKind': 'root', 'scheduledOrigin': valid}
    _backfill_scheduled_agent_created(matching_session)
    assert matching_session.get('agentCreated') is True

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
        assert valid_scheduled_origin(bad, dest_id) is False
        assert is_agent_created({'id': dest_id, 'sessionKind': 'root', 'scheduledOrigin': bad}) is False


@pytest.mark.parametrize('managed', [False, True])
async def test_scheduled_new_task_tagged_agent_created_and_hidden_by_default(tmp_path, monkeypatch, managed):
    app, runtime, now, owner_id = await fixture(tmp_path, monkeypatch, managed=managed)
    try:
        await create(app, owner_id, now[0])
        now[0] += 61
        await app.schedules.tick()
        run, = app.schedules.store.runs(owner_id)
        dest_id = run['destinationSessionId']
        assert dest_id == destination_session_id(run['id'])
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
        assert valid_scheduled_origin(sess.get('scheduledOrigin'), dest_id)
        sess.pop('agentCreated', None)
    app._save(session_ids=set(dest_ids))


def _insert_directory_row(db, sid, *, session_kind='root', title='Synthetic'):
    summary = json.dumps({
        'id': sid, 'title': title, 'sessionKind': session_kind, 'status': 'idle',
        'location': {'kind': 'managed'}, 'workspace': f'/managed/{sid}',
    }, separators=(',', ':'))
    db.execute(
        "INSERT INTO history_local_rows "
        "(id, native_id, native_project, parent_id, native_parent_id, session_kind, purpose, "
        "workspace, workspace_id, managed, available, title, description, created, recent, ordinal, "
        "status, agent_created, activity_kind, activity_label, unread, execution, preparing, loading, "
        "summary, source, alias_id, hidden_id, notice_count, base_activity_kind, base_activity_label, "
        "history_managed, title_source, name_source, auto_name, name_revision, name_policy_revision, startup) "
        "VALUES (?,?,NULL,NULL,NULL,?,NULL,?,NULL,1,1,?,'',1800000100.0,1800000100.0,'00000000000000000999',"
        "'idle',0,'idle','Idle',0,0,0,0,?,'local',?,?,0,'idle','Idle',0,'manual','manual',0,0,1,0)",
        (sid, sid, session_kind, f'/managed/{sid}', title, summary, f'alias-{sid}', f'hidden-{sid}'),
    )


def _seed_corrupt_and_edge_runs(schedules_path, app_db_path, owner_id, extras):
    sched_db = sqlite3.connect(str(schedules_path))
    app_db = sqlite3.connect(str(app_db_path))
    due = [1800000100.0]

    def insert_run(run_id, sched_id, sid, phase, payload):
        due[0] += 1.0
        encoded = payload if isinstance(payload, str) else json.dumps(payload)
        sched_db.execute(
            'INSERT INTO schedule_runs(id, schedule_id, session_id, due, phase, value) VALUES(?,?,?,?,?,?)',
            (run_id, sched_id, sid, due[0], phase, encoded),
        )

    # Every isolated rejection case uses exact destination_session_id(run_id) so each guard is independently tested.
    synthetic = {
        name: destination_session_id(f'run-{name}')
        for name in (
            'confirmed_unknown', 'unconfirmed_unknown', 'unconfirmed_abandoned',
            'unconfirmed_completed', 'unconfirmed_creating', 'unconfirmed_skipped',
            'unconfirmed_claimed', 'truthy_confirmed', 'unknown_phase', 'phase_mismatch',
            'schedule_mismatch', 'self_match', 'ambiguous', 'ambiguous_rev', 'worker_dest',
        )
    }

    try:
        for name, sid in synthetic.items():
            _insert_directory_row(
                app_db, sid,
                session_kind='worker' if name == 'worker_dest' else 'root',
                title=f'Synthetic {name}',
            )
        app_db.commit()

        # Isolated self-targeting where source == destination_session_id(run_id) -> MUST stay 0
        insert_run('run-self_match', 's-bad', synthetic['self_match'], 'completed', {
            'id': 'run-self_match', 'scheduleId': 's-bad', 'sessionId': synthetic['self_match'],
            'phase': 'completed', 'creationConfirmed': True, 'destinationSessionId': synthetic['self_match'],
        })
        # Ordinary human chat targeted by wrong UUID even with creationConfirmed=True -> MUST stay 0
        insert_run('bad-human-wrong-uuid', 's-bad', owner_id, 'completed', {
            'id': 'bad-human-wrong-uuid', 'scheduleId': 's-bad', 'sessionId': owner_id,
            'phase': 'completed', 'creationConfirmed': True, 'destinationSessionId': extras['human_wrong_uuid'],
        })
        # Isolated unconfirmed phases (matching deterministic UUID, missing creationConfirmed) -> ALL MUST stay 0
        for name, phase in (
            ('unconfirmed_unknown', 'unknown'),
            ('unconfirmed_abandoned', 'abandoned'),
            ('unconfirmed_completed', 'completed'),
            ('unconfirmed_creating', 'creating'),
            ('unconfirmed_skipped', 'skipped'),
            ('unconfirmed_claimed', 'claimed'),
        ):
            run_id = f'run-{name}'
            insert_run(run_id, 's-bad', owner_id, phase, {
                'id': run_id, 'scheduleId': 's-bad', 'sessionId': owner_id,
                'phase': phase, 'destinationSessionId': synthetic[name],
            })
        # Non-bool truthy creationConfirmed -> MUST stay 0
        insert_run('run-truthy_confirmed', 's-bad', owner_id, 'completed', {
            'id': 'run-truthy_confirmed', 'scheduleId': 's-bad', 'sessionId': owner_id,
            'phase': 'completed', 'creationConfirmed': 1, 'destinationSessionId': synthetic['truthy_confirmed'],
        })
        # Isolated unknown phase string, column/JSON phase mismatch, scheduleId mismatch, worker row -> ALL MUST stay 0
        insert_run('run-unknown_phase', 's-bad', owner_id, 'bogus_phase', {
            'id': 'run-unknown_phase', 'scheduleId': 's-bad', 'sessionId': owner_id,
            'phase': 'bogus_phase', 'creationConfirmed': True, 'destinationSessionId': synthetic['unknown_phase'],
        })
        insert_run('run-phase_mismatch', 's-bad', owner_id, 'completed', {
            'id': 'run-phase_mismatch', 'scheduleId': 's-bad', 'sessionId': owner_id,
            'phase': 'failed', 'creationConfirmed': True, 'destinationSessionId': synthetic['phase_mismatch'],
        })
        insert_run('run-schedule_mismatch', 's-bad', owner_id, 'completed', {
            'id': 'run-schedule_mismatch', 'scheduleId': 's-other', 'sessionId': owner_id,
            'phase': 'completed', 'creationConfirmed': True, 'destinationSessionId': synthetic['schedule_mismatch'],
        })
        insert_run('run-worker_dest', 's-bad', owner_id, 'completed', {
            'id': 'run-worker_dest', 'scheduleId': 's-bad', 'sessionId': owner_id,
            'phase': 'completed', 'creationConfirmed': True, 'destinationSessionId': synthetic['worker_dest'],
        })
        # Ambiguity poisoning in BOTH sort orders (valid-before-invalid and invalid-before-valid)
        insert_run('run-ambiguous', 's-bad', owner_id, 'completed', {
            'id': 'run-ambiguous', 'scheduleId': 's-bad', 'sessionId': owner_id,
            'phase': 'completed', 'creationConfirmed': True, 'destinationSessionId': synthetic['ambiguous'],
        })
        insert_run('run-ambiguous-z-conflict', 's-bad', owner_id, 'completed', {
            'id': 'run-ambiguous-z-conflict', 'scheduleId': 's-bad', 'sessionId': owner_id,
            'phase': 'completed', 'creationConfirmed': True, 'destinationSessionId': synthetic['ambiguous'],
        })
        insert_run('aaa-ambiguous_rev-conflict', 's-bad', owner_id, 'completed', {
            'id': 'aaa-ambiguous_rev-conflict', 'scheduleId': 's-bad', 'sessionId': owner_id,
            'phase': 'completed', 'creationConfirmed': True, 'destinationSessionId': synthetic['ambiguous_rev'],
        })
        insert_run('run-ambiguous_rev', 's-bad', owner_id, 'completed', {
            'id': 'run-ambiguous_rev', 'scheduleId': 's-bad', 'sessionId': owner_id,
            'phase': 'completed', 'creationConfirmed': True, 'destinationSessionId': synthetic['ambiguous_rev'],
        })
        # Corrupt JSON & non-object JSON
        insert_run('bad-json', 's-bad', owner_id, 'completed', '{not valid')
        insert_run('bad-array', 's-bad', owner_id, 'completed', '[]')
        # Valid post-creation unknown run (deterministic UUID + creationConfirmed=True) -> MUST backfill
        insert_run('run-confirmed_unknown', 's-ok', owner_id, 'unknown', {
            'id': 'run-confirmed_unknown', 'scheduleId': 's-ok', 'sessionId': owner_id,
            'phase': 'unknown', 'creationConfirmed': True, 'destinationSessionId': synthetic['confirmed_unknown'],
        })
        sched_db.commit()
    finally:
        sched_db.close()
        app_db.close()

    return synthetic


async def _setup_preupgrade_scheduled_db(tmp_path, monkeypatch):
    app, runtime, now, owner_id = await fixture(tmp_path, monkeypatch, managed=True)
    try:
        await create(app, owner_id, now[0])
        dests = []
        seen_runs = set()
        for _ in range(3):
            now[0] += 61
            await app.schedules.tick()
            run = next(r for r in app.schedules.store.runs(owner_id) if r['id'] not in seen_runs)
            seen_runs.add(run['id'])
            dest_id = run['destinationSessionId']
            await finish(app, dest_id, run)
            dests.append((dest_id, run['id']))

        access_before = {d: app.access_mode.snapshot(app._session(d)) for d, _ in dests}

        extras = {}
        for label in ('human', 'human_wrong_uuid'):
            created = await app.dispatch(
                'session.create',
                {'title': f'Chat {label}', 'location': {'kind': 'managed'}, 'select': False},
            )
            extras[label] = created['sessionId']

        assert app.state['selectedSessionId'] == owner_id
        app._save()
        _strip_persisted_agent_created(app, [d for d, _ in dests])
    finally:
        await app.close()

    synthetic = _seed_corrupt_and_edge_runs(
        tmp_path / 'app' / 'schedules.sqlite3', tmp_path / 'app' / 'app.sqlite3', owner_id, extras
    )
    return owner_id, dests, extras, synthetic, access_before


async def test_legacy_scheduled_backfill_migration_atomicity_and_unmigrated_hydration(tmp_path, monkeypatch):
    owner_id, dests, extras, synthetic, access_before = await _setup_preupgrade_scheduled_db(tmp_path, monkeypatch)
    (dest1, _), (dest2, _), (dest_orphaned, orphaned_run_id) = dests

    # Delete dest_orphaned's schedule_runs row BEFORE v5 runs to test true unmigrated hydration fallback!
    sched_db = sqlite3.connect(str(tmp_path / 'app' / 'schedules.sqlite3'))
    try:
        sched_db.execute('DELETE FROM schedule_runs WHERE id=?', (orphaned_run_id,))
        sched_db.commit()
    finally:
        sched_db.close()

    db = sqlite3.connect(str(tmp_path / 'app' / 'app.sqlite3'))
    try:
        for sid in (dest1, dest2, dest_orphaned, synthetic['confirmed_unknown']):
            db.execute(
                "UPDATE history_local_rows SET agent_created=0, summary=json_remove(summary,'$.agentCreated') WHERE id=?",
                (sid,),
            )
        db.execute('DELETE FROM navigation_fact_versions WHERE version=5')
        db.commit()

        obs_before = dict(db.execute('SELECT collection, revision FROM history_observation_revisions').fetchall())
        layout_before = db.execute('SELECT revision FROM history_directory_layout WHERE version=1').fetchone()[0]
        obs_rows_before = {
            row[0]: row[1:]
            for row in db.execute(
                'SELECT id, sessions, attention, activity, navigation, workspace, root_navigation '
                'FROM history_observation_rows WHERE id IN (?,?,?)',
                (dest1, dest2, synthetic['confirmed_unknown']),
            ).fetchall()
        }
        summaries_before = dict(
            db.execute(
                'SELECT id, summary FROM history_local_rows WHERE id IN (?,?,?)',
                (dest1, dest2, synthetic['confirmed_unknown']),
            ).fetchall()
        )

        # Mid-migration failure rolls back flags, summaries, observation rows, revisions, and marker atomically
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
        assert dict(
            db.execute(
                'SELECT id, summary FROM history_local_rows WHERE id IN (?,?,?)',
                (dest1, dest2, synthetic['confirmed_unknown']),
            ).fetchall()
        ) == summaries_before
        assert {
            row[0]: row[1:]
            for row in db.execute(
                'SELECT id, sessions, attention, activity, navigation, workspace, root_navigation '
                'FROM history_observation_rows WHERE id IN (?,?,?)',
                (dest1, dest2, synthetic['confirmed_unknown']),
            ).fetchall()
        } == obs_rows_before

        # Late failure after revision updates (at marker insert) also rolls back completely
        db.execute(
            "CREATE TEMP TRIGGER fail_v5_marker BEFORE INSERT ON navigation_fact_versions "
            "WHEN NEW.version=5 BEGIN SELECT RAISE(ABORT, 'injected late v5 failure'); END"
        )
        with pytest.raises(sqlite3.IntegrityError, match='injected late v5 failure'):
            hd.refresh_scheduled_agent_created(db)
        db.execute('DROP TRIGGER fail_v5_marker')
        assert not db.execute('SELECT 1 FROM navigation_fact_versions WHERE version=5').fetchone()
        assert dict(db.execute('SELECT collection, revision FROM history_observation_revisions').fetchall()) == obs_before
        assert db.execute('SELECT revision FROM history_directory_layout WHERE version=1').fetchone()[0] == layout_before
        assert dict(
            db.execute(
                'SELECT id, summary FROM history_local_rows WHERE id IN (?,?,?)',
                (dest1, dest2, synthetic['confirmed_unknown']),
            ).fetchall()
        ) == summaries_before
        assert {
            row[0]: row[1:]
            for row in db.execute(
                'SELECT id, sessions, attention, activity, navigation, workspace, root_navigation '
                'FROM history_observation_rows WHERE id IN (?,?,?)',
                (dest1, dest2, synthetic['confirmed_unknown']),
            ).fetchall()
        } == obs_rows_before
        assert all(
            r[0] == 0
            for r in db.execute(
                'SELECT agent_created FROM history_local_rows WHERE id IN (?,?,?)',
                (dest1, dest2, synthetic['confirmed_unknown']),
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

        expected_flags = {
            dest1: 1,
            dest2: 1,
            synthetic['confirmed_unknown']: 1,
            dest_orphaned: 0,
            owner_id: 0,
            extras['human']: 0,
            extras['human_wrong_uuid']: 0,
            **{
                sid: 0
                for name, sid in synthetic.items()
                if name != 'confirmed_unknown'
            },
        }
        checked_ids = tuple(expected_flags)
        marks = ','.join('?' for _ in checked_ids)
        flags = dict(
            db.execute(f'SELECT id, agent_created FROM history_local_rows WHERE id IN ({marks})', checked_ids).fetchall()
        )
        assert flags == expected_flags

        for sid in (dest1, dest2, synthetic['confirmed_unknown']):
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
        # Orphaned destination (whose run row was deleted BEFORE v5) stayed dormant and unmigrated at startup
        assert reopened.db.execute(
            'SELECT agent_created FROM history_local_rows WHERE id=?', (dest_orphaned,)
        ).fetchone()[0] == 0
        assert all(s['id'] != dest_orphaned for s in reopened.state['sessions'])

        reopened.state['view']['navChatScope'] = 'all'
        reopened.state['view']['navShowAgentCreated'] = False
        recent_ids = {item['id'] for item in directory_chats(reopened.directory, reopened.state, section='recent')['items']}
        assert {owner_id, extras['human'], extras['human_wrong_uuid'], dest_orphaned} <= recent_ids
        assert dest1 not in recent_ids and dest2 not in recent_ids and synthetic['confirmed_unknown'] not in recent_ids

        # Admitting unmigrated dormant dest_orphaned exercises _backfill_scheduled_agent_created directly!
        admitted_orphaned = reopened._session(dest_orphaned)
        assert admitted_orphaned.get('agentCreated') is True
        assert is_agent_created(admitted_orphaned) is True
        reopened._save(session_ids={dest_orphaned})
        assert reopened.db.execute(
            'SELECT agent_created FROM history_local_rows WHERE id=?', (dest_orphaned,)
        ).fetchone()[0] == 1
        # Access mode & inherited scheduled authority remain completely unchanged
        for sid in (dest1, dest2, dest_orphaned):
            assert reopened.access_mode.snapshot(reopened._session(sid)) == access_before[sid]
    finally:
        await reopened.close()


def test_refresh_scheduled_agent_created_pagination_wal_readonly_and_missing_race(tmp_path, monkeypatch):
    # Missing schedules.sqlite3 creates no file and marks v5 cleanly
    missing_dir = tmp_path / 'missing'
    missing_dir.mkdir()
    db_missing = sqlite3.connect(str(missing_dir / 'app.sqlite3'))
    try:
        hd.initialize(db_missing, data_dir=missing_dir)
        assert db_missing.execute('SELECT 1 FROM navigation_fact_versions WHERE version=5').fetchone()
        assert not (missing_dir / 'schedules.sqlite3').exists()
    finally:
        db_missing.close()

    # Disappearance between is_file() and sqlite3.connect(mode=ro) returns empty without creating a file
    race_path = tmp_path / 'vanished-schedules.sqlite3'
    race_path.write_text('', encoding='utf-8')
    real_connect = hd.sqlite3.connect

    def vanish_before_connect(target, *args, **kwargs):
        if kwargs.get('uri') and 'mode=ro' in str(target):
            race_path.unlink(missing_ok=True)
        return real_connect(target, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(hd.sqlite3, 'connect', vanish_before_connect)
        assert list(hd._iter_schedule_runs(race_path)) == []
    assert not race_path.exists()

    # In-memory DB works cleanly
    mem = sqlite3.connect(':memory:')
    try:
        hd.initialize(mem)
        assert mem.execute('SELECT 1 FROM navigation_fact_versions WHERE version=5').fetchone()
    finally:
        mem.close()

    # >128 runs in a live WAL-mode schedules.sqlite3 paginate cleanly over a read-only handle
    paged_dir = tmp_path / 'paged'
    paged_dir.mkdir()
    sched_path = paged_dir / 'schedules.sqlite3'
    sched_db = sqlite3.connect(str(sched_path))
    app_db = sqlite3.connect(str(paged_dir / 'app.sqlite3'))
    try:
        hd.initialize(app_db, data_dir=paged_dir)
        app_db.execute('DELETE FROM navigation_fact_versions WHERE version=5')
        sched_db.execute('PRAGMA journal_mode=WAL')
        sched_db.execute(
            'CREATE TABLE schedule_runs(id TEXT PRIMARY KEY, schedule_id TEXT NOT NULL, '
            'session_id TEXT NOT NULL, due REAL NOT NULL, phase TEXT NOT NULL, value TEXT NOT NULL)'
        )
        expected_ids = []
        for idx in range(135):
            run_id = f'schedule:s1:run:{idx:04d}'
            dest_id = destination_session_id(run_id)
            if idx in (0, 127, 128, 134):
                _insert_directory_row(app_db, dest_id, session_kind='root', title=f'Run {idx}')
                expected_ids.append(dest_id)
            sched_db.execute(
                'INSERT INTO schedule_runs VALUES(?,?,?,?,?,?)',
                (run_id, 's1', 'owner-root', 1800000000.0 + idx, 'completed', json.dumps({
                    'id': run_id, 'scheduleId': 's1', 'sessionId': 'owner-root',
                    'phase': 'completed', 'creationConfirmed': True, 'destinationSessionId': dest_id,
                })),
            )
        sched_db.commit()
        app_db.commit()

        # Verify read-only URI handle rejects writes
        opened_handles = []

        def spy_connect(target, *args, **kwargs):
            conn = real_connect(target, *args, **kwargs)
            if kwargs.get('uri') and 'mode=ro' in str(target):
                with pytest.raises(sqlite3.OperationalError):
                    conn.execute('CREATE TABLE should_fail(x INT)')
                opened_handles.append(str(target))
            return conn

        with monkeypatch.context() as patch:
            patch.setattr(hd.sqlite3, 'connect', spy_connect)
            hd.refresh_scheduled_agent_created(app_db, data_dir=paged_dir)
        app_db.commit()
        assert len(opened_handles) == 1
        for sid in expected_ids:
            assert app_db.execute(
                'SELECT agent_created FROM history_local_rows WHERE id=?', (sid,)
            ).fetchone()[0] == 1
    finally:
        sched_db.close()
        app_db.close()
