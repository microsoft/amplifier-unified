"""Regression tests for Stage 5 hot-loop optimizations (browser.snapshot, execution, history.load)."""
from __future__ import annotations

import asyncio

from amplifier_web import (
    capacity,
    directory_attention,
    execution,
    history_directory,
    resource_files,
    session_files,
)
from amplifier_web.service import AppService


def test_empty_rollup_matches_canonical_rollup():
    """Fast _empty_rollup() template matches rollup([]) identically across all keys."""
    assert execution._empty_rollup() == execution.rollup([])
    # Fresh dict instances each call (no shared mutable metricKnownCalls).
    a = execution._empty_rollup()
    b = execution._empty_rollup()
    a['metricKnownCalls']['inputTokens'] = 99
    assert b['metricKnownCalls']['inputTokens'] == 0


async def test_capacity_admission_refreshes_usage_when_marking_prior_producer_unknown(tmp_path):
    """Switching worker producer marks prior live LLM calls outcome_unknown AND refreshes usage rollups."""
    app = AppService(data_dir=tmp_path)
    try:
        sess = app._new_session({'workspace': str(tmp_path)})
        sess['runtimeSessionId'] = sess['id']
        sess['capacityProducerId'] = 'prod-old'
        execution.ensure_turn(sess, 'turn-1')
        execution.ingest(sess, {
            'id': 'call-old',
            'kind': 'llm',
            'phase': 'running',
            'producerId': 'prod-old',
            'turnId': 'turn-1',
            'sessionId': sess['id'],
            'rootSessionId': sess['id'],
            'revision': 1,
        })
        app._state['sessions'].append(sess)
        app._save()
        assert sess['execution']['aggregateUsage']['tokenPendingCalls'] == 1

        # Admitting a call from a new producer settles call-old to outcome_unknown and refreshes usage.
        result = await capacity.admission(app, sess['id'], {'call': {
            'id': 'call-new',
            'kind': 'llm',
            'phase': 'running',
            'producerId': 'prod-new',
            'turnId': 'turn-1',
            'sessionId': sess['id'],
            'rootSessionId': sess['id'],
            'revision': 1,
        }})
        assert result['allowed'] is True
        old_node = next(n for n in sess['execution']['nodes'] if n['id'] == 'call-old')
        assert old_node['phase'] == 'outcome_unknown'
        # Pending count for call-old must now be 0 (not stale 1).
        assert old_node['aggregateUsage']['tokenPendingCalls'] == 0
        assert old_node['aggregateUsage']['costPendingCalls'] == 0
    finally:
        await app.close()


async def test_sync_live_dedups_project_slug_and_ordinals_skips_dormant_rows(tmp_path, monkeypatch):
    app = AppService(data_dir=tmp_path)
    try:
        ws1 = str(tmp_path / 'ws-one')
        ws2 = str(tmp_path / 'ws-two')
        for i in range(12):
            app._state['sessions'].append({
                'id': f'sess-{i}',
                'title': f'Chat {i}',
                'workspace': ws1 if i % 2 == 0 else ws2,
                'createdAt': 100.0 + i,
                'updatedAt': 100.0 + i,
                'sessionKind': 'root',
            })
        app.directory.sync(app._state['sessions'], app._state)
        app.db.commit()

        slug_calls = []
        orig_slug = session_files.project_slug

        def tracked_slug(path):
            slug_calls.append(path)
            return orig_slug(path)

        monkeypatch.setattr(session_files, 'project_slug', tracked_slug)
        app.directory._sync_live(app._state)
        # 12 sessions across 2 unique workspaces -> 2 project_slug() calls (not 36!).
        assert len(slug_calls) == 2

        # Empty resident list executes zero SQL queries in _ordinals().
        assert app.directory._ordinals([]) == {}
        # Resident lookup fetches only the requested IDs.
        found = app.directory._ordinals(['sess-0', 'sess-5', 'nonexistent'])
        assert set(found) == {'sess-0', 'sess-5'}
    finally:
        await app.close()


async def test_directory_attention_approval_fast_path_still_updates_renamed_approval(tmp_path):
    app = AppService(data_dir=tmp_path)
    try:
        sess = {
            'id': 'approval-sess',
            'title': 'Original Title',
            'workspace': str(tmp_path),
            'createdAt': 100.0,
            'updatedAt': 100.0,
            'sessionKind': 'root',
            'approvals': [{'id': 'ap-1', 'status': 'pending', 'tool': 'bash', 'detail': 'Run ls'}],
        }
        app._state['sessions'].append(sess)
        app.directory.sync([sess], app._state)
        app.db.commit()

        sess['title'] = 'Renamed Title'
        snap = directory_attention.snapshot(app.directory, app._state, ('approval-sess',))
        approval_items = [item for item in snap['items'] if item['id'].startswith('approval:')]
        assert approval_items
        assert all(item['title'] == 'Approval requested · Renamed Title' for item in approval_items)
    finally:
        await app.close()


async def test_publish_changes_shares_read_frame_for_web_queues_alongside_session_queue(tmp_path, monkeypatch):
    app = AppService(data_dir=tmp_path)
    try:
        sess = {
            'id': 'pub-sess', 'title': 'Pub', 'workspace': str(tmp_path),
            'createdAt': 100.0, 'updatedAt': 100.0, 'sessionKind': 'root',
        }
        app._state['sessions'].append(sess)
        app._save()

        for cid in ('web-1', 'web-2'):
            app.clients.records[cid] = {'id': cid, 'kind': 'web', 'selectedSessionId': 'pub-sess', 'view': {}}
            q = asyncio.Queue(maxsize=4)
            app.queues.add(q)
            app.queue_clients[q] = cid
            app.queue_sessions[q] = None

        q_sess = asyncio.Queue(maxsize=4)
        app.queues.add(q_sess)
        app.queue_clients[q_sess] = None
        app.queue_sessions[q_sess] = 'pub-sess'

        sync_calls = []
        orig_sync_live = history_directory.HistoryDirectory._sync_live

        def counted_sync(self, state):
            frame = self._read_frame.get()
            in_frame = bool(frame and frame['active'])
            prior_owner = frame['owner'] if in_frame else None
            res = orig_sync_live(self, state)
            if not (in_frame and prior_owner is not None and frame['owner'] == prior_owner):
                sync_calls.append(1)
            return res

        monkeypatch.setattr(history_directory.HistoryDirectory, '_sync_live', counted_sync)
        app._publish_changes(sessions={'pub-sess'})
        assert len(sync_calls) == 1
    finally:
        await app.close()


async def test_refresh_selected_history_skips_noop_load_and_detects_missing_cold_resource(tmp_path, monkeypatch):
    app = AppService(data_dir=tmp_path)
    try:
        sess = {
            'id': 'active-web', 'title': 'Active Chat', 'workspace': str(tmp_path),
            'createdAt': 100.0, 'updatedAt': 100.0, 'sessionKind': 'root',
            'messages': [{'id': 'm1', 'role': 'user', 'text': 'hello'}],
        }
        app._state['sessions'].append(sess)
        app._save()

        app.clients.records['web-1'] = {'id': 'web-1', 'kind': 'web', 'selectedSessionId': 'active-web', 'view': {}}
        q = asyncio.Queue(maxsize=4)
        app.queues.add(q)
        app.queue_clients[q] = 'web-1'
        app.queue_sessions[q] = None

        await app.history.windows.load('active-web')
        assert app.history.windows.initial['active-web']['status'] == 'ready'

        # Streaming save bumps the window fence without changing continuation.
        app.history.windows.invalidate({'active-web'})

        load_calls = []
        notify_calls = []
        orig_load = app.history.load
        orig_notify = app.history.windows._notify

        async def spy_load(*args, **kwargs):
            load_calls.append((args, kwargs))
            return await orig_load(*args, **kwargs)

        def spy_notify(sid):
            notify_calls.append(sid)
            return orig_notify(sid)

        monkeypatch.setattr(app.history, 'load', spy_load)
        monkeypatch.setattr(app.history.windows, '_notify', spy_notify)

        await app.history._refresh_selected_history()
        assert load_calls == []
        assert notify_calls == []

        await app.history.windows._load('active-web', only_if_changed=True)
        assert notify_calls == []

        # Cold-resource session with deleted backing state_resources row must NOT be skipped
        # by is_current_for_refresh(), so _load() transitions it to 'unavailable'.
        cold_ref = resource_files.put(app.db, [{'id': 'cm1', 'role': 'user', 'text': 'cold'}])
        app.db.commit()
        cold_sess = app.cold_display.record({
            'id': 'cold-web', 'title': 'Cold Chat', 'workspace': str(tmp_path),
            'createdAt': 101.0, 'updatedAt': 101.0, 'recentActivityAt': 101.0,
            'sessionKind': 'root', '_coldFields': {'messages': cold_ref},
        })
        app._state['sessions'].append(cold_sess)
        app.projections.invalidate(state=app._state, session_ids={'cold-web'})
        await app.history.windows.load('cold-web')
        assert app.history.windows.initial['cold-web']['status'] == 'ready'

        # Delete the indexed resource row; is_current_for_refresh must return False!
        app.db.execute('DELETE FROM state_resources WHERE id=?', (cold_ref['$resource'],))
        app.db.commit()
        assert await app.history.windows.is_current_for_refresh(cold_sess) is False
        await app.history.windows.load('cold-web', only_if_changed=True)
        assert app.history.windows.initial['cold-web']['status'] == 'unavailable'
    finally:
        await app.close()
