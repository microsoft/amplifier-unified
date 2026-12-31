"""Regression tests for bounded CAS housekeeping compaction of legacy state_records(kind='runtime')."""
from __future__ import annotations

import json
import sqlite3
import time

from amplifier_web import app_housekeeping as hk


def _make_legacy_runtime(n_history: int = 40, n_changes: int = 120) -> dict:
    return {
        'task.get': {
            'continuationSupported': True,
            'continuity': {'status': 'ready'},
            'goal': {'summary': 'ship perf'},
            'history': [{'role': 'user', 'text': f'turn-{i}' * 20} for i in range(n_history)],
            'task': {
                'id': 't-1',
                'status': 'completed',
                'goalState': {'huge': 'G' * 4000},
                'originalObjective': 'O' * 4000,
                'changes': [
                    {'status': 'working', 'note': 'N' * 80, 'extra': i}
                    for i in range(n_changes)
                ],
            },
        },
        'capacity.read': {'available': True},
    }


def _seed_db(home, rows: dict[str, dict], *, other_rows: list[tuple[str, str, str]] = ()):
    home.mkdir(parents=True, exist_ok=True)
    db_path = home / 'app.sqlite3'
    con = sqlite3.connect(db_path)
    try:
        con.execute('PRAGMA journal_mode=WAL')
        con.execute(
            "CREATE TABLE state_records ("
            "kind TEXT NOT NULL CHECK(kind IN ('session','runtime','revision','global')), "
            "id TEXT NOT NULL, value TEXT NOT NULL, PRIMARY KEY(kind, id))"
        )
        con.execute('CREATE TABLE commands (id TEXT PRIMARY KEY, fingerprint TEXT NOT NULL, receipt TEXT NOT NULL)')
        con.execute("INSERT INTO commands VALUES ('cmd-1', 'fp-1', '{}')")
        for sid, payload in rows.items():
            con.execute("INSERT INTO state_records VALUES ('runtime', ?, ?)", (sid, json.dumps(payload)))
        for kind, ident, val in other_rows:
            con.execute('INSERT INTO state_records VALUES (?, ?, ?)', (kind, ident, val))
        con.commit()
    finally:
        con.close()
    return db_path


def test_compact_legacy_runtime_state_records_compacts_inactive_preserves_active_and_idempotent(tmp_path):
    home = tmp_path / 'app'
    legacy_a = _make_legacy_runtime(40, 120)
    legacy_active = _make_legacy_runtime(30, 90)
    already_clean = {'configuration.catalog': {'models': ['a', 'b']}}
    db_path = _seed_db(
        home,
        {
            'sess-a': legacy_a,
            'sess-active': legacy_active,
            'sess-clean': already_clean,
        },
        other_rows=[('session', 'sess-a', json.dumps({'id': 'sess-a', 'title': 'Keep'}))],
    )

    # Fail closed when active_session_ids is None.
    assert hk.compact_legacy_runtime_state_records(home, None) == {
        'removed': 0, 'reclaimedBytes': 0, 'compactedBytes': 0, 'moreWork': False,
    }

    res = hk.compact_legacy_runtime_state_records(home, {'sess-active'})
    assert res['removed'] == 1
    assert res['reclaimedBytes'] == 0  # SQLite internal compaction must not inflate OS removedFileBytes.
    assert res['compactedBytes'] > 10_000
    assert res['moreWork'] is False

    with sqlite3.connect(db_path) as con:
        compacted_a = json.loads(
            con.execute("SELECT value FROM state_records WHERE kind='runtime' AND id='sess-a'").fetchone()[0]
        )
        untouched_active = json.loads(
            con.execute("SELECT value FROM state_records WHERE kind='runtime' AND id='sess-active'").fetchone()[0]
        )
        untouched_clean = json.loads(
            con.execute("SELECT value FROM state_records WHERE kind='runtime' AND id='sess-clean'").fetchone()[0]
        )
        assert con.execute('SELECT COUNT(*) FROM commands').fetchone()[0] == 1
        assert json.loads(
            con.execute("SELECT value FROM state_records WHERE kind='session' AND id='sess-a'").fetchone()[0]
        ) == {'id': 'sess-a', 'title': 'Keep'}

    assert 'history' not in compacted_a['task.get']
    assert compacted_a['task.get']['historyCount'] == 40
    assert 'goalState' not in compacted_a['task.get']['task']
    assert 'originalObjective' not in compacted_a['task.get']['task']
    assert compacted_a['task.get']['task']['originalObjectiveAvailable'] is True
    assert compacted_a['task.get']['task']['changeCount'] == 120
    assert len(compacted_a['task.get']['task']['changes']) == 64
    assert compacted_a['capacity.read'] == {'available': True}
    assert untouched_active == legacy_active
    assert untouched_clean == already_clean

    # Second sweep is a pure zero-write idempotent no-op.
    res2 = hk.compact_legacy_runtime_state_records(home, {'sess-active'})
    assert res2 == {'removed': 0, 'reclaimedBytes': 0, 'compactedBytes': 0, 'moreWork': False}


def test_compact_legacy_runtime_state_records_cas_preserves_concurrent_writer(tmp_path, monkeypatch):
    home = tmp_path / 'app'
    db_path = _seed_db(home, {'sess-race': _make_legacy_runtime(25, 80)})

    # Simulate a concurrent writer updating sess-race right after the read-only scan finishes
    # and before the CAS UPDATE runs.
    from amplifier_web import session_projection

    real_compact = session_projection.compact_persisted_runtime_control
    raced_payload = json.dumps({'configuration.catalog': {'newer': True}, 'version': 2})
    fired = [False]

    def race_during_compact(obj):
        out = real_compact(obj)
        if not fired[0]:
            fired[0] = True
            with sqlite3.connect(db_path) as writer:
                writer.execute(
                    "UPDATE state_records SET value=? WHERE kind='runtime' AND id='sess-race'",
                    (raced_payload,),
                )
                writer.commit()
        return out

    monkeypatch.setattr(session_projection, 'compact_persisted_runtime_control', race_during_compact)
    res = hk.compact_legacy_runtime_state_records(home, set())
    assert res == {'removed': 0, 'reclaimedBytes': 0, 'compactedBytes': 0, 'moreWork': False}

    with sqlite3.connect(db_path) as con:
        stored = con.execute("SELECT value FROM state_records WHERE kind='runtime' AND id='sess-race'").fetchone()[0]
    assert stored == raced_payload


def test_compact_legacy_runtime_state_records_resumable_cursor_and_symlink_guard(tmp_path, monkeypatch):
    home = tmp_path / 'app'
    _seed_db(home, {f'sess-{i:02d}': _make_legacy_runtime(10, 70) for i in range(5)})

    # Expire deadline after every 2-row batch to prove cursor resumes across sweeps and clears on finish.
    fake_clock = [100.0]
    monkeypatch.setattr(hk.time, 'monotonic', lambda: fake_clock[0])
    real_connect = sqlite3.connect

    def advance_on_write_connect(target, *args, **kwargs):
        conn = real_connect(target, *args, **kwargs)
        if not kwargs.get('uri'):
            fake_clock[0] += 10.0
        return conn

    monkeypatch.setattr(hk.sqlite3, 'connect', advance_on_write_connect)

    total = 0
    sweeps = 0
    for _ in range(10):
        sweeps += 1
        r = hk.compact_legacy_runtime_state_records(
            home, set(), deadline=fake_clock[0] + 5.0, batch_size=2,
        )
        total += r['removed']
        if not r['moreWork']:
            break
    assert total == 5
    assert sweeps >= 3
    assert not (home / hk._RUNTIME_RECORD_CURSOR_FILE).exists()

    # Symlinked app.sqlite3 must fail closed without reading or modifying target.
    sym_home = tmp_path / 'sym'
    sym_home.mkdir()
    (sym_home / 'app.sqlite3').symlink_to(home / 'app.sqlite3')
    assert hk.compact_legacy_runtime_state_records(sym_home, set(), deadline=time.monotonic() + 5.0) == {
        'removed': 0, 'reclaimedBytes': 0, 'compactedBytes': 0, 'moreWork': False,
    }


def test_run_sync_includes_legacy_runtime_state_records_category(tmp_path):
    home = tmp_path / 'app'
    shared = tmp_path / 'shared'
    shared.mkdir()
    _seed_db(home, {'sess-1': _make_legacy_runtime(20, 80)})

    summary = hk.run_sync(
        home,
        shared_home=shared,
        protected_releases=set(),
        referenced_runtimes=set(),
        active_generation=None,
        known_session_ids={'sess-1'},
        active_session_ids=set(),
        working_edit_sessions=set(),
        process_text='',
    )
    cat = summary['categories']['legacyRuntimeStateRecords']
    assert cat['removed'] == 1
    assert cat['reclaimedBytes'] == 0
    assert cat['compactedBytes'] > 5000
    assert cat['moreWork'] is False
    assert summary['reclaimedBytes'] == 0
