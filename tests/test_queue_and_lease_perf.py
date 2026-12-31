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
