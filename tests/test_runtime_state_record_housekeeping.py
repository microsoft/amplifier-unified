"""Regression tests for bounded CAS housekeeping compaction of legacy state_records(kind='runtime')."""
from __future__ import annotations

import json
import sqlite3
import time

import pytest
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


def test_compact_legacy_runtime_state_records_cursor_advances_across_clean_prefix_and_empty_id(tmp_path, monkeypatch):
    home = tmp_path / 'app'
    # Include empty-string ID (first in ORDER BY id), clean un-shrinkable prefix,
    # and trailing legacy rows at an exact batch boundary (total 6 rows, batch_size=2).
    _seed_db(
        home,
        {
            '': {'configuration.catalog': {'clean': True}},
            'a-clean-1': {'configuration.catalog': {'clean': True}},
            'b-legacy-1': _make_legacy_runtime(10, 70),
            'b-legacy-2': _make_legacy_runtime(10, 70),
            'c-legacy-3': _make_legacy_runtime(10, 70),
            'c-legacy-4': _make_legacy_runtime(10, 70),
        },
    )

    # Deterministic 1-batch-per-sweep budget: every second monotonic() call (the post-batch
    # deadline check) expires the sweep, INCLUDING batches with zero updates.
    call_count = [0]

    def one_batch_clock():
        call_count[0] += 1
        # Call 1 = pre-batch check (0.0 < 1.0), Call 2 = post-batch check (2.0 >= 1.0).
        return 0.0 if (call_count[0] % 2 == 1) else 2.0

    monkeypatch.setattr(hk.time, 'monotonic', one_batch_clock)

    cursor_file = home / hk._RUNTIME_RECORD_CURSOR_FILE

    # Sweep 1: scans '' and 'a-clean-1' (0 compacted), MUST persist cursor 'a-clean-1'.
    r1 = hk.compact_legacy_runtime_state_records(home, set(), deadline=1.0, batch_size=2)
    assert r1['removed'] == 0 and r1['moreWork'] is True
    assert cursor_file.is_file()
    assert hk._load_runtime_record_cursor(home) == 'a-clean-1'

    # Sweep 2: resumes after 'a-clean-1', compacts 'b-legacy-1' + 'b-legacy-2', persists cursor 'b-legacy-2'.
    r2 = hk.compact_legacy_runtime_state_records(home, set(), deadline=1.0, batch_size=2)
    assert r2['removed'] == 2 and r2['moreWork'] is True
    assert hk._load_runtime_record_cursor(home) == 'b-legacy-2'

    # Sweep 3: compacts 'c-legacy-3' + 'c-legacy-4' (exact batch boundary -> cursor 'c-legacy-4').
    r3 = hk.compact_legacy_runtime_state_records(home, set(), deadline=1.0, batch_size=2)
    assert r3['removed'] == 2 and r3['moreWork'] is True
    assert hk._load_runtime_record_cursor(home) == 'c-legacy-4'

    # Sweep 4: observes EOF after 'c-legacy-4' -> clears cursor and terminates.
    r4 = hk.compact_legacy_runtime_state_records(home, set(), deadline=1.0, batch_size=2)
    assert r4 == {'removed': 0, 'reclaimedBytes': 0, 'compactedBytes': 0, 'moreWork': False}
    assert not cursor_file.exists()

    # Empty-string cursor ID itself must load cleanly when batch_size=1 stops on ''.
    assert hk._save_runtime_record_cursor(home, '') is True
    assert hk._load_runtime_record_cursor(home) == ''
    assert hk._save_runtime_record_cursor(home, None) is True
    assert not cursor_file.exists()


def test_compact_legacy_runtime_state_records_symlink_guards(tmp_path):
    home = tmp_path / 'app'
    _seed_db(home, {'s1': _make_legacy_runtime(10, 70), 's2': _make_legacy_runtime(10, 70)})

    # Symlinked app.sqlite3 must fail closed without reading or modifying target.
    sym_home = tmp_path / 'sym'
    sym_home.mkdir()
    try:
        (sym_home / 'app.sqlite3').symlink_to(home / 'app.sqlite3')
    except OSError:
        pytest.skip('Platform does not permit creating symlinks in test environment')
    assert hk.compact_legacy_runtime_state_records(sym_home, set(), deadline=time.monotonic() + 5.0) == {
        'removed': 0, 'reclaimedBytes': 0, 'compactedBytes': 0, 'moreWork': False,
    }

    # Symlinked cursor destination must be refused without overwriting target or livelocking.
    outside = tmp_path / 'outside.json'
    outside.write_text('keep-me', encoding='utf-8')
    (home / hk._RUNTIME_RECORD_CURSOR_FILE).symlink_to(outside)
    assert hk._save_runtime_record_cursor(home, 's1') is False
    assert outside.read_text(encoding='utf-8') == 'keep-me'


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
