"""Tests for worktreeHandoffs/worktreeInspection dedup, receipt caching, and task/runtimeControl compaction."""
from __future__ import annotations

import copy
import json
import os
import sqlite3
from pathlib import Path
from types import SimpleNamespace

from amplifier_worktrees.git import digest as worktree_digest

from amplifier_web import (
    browser_demand,
    navigation_waiting,
    session_projection,
    state_records,
    task_binding,
)
from amplifier_web.session_projection import (
    PERSISTED_TASK_CHANGES_LIMIT,
    compact_persisted_runtime_control,
    compact_persisted_task,
    compact_preserved,
    compact_worktree_handoff,
    compact_worktree_inspection,
)
from amplifier_web.workspace_work_invocation import WorkInvocation
from amplifier_web.worktrees import Worktrees


def test_compact_preserved_and_worktree_handoff_idempotent():
    ids = [f'msg-{i:04d}' for i in range(5000)]
    legacy = {
        'id': 'h-1',
        'sessionId': 's-1',
        'phase': 'applied',
        'preserved': {'messageIds': ids, 'taskId': 't-1'},
    }
    raw_before = copy.deepcopy(legacy)
    compacted = compact_worktree_handoff(legacy)
    assert legacy == raw_before
    assert 'messageIds' not in compacted['preserved']
    assert compacted['preserved'] == {
        'messageCount': 5000,
        'messageDigest': worktree_digest(ids),
        'taskId': 't-1',
    }
    assert compact_worktree_handoff(compacted) == compacted
    assert compact_preserved(compacted['preserved']) is compacted['preserved']


def test_compact_worktree_inspection_strips_only_handoffs():
    inspection = {
        'currentHost': {'id': 'h1'},
        'repository': {'root': '/repo', 'sourceRevision': 'abc'},
        'repositorySelection': '/repo',
        'items': [{'id': 'wt-1'}],
        'handoffs': [{'id': 'h-1', 'preserved': {'messageIds': ['m1'] * 100}}],
    }
    before = copy.deepcopy(inspection)
    compacted = compact_worktree_inspection(inspection)
    assert inspection == before
    assert 'handoffs' not in compacted
    assert compacted['repository'] == {'root': '/repo', 'sourceRevision': 'abc'}
    assert compacted['repositorySelection'] == '/repo'
    assert compacted['items'] == [{'id': 'wt-1'}]
    assert compact_worktree_inspection(compacted) is compacted


def test_worktrees_display_compacts_legacy_and_observes_in_place_edits(tmp_path: Path):
    data_dir = tmp_path / 'data'
    data_dir.mkdir()
    db = sqlite3.connect(data_dir / 'app.sqlite3')
    service = SimpleNamespace(
        data_dir=data_dir,
        db=db,
        runtime=None,
        state={'sessions': []},
        projections=SimpleNamespace(sessions=lambda st: SimpleNamespace(by_id={r['id']: r for r in st['sessions']})),
    )
    worktrees = Worktrees(service)
    try:
        ids = [f'm-{i}' for i in range(2000)]
        receipt_id = '11111111-1111-5111-8111-111111111111'
        legacy_file = worktrees.receipt_dir / f'{receipt_id}.json'
        legacy_payload = {
            'id': receipt_id,
            'sessionId': 's-1',
            'phase': 'applied',
            'revision': 2,
            'createdAt': 10.0,
            'source': '/a',
            'target': '/b',
            'historyHome': '/a',
            'executionRevision': 1,
            'preserved': {'messageIds': ids, 'taskId': 't-1'},
        }
        legacy_file.write_text(json.dumps(legacy_payload))

        first = worktrees.receipts('s-1')
        assert len(first) == 1
        assert 'messageIds' not in first[0]['preserved']
        assert first[0]['preserved']['messageCount'] == 2000
        assert first[0]['preserved']['messageDigest'] == worktree_digest(ids)
        # Untouched legacy file on disk stays intact until explicitly re-saved.
        assert 'messageIds' in json.loads(legacy_file.read_text())['preserved']

        # Equal-size in-place edit preserving mtime is immediately observed on every OS (no stale cache).
        st_before = legacy_file.stat()
        raw_text = legacy_file.read_text()
        edited_text = raw_text.replace('"applied"', '"pending"', 1)
        assert len(edited_text) == len(raw_text)
        legacy_file.write_text(edited_text)
        os.utime(legacy_file, ns=(st_before.st_atime_ns, st_before.st_mtime_ns))
        after_external = worktrees.receipts('s-1')
        assert after_external[0]['phase'] == 'pending'
        assert worktrees.read('s-1', receipt_id)['phase'] == 'pending'

        # Saving updates atomically and writes bounded preserved metadata.
        updated = copy.deepcopy(after_external[0])
        updated['phase'] = 'applied'
        updated['revision'] = 3
        worktrees.save(updated)
        third = worktrees.receipts('s-1')
        assert third[0]['phase'] == 'applied'
        assert third[0]['revision'] == 3
        assert 'messageIds' not in json.loads(legacy_file.read_text())['preserved']

        legacy_file.unlink()
        assert worktrees.receipts('s-1') == []
    finally:
        db.close()


def _large_task(*, block_provenance=True, correction_count=25, change_count=120, trailing_blocks=1):
    assert 1 <= trailing_blocks < change_count
    active_count = change_count - trailing_blocks
    changes = [
        {
            'revision': i + 1,
            'at': 100.0 + i,
            'origin': 'agent',
            'fields': {
                'objective': f'Objective snapshot {i} ' + ('x' * 500),
                'constraints': ['c' * 200],
                'status': 'active',
            },
        }
        for i in range(active_count)
    ]
    for rev in range(active_count + 1, change_count + 1):
        changes.append({
            'revision': rev,
            'at': 100.0 + rev,
            'origin': 'agent',
            'fields': {
                'status': 'blocked',
                'blockedReason': f'Waiting on child {rev} ' + ('r' * 400),
                **({'blockProvenance': {'version': 1, 'origin': 'agent', 'revision': rev, 'dependency': True}}
                   if block_provenance else {}),
            },
        })
    corrections = [
        {'revision': min(i + 1, change_count), 'at': 200.0 + i, 'origin': 'agent', 'text': f'Correction {i}: ' + ('y' * 200)}
        for i in range(correction_count)
    ]
    task = {
        'id': 'task-big',
        'revision': change_count,
        'appliedRevision': change_count,
        'status': 'blocked',
        'objective': 'Current objective',
        'originalObjective': 'Original objective ' + ('z' * 4000),
        'blockedReason': 'Waiting on child',
        'constraints': ['Keep simple'],
        'questionIds': [],
        'operationIds': ['op-1'],
        'artifactRefs': [],
        'completionEvidence': [],
        'changesRecordedFromRevision': 1,
        'changes': changes,
        'corrections': corrections,
        'goalState': {'turns_used': 50, 'reasons': ['reason ' * 2000] * 10},
    }
    if block_provenance:
        task['blockProvenance'] = {'version': 1, 'origin': 'agent', 'revision': change_count, 'dependency': True}
    return task


def test_compact_persisted_task_and_runtime_control_bounds_and_idempotency():
    big = _large_task(correction_count=25, change_count=120, trailing_blocks=1)
    big_before = copy.deepcopy(big)
    raw_bytes = len(json.dumps(big))
    compacted = compact_persisted_task(big)
    compacted_bytes = len(json.dumps(compacted))

    # Non-mutating, lossless corrections, stripped goalState/originalObjective, slimmed changes.
    assert big == big_before
    assert compacted_bytes < raw_bytes * 0.15
    assert 'goalState' not in compacted
    assert 'originalObjective' not in compacted
    assert compacted['originalObjectiveAvailable'] is True
    assert compacted['changeCount'] == 120
    assert len(compacted['changes']) == PERSISTED_TASK_CHANGES_LIMIT
    assert compacted['changes'][-1]['fields']['status'] == 'blocked'
    assert compacted['changes'][-1]['fields']['blockedReason'] is True
    # All 25 corrections are retained verbatim (never silently truncated).
    assert compacted['corrections'] == big['corrections']
    assert 'correctionsTruncated' not in compacted
    assert compact_persisted_task(compacted) == compacted

    # Runtime control compaction strips task.get.history -> historyCount and is not sticky when history shrinks.
    control = {
        'task.get': {
            'task': big,
            'history': [{'id': f'old-{i}', 'objective': 'h' * 5000} for i in range(48)],
            'continuity': {'supported': True},
        },
        'configuration.providers': {'ok': True},
    }
    control_before = copy.deepcopy(control)
    compacted_ctrl = compact_persisted_runtime_control(control)
    assert control == control_before
    assert 'history' not in compacted_ctrl['task.get']
    assert compacted_ctrl['task.get']['historyCount'] == 48
    assert 'goalState' not in compacted_ctrl['task.get']['task']
    assert compacted_ctrl['configuration.providers'] == {'ok': True}
    assert compact_persisted_runtime_control(compacted_ctrl) == compacted_ctrl

    # A later observation with a shorter history list replaces the prior historyCount (not sticky).
    shorter = {'task.get': {**compacted_ctrl['task.get'], 'history': [{'id': 'only-one'}]}}
    compacted_shorter = compact_persisted_runtime_control(shorter)
    assert compacted_shorter['task.get']['historyCount'] == 1
    assert browser_demand._task_control_presentation(shorter['task.get'], 's-1')['historyCount'] == 1


def test_persist_reload_preserves_long_dependency_binding_corrections_and_browser_contract(tmp_path: Path):
    data_dir = tmp_path / 'app-home'
    data_dir.mkdir()
    db = sqlite3.connect(data_dir / 'app.sqlite3')
    state_records.initialize(db)
    db.execute('CREATE TABLE IF NOT EXISTS state (id INTEGER PRIMARY KEY, value TEXT NOT NULL)')
    db.execute('CREATE TABLE IF NOT EXISTS state_resources (id TEXT PRIMARY KEY, value TEXT NOT NULL)')
    db.execute('INSERT OR REPLACE INTO state VALUES (1, ?)', (state_records.EMPTY_BASE,))

    # 1 active revision + 65 consecutive agent dependency-block transitions (exceeds 64-entry default tail!).
    ids = [f'm-{i}' for i in range(1500)]
    long_block_task = _large_task(block_provenance=True, correction_count=25, change_count=66, trailing_blocks=65)
    legacy_block_task = _large_task(block_provenance=False, correction_count=5, change_count=100, trailing_blocks=1)
    handoff = {
        'id': 'h-1',
        'sessionId': 's-1',
        'phase': 'applied',
        'preserved': {'messageIds': ids, 'taskId': long_block_task['id']},
    }
    session_1 = {
        'id': 's-1',
        'workspace': str(tmp_path / 'ws'),
        'title': 'Modern Long Block',
        'messages': [],
        'worktreeHandoffs': [handoff],
        'worktreeInspection': {
            'repository': {'root': str(tmp_path / 'ws')},
            'repositorySelection': str(tmp_path / 'ws'),
            'handoffs': [handoff],
        },
        'task': long_block_task,
    }
    session_2 = {
        'id': 's-2',
        'workspace': str(tmp_path / 'ws'),
        'title': 'Legacy Block',
        'messages': [],
        'task': legacy_block_task,
    }
    state = {
        'revision': 1,
        'sessions': [session_1, session_2],
        'runtimeControl': {
            's-1': {
                'task.get': {
                    'task': long_block_task,
                    'history': [{'id': f'old-{i}', 'objective': 'h' * 2000} for i in range(10)],
                },
            },
            's-2': {'task.get': {'task': legacy_block_task, 'history': []}},
        },
    }
    cache: dict[str, str] = {}
    references: dict[str, dict] = {}
    try:
        projected = session_projection.persist(data_dir, state, cache, db=db, references=references)
        refs = {row['id']: row for row in projected['sessions']}
        state_records.save(db, state, refs, {'s-1', 's-2'})
        db.commit()

        # In-memory state was NOT mutated.
        assert 'handoffs' in session_1['worktreeInspection']
        assert 'messageIds' in session_1['worktreeHandoffs'][0]['preserved']
        assert 'goalState' in session_1['task']
        assert 'history' in state['runtimeControl']['s-1']['task.get']

        # Reload via state_records.load_owner + $viewPayload artifact (real restart path).
        saved_s1, saved_rt1 = state_records.load_owner(db, 's-1')
        assert saved_s1 is not None and saved_rt1 is not None
        artifact_path = data_dir / 'artifacts' / (saved_s1['$viewPayload']['$resource'] + '.json')
        reloaded_s1 = json.loads(artifact_path.read_text())
        view_doc = json.loads(session_projection.view_path(data_dir, session_1).read_text())
        assert reloaded_s1 == view_doc

        # Worktree dedup & compaction verified on reloaded session.
        assert 'handoffs' not in reloaded_s1['worktreeInspection']
        assert reloaded_s1['worktreeInspection']['repository'] == {'root': str(tmp_path / 'ws')}
        assert 'messageIds' not in reloaded_s1['worktreeHandoffs'][0]['preserved']
        assert reloaded_s1['worktreeHandoffs'][0]['preserved']['messageCount'] == 1500
        assert reloaded_s1['worktreeHandoffs'][0]['preserved']['messageDigest'] == worktree_digest(ids)

        # Runtime record in SQLite strips history & goalState while preserving historyCount.
        assert 'history' not in saved_rt1['task.get']
        assert saved_rt1['task.get']['historyCount'] == 10
        assert 'goalState' not in saved_rt1['task.get']['task']

        # 65 consecutive agent dependency-block transitions STILL pass dependency_binding after reload!
        inv = WorkInvocation.__new__(WorkInvocation)
        inv.service = SimpleNamespace(coordination=SimpleNamespace(task=lambda _sid: {}))
        expected_active = {'taskId': 'task-big', 'revision': 1, 'status': 'active'}
        assert inv.dependency_binding(session_1, expected_active) is True
        assert inv.dependency_binding(reloaded_s1, expected_active) is True
        assert inv.dependency_binding({'id': 's-1', 'task': saved_rt1['task.get']['task']}, expected_active) is True
        assert task_binding.dependency_blocked(reloaded_s1['task']) is True
        assert navigation_waiting.wait_epoch(reloaded_s1['task']) == navigation_waiting.wait_epoch(long_block_task)

        # Browser presentation on reloaded session & runtime matches pre-save contract 100% (all 25 corrections!).
        raw_pres = browser_demand._task_presentation(long_block_task, 's-1')
        reloaded_pres = browser_demand._task_presentation(reloaded_s1['task'], 's-1')
        assert reloaded_pres == raw_pres
        assert len(reloaded_pres['corrections']) == 25

        raw_ctrl_pres = browser_demand._task_control_presentation(state['runtimeControl']['s-1']['task.get'], 's-1')
        reloaded_ctrl_pres = browser_demand._task_control_presentation(saved_rt1['task.get'], 's-1')
        assert reloaded_ctrl_pres == raw_ctrl_pres
        assert reloaded_ctrl_pres['historyCount'] == 10

        # Legacy untyped blocked task (100 changes, blockProvenance=None) stays dependency_blocked after reload.
        saved_s2, _ = state_records.load_owner(db, 's-2')
        reloaded_s2 = json.loads((data_dir / 'artifacts' / (saved_s2['$viewPayload']['$resource'] + '.json')).read_text())
        assert len(reloaded_s2['task']['changes']) == 100
        assert task_binding.dependency_blocked(reloaded_s2['task']) is True

        # Re-persisting the reloaded state is byte-identical (idempotent).
        reloaded_state = {
            'revision': 1,
            'sessions': [reloaded_s1, reloaded_s2],
            'runtimeControl': {'s-1': saved_rt1},
        }
        cache2: dict[str, str] = {}
        projected2 = session_projection.persist(data_dir, reloaded_state, cache2, db=db, references={})
        refs2 = {row['id']: row for row in projected2['sessions']}
        assert refs2['s-1']['$viewPayload'] == refs['s-1']['$viewPayload']

        # state_records.checkpoint() applies the exact same runtime compaction.
        state_records.checkpoint(db, {**state, 'sessions': [refs['s-1'], refs['s-2']]})
        db.commit()
        _, ckpt_rt1 = state_records.load_owner(db, 's-1')
        assert ckpt_rt1 == saved_rt1
    finally:
        db.close()


def test_assignment_adoption_token_invariant_across_compacted_reload(tmp_path: Path):
    from amplifier_web import assignment_adoption

    db = sqlite3.connect(':memory:')
    db.execute('CREATE TABLE commands (id TEXT PRIMARY KEY, receipt TEXT NOT NULL)')
    ws = str(tmp_path / 'ws')
    active_assignment = {
        'id': 'a-1',
        'revision': 1,
        'status': 'active',
        'ownerSessionId': 'src',
        'workspace': ws,
        'members': {},
    }
    fake_app = SimpleNamespace(
        db=db,
        runtime=None,
        assignments=SimpleNamespace(current=lambda row: active_assignment if row['id'] == 'src' else None),
        coordination=SimpleNamespace(task=lambda _sid: {}),
        state={'runtimeControl': {}},
    )
    source_chat = {'id': 'src', 'workspace': ws, 'sessionKind': 'root'}
    raw_task = _large_task(block_provenance=True, correction_count=10, change_count=70, trailing_blocks=65)
    target_before = {'id': 's-1', 'workspace': ws, 'title': 'Target', 'status': 'idle', 'messages': [], 'task': raw_task}
    target_after = {**target_before, 'task': compact_persisted_task(raw_task)}
    try:
        token_before = assignment_adoption.inspect(fake_app, source_chat, target_before)['revision']
        token_after = assignment_adoption.inspect(fake_app, source_chat, target_after)['revision']
        assert token_before == token_after
    finally:
        db.close()
