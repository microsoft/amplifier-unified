"""Regression tests for test_queue index/idle-DB avoidance and lease renewal throttling."""
from __future__ import annotations

import asyncio
from contextlib import closing
import json
import sqlite3
import pytest

from amplifier_scheduling import ScheduleStore
from amplifier_web import task_resources
from amplifier_web.observation_store import LEASE_TTL, ObservationStore
from amplifier_web.service import AppService
from amplifier_web.test_queue import ACTION, ACTIVE_PAGE_SQL, ACTIVE_STATUSES
from test_service import Runtime


@pytest.fixture
async def service(tmp_path):
    svc = AppService(tmp_path, Runtime(), workspace=tmp_path)
    yield svc
    await svc.close()


def _insert_test_command(service, identity, status, *, backend_key='docker:local', sid='sess-1', resource='res-1'):
    receipt = {
        'accepted': True,
        'commandAction': ACTION,
        'requestId': identity,
        'senderSessionId': sid,
        'subscription': {'status': 'disabled', 'open': False},
        'job': {
            'id': identity,
            'status': status,
            'backendKey': backend_key,
            'resourceId': resource,
            'attempt': 0,
        },
    }
    service.db.execute(
        'INSERT INTO commands(id, fingerprint, receipt) VALUES(?, ?, ?)',
        (identity, f'fp-{identity}', json.dumps(receipt)),
    )


async def test_active_page_uses_workspace_test_queue_index_and_rotates_all_active_statuses(service):
    plan = service.db.execute(
        'EXPLAIN QUERY PLAN ' + ACTIVE_PAGE_SQL, (0,) * len(ACTIVE_STATUSES)
    ).fetchall()
    details = [row[3] for row in plan]
    assert sum('workspace_test_queue' in line for line in details) == len(ACTIVE_STATUSES)
    assert not any('SCAN commands' in line or 'configuration_grants' in line for line in details)

    # Insert >64 active rows spanning all 5 active statuses interleaved with terminal rows.
    expected_ids = []
    for index in range(70):
        status = ACTIVE_STATUSES[index % len(ACTIVE_STATUSES)]
        identity = f'active-{index:03d}'
        _insert_test_command(service, identity, status)
        expected_ids.append(identity)
        if index % 3 == 0:
            _insert_test_command(service, f'done-{index:03d}', 'completed')
    service.db.commit()

    page1 = service.test_queue.active_page()
    page2 = service.test_queue.active_page()
    assert len(page1) == 64
    assert len(page2) == 6
    assert [row['requestId'] for row in page1 + page2] == expected_ids

    # Next call hits end of table, wraps cursor to 0, and returns page 1 again.
    wrapped = service.test_queue.active_page()
    assert [row['requestId'] for row in wrapped] == expected_ids[:64]


async def test_idle_tick_skips_reservations_db_and_task_resources_sets_mmap(service, tmp_path, monkeypatch):
    # Probe effective mmap_size supported by this SQLite build for 64 MiB.
    with closing(sqlite3.connect(tmp_path / 'probe.sqlite3')) as probe:
        expected_mmap = probe.execute('PRAGMA mmap_size=67108864').fetchone()
    with closing(task_resources.connect(tmp_path / 'res-home')) as db:
        assert db.execute('PRAGMA temp_store').fetchone()[0] == 2  # MEMORY
        if expected_mmap is not None:
            assert db.execute('PRAGMA mmap_size').fetchone() == expected_mmap

    # Suppress reservation maintenance's 30s background probe so only test_queue.tick() is measured.
    async def noop_reservations():
        return None
    monkeypatch.setattr(service.test_queue.reservations, 'tick', noop_reservations)

    connect_calls = 0
    original_connect = task_resources.connect
    def spy_connect(home):
        nonlocal connect_calls
        connect_calls += 1
        return original_connect(home)
    monkeypatch.setattr(task_resources, 'connect', spy_connect)

    # Idle tick with 0 'starting' jobs must not open reservations.sqlite3.
    await service.test_queue.tick()
    assert connect_calls == 0

    # With a 'starting' job present, tick() opens reservations.sqlite3 once to check admission.
    _insert_test_command(service, 'starting-1', 'starting')
    service.db.commit()
    monkeypatch.setattr(service.test_queue, 'active_page', lambda: [])
    await service.test_queue.tick()
    assert connect_calls == 1


async def test_schedules_tick_throttles_idle_lease_writes_and_renews_full_window_for_due_work(service, monkeypatch):
    now = [100.0]
    service.schedules.clock = lambda: now[0]
    store = service.schedules.store

    # Initial idle tick acquires the 30s lease.
    await service.schedules.tick()
    changes_after_acquire = store.db.total_changes
    assert store.db.execute('SELECT owner, expires FROM scheduler_lease WHERE id=1').fetchone() == (store.owner, 130.0)

    # While >15s remain, idle ticks skip writing the lease row.
    now[0] = 114.0
    await service.schedules.tick()
    assert store.db.total_changes == changes_after_acquire
    assert store.db.execute('SELECT expires FROM scheduler_lease WHERE id=1').fetchone()[0] == 130.0

    # Once <=15s remain, idle tick renews the lease.
    now[0] = 115.0
    await service.schedules.tick()
    assert store.db.total_changes == changes_after_acquire + 1
    assert store.db.execute('SELECT expires FROM scheduler_lease WHERE id=1').fetchone()[0] == 145.0

    # Backward wall-clock step (expires > now + 30) clamps immediately back to now + 30.
    changes_before_backstep = store.db.total_changes
    now[0] = 100.0
    await service.schedules.tick()
    assert store.db.total_changes == changes_before_backstep + 1
    assert store.db.execute('SELECT expires FROM scheduler_lease WHERE id=1').fetchone()[0] == 130.0

    # Due work arriving right before the 15s idle threshold (14s elapsed) MUST renew
    # to the full 30s window before _run_due starts, preserving the full 20s margin
    # before _renew_lease's first 10s tick.
    now[0] = 114.0
    store.put({
        'id': 'sched-due', 'sessionId': 'sess-1', 'status': 'active',
        'nextDue': 114.0, 'revision': 1,
    })
    observed_expires = []
    async def fake_run_due(due):
        assert [row['id'] for row in due] == ['sched-due']
        observed_expires.append(store.db.execute('SELECT expires FROM scheduler_lease WHERE id=1').fetchone()[0])
        # Simulate a 17s event-loop stall before renewal: lease must still be owned!
        now[0] = 131.0
        assert store.owns(now[0]) is True
        assert store.renew(now[0]) is True
    monkeypatch.setattr(service.schedules, '_run_due', fake_run_due)
    await service.schedules.tick()
    assert observed_expires == [144.0]

    # Competing owner takeover after expiry is immediately observed on the next tick.
    peer = ScheduleStore(service.data_dir / 'schedules.sqlite3', owner='other-host')
    try:
        now[0] = 200.0
        assert peer.acquire(now[0], ttl=30) is True
        ran_after_loss = False
        async def fail_if_called(due):
            nonlocal ran_after_loss
            ran_after_loss = True
        monkeypatch.setattr(service.schedules, '_run_due', fail_if_called)
        now[0] = 205.0
        await service.schedules.tick()
        assert ran_after_loss is False
    finally:
        peer.close()


def test_observation_store_acquire_throttles_idle_writes_and_claim_refreshes_full_lease(tmp_path):
    path = tmp_path / 'observations.sqlite3'
    store_a = ObservationStore(path)
    store_b = ObservationStore(path)
    try:
        assert store_a.acquire(100.0) is True
        changes_after_acquire = store_a.db.total_changes
        assert store_a.db.execute('SELECT owner, until FROM observation_lease WHERE id=1').fetchone() == (store_a.owner, 100.0 + LEASE_TTL)

        # Within first half of 60s TTL (>30s remaining), repeat acquire does no write.
        assert store_a.acquire(129.99) is True
        assert store_a.db.total_changes == changes_after_acquire
        assert store_a.db.execute('SELECT until FROM observation_lease WHERE id=1').fetchone()[0] == 160.0

        # Claiming a due watch immediately after a near-threshold throttled acquire
        # refreshes the lease to a full 60s window so a 30.5s read commits cleanly.
        with store_a.transaction():
            store_a.put('watch', {
                'id': 'w-1', 'sessionId': 's-1', 'status': 'active', 'revision': 1,
                'sequence': 0, 'nextDue': 125.0, 'intervalSeconds': 60, 'expiresAt': 500.0,
                'terminalWhen': ['done'],
            })
        run = store_a.claim('w-1', 130.01)
        assert run is not None
        assert store_a.db.execute('SELECT until FROM observation_lease WHERE id=1').fetchone()[0] == pytest.approx(130.01 + LEASE_TTL)
        committed = store_a.commit(run, {
            'status': 'done', 'semanticKey': 'k-1', 'observedAt': 160.5, 'summary': 'ok',
        }, 160.5)
        assert committed is True
        assert store_a.get('run', run['id'])['phase'] == 'done'

        # Once <=30s remain on an idle acquire, acquire renews the lease.
        changes_before_renew = store_a.db.total_changes
        assert store_a.acquire(160.01) is True
        assert store_a.db.total_changes == changes_before_renew + 1
        assert store_a.db.execute('SELECT until FROM observation_lease WHERE id=1').fetchone()[0] == pytest.approx(160.01 + LEASE_TTL)

        # Backward wall-clock jump (until > now + 60) immediately clamps lease to now + 60.
        changes_before_backstep = store_a.db.total_changes
        assert store_a.acquire(100.0) is True
        assert store_a.db.total_changes == changes_before_backstep + 1
        assert store_a.db.execute('SELECT until FROM observation_lease WHERE id=1').fetchone()[0] == 160.0

        # Another owner is blocked while live, takes over on expiry, and recovers reading runs.
        with store_a.transaction():
            store_a.put('run', {'id': 'run-1', 'watchId': 'w-1', 'sessionId': 's-1', 'phase': 'reading', 'updatedAt': 100.0})
        assert store_b.acquire(150.0) is False
        assert store_b.acquire(160.0) is True
        assert store_b.get('run', 'run-1')['phase'] == 'abandoned_read'
        assert store_a.acquire(161.0) is False
    finally:
        store_a.close()
        store_b.close()


async def test_idle_schedules_and_observations_loops_zero_sqlite_writes_and_wake_on_new_work(service, monkeypatch):
    now = [100.0]
    service.schedules.clock = lambda: now[0]
    service.observations.clock = lambda: now[0]
    sched_store = service.schedules.store
    obs_store = service.observations.store

    # Warm initial idle pass acquires leases once and records idle stamps.
    await service.schedules.tick()
    await service.observations.tick()
    assert service.schedules._can_skip_idle_tick() is True
    assert service.observations._can_skip_idle_wake() is True

    sched_changes = sched_store.db.total_changes
    obs_changes = obs_store.db.total_changes
    sched_ticks = 0
    obs_ticks = 0
    orig_sched_tick = service.schedules.tick
    orig_obs_tick = service.observations.tick

    async def spy_sched_tick():
        nonlocal sched_ticks
        sched_ticks += 1
        return await orig_sched_tick()

    async def spy_obs_tick():
        nonlocal obs_ticks
        obs_ticks += 1
        return await orig_obs_tick()

    monkeypatch.setattr(service.schedules, 'tick', spy_sched_tick)
    monkeypatch.setattr(service.observations, 'tick', spy_obs_tick)

    # Simulate 5 minutes (150 x 2s ticks) well past both 30s and 60s lease TTLs.
    for step in range(1, 151):
        now[0] = 100.0 + step * 2.0
        service.observations.wake()
        if not service.schedules._can_skip_idle_tick():
            await service.schedules.tick()
        if service.observations.pending is not None:
            await service.observations.pending
    assert sched_ticks == 0
    assert obs_ticks == 0
    assert sched_store.db.total_changes == sched_changes
    assert obs_store.db.total_changes == obs_changes

    # Adding an active schedule with future nextDue invalidates idle stamp immediately,
    # caches nextDue without repeating writes while clock < nextDue, and wakes at nextDue.
    sched_store.put({
        'id': 'sched-future', 'sessionId': 'sess-1', 'status': 'active',
        'nextDue': 500.0, 'revision': 1,
    })
    assert service.schedules._can_skip_idle_tick() is False
    await service.schedules.tick()
    assert sched_ticks == 1
    assert service.schedules._can_skip_idle_tick() is True
    changes_before_due = sched_store.db.total_changes
    now[0] = 499.0
    assert service.schedules._can_skip_idle_tick() is True
    assert sched_store.db.total_changes == changes_before_due
    now[0] = 500.0
    assert service.schedules._can_skip_idle_tick() is False

    # External connection write to schedules.sqlite3 invalidates via PRAGMA data_version.
    now[0] = 450.0
    await service.schedules.tick()
    assert service.schedules._can_skip_idle_tick() is True
    peer_sched = ScheduleStore(service.data_dir / 'schedules.sqlite3', owner='peer-host')
    try:
        peer_sched.put({
            'id': 'sched-peer', 'sessionId': 'sess-2', 'status': 'paused',
            'nextDue': None, 'revision': 1,
        })
    finally:
        peer_sched.close()
    assert service.schedules._can_skip_idle_tick() is False

    # External connection write to observations.sqlite3 invalidates via PRAGMA data_version.
    peer_obs = ObservationStore(service.data_dir / 'observations.sqlite3')
    try:
        with peer_obs.transaction():
            peer_obs.put('watch', {
                'id': 'w-ext', 'sessionId': 's-1', 'status': 'paused', 'revision': 1,
            })
    finally:
        peer_obs.close()
    assert service.observations._can_skip_idle_wake() is False
    service.observations.wake()
    assert service.observations.pending is not None
    await service.observations.pending
    assert obs_ticks == 1
    assert service.observations._can_skip_idle_wake() is True


async def test_idle_test_queue_reservation_maintenance_and_external_returns_zero_work(service, monkeypatch):
    # 1. ExternalReturns skips idle ticks (total_changes == 0) and wakes on DB writes or due_at.
    now = [1000.0]
    service.external_returns.clock = lambda: now[0]
    await service.external_returns.tick()
    assert service.external_returns._can_skip_idle_tick() is True
    changes_before = service.db.total_changes
    for step in range(1, 20):
        now[0] = 1000.0 + step * 5.0
        assert service.external_returns._can_skip_idle_tick() is True
    assert service.db.total_changes == changes_before

    # Insert a future pending requested return; wakes immediately, caches min(due_at), wakes at due_at.
    service.db.execute(
        """INSERT INTO external_requested_returns
           (id, session_id, participant_id, participant_label, request_id, fingerprint,
            purpose, due_at, created_at, updated_at, interruption_revision, status)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        ('ret-1', 'sess-1', 'p-1', 'Peer', 'req-1', 'fp-1', 'check', 1500.0, 1000.0, 1000.0, 0, 'pending'),
    )
    service.db.commit()
    assert service.external_returns._can_skip_idle_tick() is False
    await service.external_returns.tick()
    assert service.external_returns._can_skip_idle_tick() is True
    now[0] = 1499.0
    assert service.external_returns._can_skip_idle_tick() is True
    now[0] = 1500.0
    assert service.external_returns._can_skip_idle_tick() is False

    # 2. TestQueue skips idle ticks and wakes on commands write or test-runners.json change.
    await service.test_queue.tick()
    assert service.test_queue._can_skip_idle_tick() is True
    changes_tq = service.db.total_changes
    assert service.test_queue._can_skip_idle_tick() is True
    assert service.db.total_changes == changes_tq

    # Creating test-runners.json invalidates TestQueue idle stamp.
    runners_file = service.data_dir / 'test-runners.json'
    runners_file.write_text(json.dumps({'version': 1, 'runners': [], 'enrollments': []}))
    runners_file.chmod(0o600)
    assert service.test_queue._can_skip_idle_tick() is False
    await service.test_queue.tick()
    assert service.test_queue._can_skip_idle_tick() is True

    # Non-zero cursor must NOT record an idle stamp (prevents missing rows before cursor).
    service.test_queue.active_cursor = 5
    monkeypatch.setattr(service.test_queue, 'active_page', lambda: [])
    await service.test_queue.tick()
    assert service.test_queue._can_skip_idle_tick() is False
    service.test_queue.active_cursor = 0

    # 3. ReservationMaintenance skips missing ledger without creating reservations.sqlite3,
    # and opens an existing empty ledger read-only once then skips repeat ticks.
    res_target = service.data_dir / 'workspace-resources' / 'reservations.sqlite3'
    assert not res_target.exists()
    maint = service.test_queue.reservations
    maint.next_due = 0
    await maint.tick()
    assert not res_target.exists()
    assert maint._empty_stamp == 'missing'

    # Create an empty canonical ledger, verify observe_one runs once read-only then skips.
    with closing(task_resources.connect(service.data_dir)) as db:
        db.commit()
    observe_calls = 0
    orig_observe = maint.observe_one

    def spy_observe(guard):
        nonlocal observe_calls
        observe_calls += 1
        return orig_observe(guard)

    monkeypatch.setattr(maint, 'observe_one', spy_observe)
    maint.next_due = 0
    await maint.tick()
    assert observe_calls == 1
    assert maint._empty_stamp not in (None, 'missing')

    # Subsequent due ticks must skip spawning observe_one completely while file is unchanged.
    for _ in range(5):
        maint.next_due = 0
        await maint.tick()
    assert observe_calls == 1

    # Modifying reservations.sqlite3 invalidates _empty_stamp and triggers re-observation.
    with closing(task_resources.connect(service.data_dir)) as db:
        db.execute(
            "INSERT INTO allocations VALUES(?,?,?,?,?)",
            ('alloc-1', 'sess-1', 'active', json.dumps({'id': 'alloc-1', 'sessionId': 'sess-1', 'status': 'active'}), 'k'),
        )
        db.commit()
    maint.next_due = 0
    await maint.tick()
    assert observe_calls == 2


async def test_client_views_canvas_resolve_and_storage_cleanup_skip_noop_sqlite_writes(service):
    from amplifier_web import storage_cleanup
    from amplifier_web.errors import AppError

    # 1. Attaching a brand-new client initializes attachmentDraftId up front so
    # browser_state() reads do not mutate the client view (has_unsaved_changes stays False).
    service.clients.attach('client-perf-1')
    service._state['clientViewsMigrated'] = True
    service.clients.save()
    service.db.commit()
    assert 'client-perf-1' not in service.clients.dirty

    # Warm one-time shell appearance record, then pin zero SQLite writes on repeated reads/saves.
    with service.clients.bind('client-perf-1'):
        state = service.browser_state()
        assert state['attachmentDraftId']
        assert service.clients.has_unsaved_changes() is False

    changes_before = service.db.total_changes
    with service.clients.bind('client-perf-1'):
        assert service.browser_state()['attachmentDraftId'] == state['attachmentDraftId']
        assert service.clients.has_unsaved_changes() is False

        # 2. CanvasViews.resolve('primary') 404 without a selected artifact must not
        # mutate the client view when primaryBinding is already absent/None.
        with pytest.raises(AppError) as exc_info:
            service.canvas_views.resolve('primary')
        assert exc_info.value.status == 404
        assert service.clients.has_unsaved_changes() is False

    # 3. No-op ClientViews.save() (even when clientViewsMigrated is True and client
    # is re-attached/false-dirty) must execute ZERO SQLite writes (total_changes == 0).
    service.clients.attach('client-perf-1')
    assert 'client-perf-1' in service.clients.dirty
    service.clients.save()
    service.db.commit()
    assert service.db.total_changes == changes_before
    assert 'client-perf-1' not in service.clients.dirty

    # 4. storage_cleanup.store() skips identical rewrites (total_changes == 0),
    # leaves no open transaction, allows immediate concurrent writes, and persists updates.
    storage_cleanup.store(service, 'storage-cleanup-test-key', {'phase': 'ok', 'count': 1})
    changes_after_first = service.db.total_changes
    storage_cleanup.store(service, 'storage-cleanup-test-key', {'phase': 'ok', 'count': 1})
    assert service.db.total_changes == changes_after_first
    assert service.db.in_transaction is False
    with closing(sqlite3.connect(service.data_dir / 'app.sqlite3', timeout=1)) as peer:
        peer.execute("INSERT INTO commands VALUES('peer-check', 'fp', '{}')")
        peer.commit()
    storage_cleanup.store(service, 'storage-cleanup-test-key', {'phase': 'ok', 'count': 2})
    assert service.db.total_changes == changes_after_first + 1
    assert service.db.in_transaction is False


async def test_concurrent_peer_writes_during_idle_detection_never_poison_idle_cache(service, monkeypatch):
    # 1. Schedules: peer commits a due schedule between store.list() and final stamp capture.
    now = [100.0]
    service.schedules.clock = lambda: now[0]
    orig_list = service.schedules.store.list
    injected_sched = [False]

    def list_with_peer_write():
        rows = orig_list()
        if not injected_sched[0]:
            injected_sched[0] = True
            peer = ScheduleStore(service.data_dir / 'schedules.sqlite3', owner='peer-sched')
            try:
                peer.put({
                    'id': 'sched-race', 'sessionId': 'sess-1', 'status': 'active',
                    'nextDue': 90.0, 'revision': 1,
                })
            finally:
                peer.close()
        return rows

    monkeypatch.setattr(service.schedules.store, 'list', list_with_peer_write)
    await service.schedules.tick()
    assert injected_sched[0] is True
    assert service.schedules._can_skip_idle_tick() is False

    # 2. Observations: peer commits an active watch between exists() checks and final stamp capture.
    orig_exists = service.observations.store.exists
    injected_obs = [False]

    def exists_with_peer_write(kind, **filters):
        res = orig_exists(kind, **filters)
        if kind == 'watch' and not injected_obs[0]:
            injected_obs[0] = True
            peer = ObservationStore(service.data_dir / 'observations.sqlite3')
            try:
                with peer.transaction():
                    peer.put('watch', {
                        'id': 'w-race', 'sessionId': 's-1', 'status': 'active', 'revision': 1,
                    })
            finally:
                peer.close()
        return res

    monkeypatch.setattr(service.observations.store, 'exists', exists_with_peer_write)
    await service.observations.tick()
    assert injected_obs[0] is True
    assert service.observations._can_skip_idle_wake() is False

    # 3. ExternalReturns: peer commits a pending return between min(due_at) read and final stamp capture.
    service.external_returns.clock = lambda: 1000.0
    orig_db_stamp = service.external_returns._db_stamp
    stamp_calls = [0]

    def stamp_with_peer_write():
        stamp_calls[0] += 1
        if stamp_calls[0] == 2:
            with closing(sqlite3.connect(service.data_dir / 'app.sqlite3', timeout=2)) as peer:
                peer.execute(
                    """INSERT INTO external_requested_returns
                       (id, session_id, participant_id, participant_label, request_id, fingerprint,
                        purpose, due_at, created_at, updated_at, interruption_revision, status)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    ('ret-race', 'sess-1', 'p-1', 'Peer', 'req-race', 'fp-race', 'check', 900.0, 900.0, 900.0, 0, 'pending'),
                )
                peer.commit()
        return orig_db_stamp()

    monkeypatch.setattr(service.external_returns, '_db_stamp', stamp_with_peer_write)
    await service.external_returns.tick()
    assert stamp_calls[0] == 2
    assert service.external_returns._can_skip_idle_tick() is False


async def test_observation_idle_probe_error_never_blocks_scheduled_work(service, monkeypatch):
    # Warm observation idle cache, then inject a persistent SQLite OperationalError into _db_stamp.
    await service.observations.tick()
    assert service.observations._idle_stamp is not None

    def fail_probe():
        raise sqlite3.OperationalError('database is locked')

    monkeypatch.setattr(service.observations, '_db_stamp', fail_probe)
    obs_ticks = []
    async def spy_obs_tick():
        obs_ticks.append(True)
    monkeypatch.setattr(service.observations, 'tick', spy_obs_tick)

    # Insert a due schedule and run one iteration of Schedules.loop() end-to-end.
    service.schedules.clock = lambda: 100.0
    service.schedules.store.put({
        'id': 'sched-isolated', 'sessionId': 'sess-1', 'status': 'active',
        'nextDue': 90.0, 'revision': 1,
    })
    ran_due = []
    async def capture_due(due):
        ran_due.extend(row['id'] for row in due)
        service.closed = True
    monkeypatch.setattr(service.schedules, '_run_due', capture_due)
    async def no_sleep(_seconds):
        service.closed = True
    monkeypatch.setattr('amplifier_web.schedules.asyncio.sleep', no_sleep)

    await service.schedules.loop()
    assert service.observations._idle_stamp is None
    assert obs_ticks == [True]
    assert ran_due == ['sched-isolated']
    assert 'scheduleError' not in service.state
    if service.observations.pending is not None:
        await service.observations.pending
