"""Tests for worktreeHandoffs/worktreeInspection dedup, receipt caching, and task/runtimeControl compaction."""
from __future__ import annotations

import copy
import json
import sqlite3
import time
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
from amplifier_web.recall import Recall
from amplifier_web.session_projection import (
    PERSISTED_TASK_CHANGES_LIMIT,
    PERSISTED_TASK_CORRECTIONS_LIMIT,
    PERSISTED_TASK_CORRECTIONS_MAX_BYTES,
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
    # Non-mutating and replaces unbounded UUID list with exact count + digest.
    assert legacy == raw_before
    assert 'messageIds' not in compacted['preserved']
    assert compacted['preserved'] == {
        'messageCount': 5000,
        'messageDigest': worktree_digest(ids),
        'taskId': 't-1',
    }
    # Idempotent on already-compacted receipts.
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


def test_worktrees_display_and_receipt_cache(tmp_path: Path, monkeypatch):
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
        # Write a legacy receipt file with 2,000 messageIds directly on disk.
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

        reads = []
        orig_read_text = Path.read_text

        def counted_read_text(self, *args, **kwargs):
            if self.parent == worktrees.receipt_dir:
                reads.append(self.name)
            return orig_read_text(self, *args, **kwargs)

        monkeypatch.setattr(Path, 'read_text', counted_read_text)

        first = worktrees.receipts('s-1')
        assert len(reads) == 1
        assert len(first) == 1
        assert 'messageIds' not in first[0]['preserved']
        assert first[0]['preserved']['messageCount'] == 2000
        assert first[0]['preserved']['messageDigest'] == worktree_digest(ids)
        # Legacy file on disk stays untouched until explicitly re-saved.
        assert 'messageIds' in json.loads(orig_read_text(legacy_file))['preserved']

        # Mutating returned dict must not poison cache; second call hits cache with 0 disk reads.
        first[0]['preserved']['taskId'] = 'mutated'
        second = worktrees.receipts('s-1')
        assert len(reads) == 1
        assert second[0]['preserved']['taskId'] == 't-1'

        # Saving updates the file atomically and invalidates cache.
        updated = copy.deepcopy(second[0])
        updated['revision'] = 3
        worktrees.save(updated)
        third = worktrees.receipts('s-1')
        assert len(reads) == 2
        assert third[0]['revision'] == 3
        assert 'messageIds' not in json.loads(orig_read_text(legacy_file))['preserved']

        # Deleting the file evicts the stale cache entry.
        legacy_file.unlink()
        assert worktrees.receipts('s-1') == []
        assert worktrees._receipt_cache == {}
    finally:
        db.close()


def _large_task(*, block_provenance=True, correction_count=200, change_count=120):
    revision = max(change_count, correction_count)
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
        for i in range(change_count - 1)
    ]
    changes.append({
        'revision': revision,
        'at': 100.0 + revision,
        'origin': 'agent',
        'fields': {
            'status': 'blocked',
            'blockedReason': 'Waiting on child ' + ('r' * 400),
            **({'blockProvenance': {'version': 1, 'origin': 'agent', 'revision': revision, 'dependency': True}}
               if block_provenance else {}),
        },
    })
    corrections = [
        {'revision': i + 1, 'at': 200.0 + i, 'origin': 'agent', 'text': f'Correction {i}: ' + ('y' * 2000)}
        for i in range(correction_count)
    ]
    task = {
        'id': 'task-big',
        'revision': revision,
        'appliedRevision': revision,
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
        task['blockProvenance'] = {'version': 1, 'origin': 'agent', 'revision': revision, 'dependency': True}
    return task


def test_compact_persisted_task_and_runtime_control_bounds_and_idempotency():
    # Small task stays untouched for corrections.
    small = {
        'id': 't-small',
        'revision': 2,
        'status': 'active',
        'objective': 'Small',
        'corrections': [{'revision': 2, 'text': 'tiny', 'origin': 'user', 'at': 1.0}],
        'changes': [{'revision': 1, 'origin': 'user', 'fields': {'status': 'active'}}],
    }
    small_out = compact_persisted_task(small)
    assert small_out['corrections'] == small['corrections']
    assert 'correctionsTruncated' not in small_out
    assert 'correctionRevisions' not in small_out

    # Large task shrinks dramatically without mutating input.
    big = _large_task()
    big_before = copy.deepcopy(big)
    raw_bytes = len(json.dumps(big))
    compacted = compact_persisted_task(big)
    compacted_bytes = len(json.dumps(compacted))

    assert big == big_before
    assert compacted_bytes < raw_bytes * 0.1
    assert 'goalState' not in compacted
    assert 'originalObjective' not in compacted
    assert compacted['originalObjectiveAvailable'] is True
    assert compacted['changeCount'] == 120
    assert len(compacted['changes']) == PERSISTED_TASK_CHANGES_LIMIT
    assert compacted['changes'][-1]['fields']['status'] == 'blocked'
    assert compacted['changes'][-1]['fields']['blockedReason'] is True
    assert compacted['correctionCount'] == 200
    assert compacted['correctionsTruncated'] is True
    assert len(compacted['corrections']) <= PERSISTED_TASK_CORRECTIONS_LIMIT
    assert len(json.dumps(compacted['corrections'], ensure_ascii=False, separators=(',', ':')).encode('utf-8')) <= PERSISTED_TASK_CORRECTIONS_MAX_BYTES
    assert compacted['correctionRevisions'] == list(range(200 - 64 + 1, 201))
    # Idempotent across repeated compaction passes.
    assert compact_persisted_task(compacted) == compacted

    # Single oversized correction (> 16 KiB) sets corrections=[] with exact count & flag.
    giant = {
        'id': 't-giant',
        'revision': 2,
        'status': 'active',
        'objective': 'Giant',
        'corrections': [{'revision': 2, 'text': 'G' * (PERSISTED_TASK_CORRECTIONS_MAX_BYTES + 100), 'origin': 'agent'}],
    }
    giant_out = compact_persisted_task(giant)
    assert giant_out['corrections'] == []
    assert giant_out['correctionCount'] == 1
    assert giant_out['correctionsTruncated'] is True
    assert giant_out['correctionRevisions'] == [2]

    # Million-item corrections list compacts in O(1) time without serializing all entries.
    million_task = {
        'id': 't-million',
        'revision': 1_000_000,
        'status': 'active',
        'objective': 'Million',
        'corrections': [{'revision': 1, 'text': 'x'}] * 1_000_000,
    }
    started = time.monotonic()
    million_out = compact_persisted_task(million_task)
    assert time.monotonic() - started < 0.25
    assert million_out['correctionCount'] == 1_000_000
    assert million_out['correctionsTruncated'] is True
    assert len(million_out['corrections']) == PERSISTED_TASK_CORRECTIONS_LIMIT

    # Runtime control compaction strips task.get.history -> historyCount and compacts task.get.task.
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


def test_downstream_consumers_preserve_exact_semantics_on_compacted_tasks(tmp_path: Path):
    # 1. browser_demand preserves changeCount, historyCount, historyRef, originalObjectiveRef, and omits correctionRevisions.
    big = _large_task()
    compacted = compact_persisted_task(big)
    raw_pres = browser_demand._task_presentation(big, 's-1')
    comp_pres = browser_demand._task_presentation(compacted, 's-1')
    assert comp_pres['changeCount'] == raw_pres['changeCount'] == 120
    assert comp_pres['originalObjectiveAvailable'] is True
    assert comp_pres['originalObjectiveRef'] == raw_pres['originalObjectiveRef']
    assert comp_pres['historyRef'] == raw_pres['historyRef']
    assert 'correctionRevisions' not in comp_pres

    raw_ctrl = {'task': big, 'history': [{'id': 'old-1'}, {'id': 'old-2'}]}
    comp_ctrl = compact_persisted_runtime_control({'task.get': raw_ctrl})['task.get']
    raw_ctrl_pres = browser_demand._task_control_presentation(raw_ctrl, 's-1')
    comp_ctrl_pres = browser_demand._task_control_presentation(comp_ctrl, 's-1')
    assert comp_ctrl_pres['historyCount'] == raw_ctrl_pres['historyCount'] == 2
    assert comp_ctrl_pres['historyRef'] == raw_ctrl_pres['historyRef']

    # 2. navigation_waiting.wait_epoch matches across correction-only revision gaps beyond the 16-item tail.
    gap_task = {
        'id': 't-gap',
        'revision': 50,
        'status': 'blocked',
        'objective': 'Wait',
        'blockProvenance': {'version': 1, 'origin': 'agent', 'revision': 50, 'dependency': True},
        'changes': [
            {'revision': 10, 'origin': 'agent', 'fields': {'status': 'active', 'objective': 'Wait'}},
            {'revision': 50, 'origin': 'agent', 'fields': {'status': 'blocked', 'blockedReason': 'waiting'}},
        ],
        # 39 correction-only revisions (11..49) exceed PERSISTED_TASK_CORRECTIONS_LIMIT (16).
        'corrections': [{'revision': r, 'text': 'note ' * 300, 'origin': 'agent'} for r in range(11, 50)],
    }
    compacted_gap = compact_persisted_task(gap_task)
    assert compacted_gap['correctionsTruncated'] is True
    assert len(compacted_gap['corrections']) < 39
    assert navigation_waiting.wait_epoch(gap_task) == 10
    assert navigation_waiting.wait_epoch(compacted_gap) == 10

    # 3. Legacy task_binding.dependency_blocked (blockProvenance=None, >64 changes) stays exact.
    legacy_blocked = _large_task(block_provenance=False, correction_count=5, change_count=100)
    assert task_binding.dependency_blocked(legacy_blocked) is True
    compacted_legacy = compact_persisted_task(legacy_blocked)
    assert len(compacted_legacy['changes']) == 100
    assert task_binding.dependency_blocked(compacted_legacy) is True

    # 4. workspace_work_invocation.dependency_binding stays exact after compaction.
    inv = WorkInvocation.__new__(WorkInvocation)
    inv.service = SimpleNamespace(coordination=SimpleNamespace(task=lambda _sid: {}))
    row_raw = {'id': 's-1', 'task': big}
    row_comp = {'id': 's-1', 'task': compacted}
    expected = {'taskId': 'task-big', 'revision': big['revision'] - 1, 'status': 'active'}
    assert inv.dependency_binding(row_raw, expected) is True
    assert inv.dependency_binding(row_comp, expected) is True

    # 5. Recall falls back to control-state.json when correctionsTruncated is True.
    data_dir = tmp_path / 'recall-home'
    control_dir = data_dir / 'sessions' / 's-recall'
    control_dir.mkdir(parents=True)
    canonical_task = _large_task(correction_count=40, change_count=5)
    canonical_task['corrections'][0]['text'] = 'UNIQUE_EARLY_CORRECTION_NEEDLE_XYZ'
    (control_dir / 'control-state.json').write_text(json.dumps({'task': canonical_task}))

    compacted_cached = compact_persisted_task(canonical_task)
    assert compacted_cached['correctionsTruncated'] is True
    assert 'UNIQUE_EARLY_CORRECTION_NEEDLE_XYZ' not in json.dumps(compacted_cached)

    recall = Recall.__new__(Recall)
    recall.app = SimpleNamespace(
        data_dir=data_dir,
        db=None,
        directory=None,
        outputs=None,
        state={
            'sessions': [{'id': 's-recall', 'runtimeSessionId': 's-recall'}],
            'runtimeControl': {'s-recall': {'task.get': {'task': compacted_cached}}},
        },
    )
    rows = recall.metadata_rows('s-recall')
    assert len(rows) == 1
    assert 'UNIQUE_EARLY_CORRECTION_NEEDLE_XYZ' in rows[0]['text']

    # When control-state.json is absent, recall gracefully indexes the cached task.
    (control_dir / 'control-state.json').unlink()
    fallback_rows = recall.metadata_rows('s-recall')
    assert len(fallback_rows) == 1
    assert fallback_rows[0]['id'] == 'task:task-big'


def test_persist_and_state_records_compact_view_payload_and_runtime_rows(tmp_path: Path):
    data_dir = tmp_path / 'app-home'
    data_dir.mkdir()
    db = sqlite3.connect(data_dir / 'app.sqlite3')
    state_records.initialize(db)
    db.execute('CREATE TABLE IF NOT EXISTS state (id INTEGER PRIMARY KEY, value TEXT NOT NULL)')
    db.execute('CREATE TABLE IF NOT EXISTS state_resources (id TEXT PRIMARY KEY, value TEXT NOT NULL)')
    db.execute("INSERT OR REPLACE INTO state VALUES (1, ?)", (state_records.EMPTY_BASE,))

    ids = [f'm-{i}' for i in range(1500)]
    big_task = _large_task(correction_count=60, change_count=90)
    handoff = {
        'id': 'h-1',
        'sessionId': 's-1',
        'phase': 'applied',
        'preserved': {'messageIds': ids, 'taskId': big_task['id']},
    }
    session = {
        'id': 's-1',
        'workspace': str(tmp_path / 'ws'),
        'title': 'Test',
        'messages': [],
        'worktreeHandoffs': [handoff],
        'worktreeInspection': {
            'repository': {'root': str(tmp_path / 'ws')},
            'repositorySelection': str(tmp_path / 'ws'),
            'handoffs': [handoff],
        },
        'task': big_task,
    }
    state = {
        'revision': 1,
        'sessions': [session],
        'runtimeControl': {
            's-1': {
                'task.get': {
                    'task': big_task,
                    'history': [{'id': f'old-{i}', 'objective': 'h' * 2000} for i in range(10)],
                },
            },
        },
    }
    cache: dict[str, str] = {}
    references: dict[str, dict] = {}
    try:
        projected = session_projection.persist(data_dir, state, cache, db=db, references=references)
        refs = {row['id']: row for row in projected['sessions']}
        state_records.save(db, state, refs, {'s-1'})
        db.commit()

        # In-memory state was NOT mutated.
        assert 'handoffs' in session['worktreeInspection']
        assert 'messageIds' in session['worktreeHandoffs'][0]['preserved']
        assert 'goalState' in session['task']
        assert 'history' in state['runtimeControl']['s-1']['task.get']

        # Persisted view.json and $viewPayload artifact are compacted and deduplicated.
        view_doc = json.loads(session_projection.view_path(data_dir, session).read_text())
        artifact_path = data_dir / 'artifacts' / (refs['s-1']['$viewPayload']['$resource'] + '.json')
        artifact_doc = json.loads(artifact_path.read_text())
        assert artifact_doc == view_doc
        assert 'handoffs' not in view_doc['worktreeInspection']
        assert 'messageIds' not in view_doc['worktreeHandoffs'][0]['preserved']
        assert view_doc['worktreeHandoffs'][0]['preserved']['messageCount'] == 1500
        assert 'goalState' not in view_doc['task']
        assert view_doc['task']['correctionsTruncated'] is True
        assert view_doc['task']['changeCount'] == 90

        # Persisted state_records(kind='runtime') strips history and compacts task.
        runtime_raw = db.execute("SELECT value FROM state_records WHERE kind='runtime' AND id='s-1'").fetchone()[0]
        runtime_doc = json.loads(runtime_raw)
        assert 'history' not in runtime_doc['task.get']
        assert runtime_doc['task.get']['historyCount'] == 10
        assert 'goalState' not in runtime_doc['task.get']['task']
        assert runtime_doc['task.get']['task']['correctionsTruncated'] is True

        # state_records.checkpoint() applies the exact same runtime compaction.
        state_records.checkpoint(db, {**state, 'sessions': [refs['s-1']]})
        db.commit()
        ckpt_raw = db.execute("SELECT value FROM state_records WHERE kind='runtime' AND id='s-1'").fetchone()[0]
        ckpt_doc = json.loads(ckpt_raw)
        assert 'history' not in ckpt_doc['task.get']
        assert ckpt_doc['task.get']['historyCount'] == 10
        assert 'goalState' not in ckpt_doc['task.get']['task']
    finally:
        db.close()
