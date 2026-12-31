"""Regression tests for observation HTTP response caching, attach write throttling, and SQLite mmap_size."""
from __future__ import annotations

import asyncio
import json
import sqlite3
import time

import pytest
from amplifier_web import client_observations, client_views
from amplifier_web.client_presentation import dismiss
from amplifier_web.server import create_app
from test_service import Runtime


async def _make_client(authenticated_client, tmp_path):
    app = await create_app(
        tmp_path / 'data',
        workspace=tmp_path,
        runtime=Runtime(),
        voice=False,
        background_updates=False,
        preload_providers=False,
    )
    client = await authenticated_client(app)
    return app, client


async def _attach(client, cid, *, kind='native', include_state=False):
    resp = await client.post(
        '/api/clients/attach',
        json={'clientId': cid, 'kind': kind, 'protocolVersion': 1, 'includeState': include_state},
    )
    assert resp.status == 200
    return await resp.json()


def _seed_session_with_notice(service, sid='s1', title='First Chat'):
    row = {
        'id': sid,
        'title': title,
        'status': 'idle',
        'workspace': service.default_workspace,
        'sessionKind': 'root',
        'createdAt': time.time(),
        'recentActivityAt': time.time(),
        'completion': {'id': f'c-{sid}', 'at': time.time(), 'messageId': f'm-{sid}', 'summary': 'Done'},
    }
    service.state['sessions'].append(row)
    service._publish_changes(sessions={sid})
    return row


@pytest.mark.asyncio
async def test_repeat_attach_throttles_sqlite_writes_and_preserves_page_cache(authenticated_client, tmp_path, monkeypatch):
    app, client = await _make_client(authenticated_client, tmp_path)
    try:
        service = app['service']
        await _attach(client, 'paired-client-1', kind='native')
        saved_row = json.loads(
            service.db.execute("SELECT value FROM client_views WHERE id='paired-client-1'").fetchone()[0]
        )
        first_updated = saved_row['updatedAt']
        assert saved_row['activityTracked'] is True

        ro = sqlite3.connect(f"file:{(tmp_path / 'data' / 'app.sqlite3').resolve()}?mode=ro", uri=True)
        try:
            dv_before = ro.execute('PRAGMA main.data_version').fetchone()[0]
            save_calls = []
            orig_save = service._save_changes

            def tracked_save(*args, **kwargs):
                save_calls.append((args, kwargs))
                return orig_save(*args, **kwargs)

            monkeypatch.setattr(service, '_save_changes', tracked_save)

            # Immediate repeat attach within REATTACH_PERSIST_INTERVAL must not write SQLite
            # or bump data_version, while still refreshing in-memory _last_activity.
            before_mem = service.clients._last_activity['paired-client-1']
            await asyncio.sleep(0.01)
            body = await _attach(client, 'paired-client-1', kind='native')
            assert body['clientId'] == 'paired-client-1'
            assert save_calls == []
            assert service.clients._last_activity['paired-client-1'] > before_mem
            assert ro.execute('PRAGMA main.data_version').fetchone()[0] == dv_before

            # Aging updatedAt past REATTACH_PERSIST_INTERVAL persists a fresh updatedAt.
            service.clients.records['paired-client-1']['updatedAt'] = (
                first_updated - client_views.REATTACH_PERSIST_INTERVAL - 10
            )
            await _attach(client, 'paired-client-1', kind='native')
            assert len(save_calls) == 1
            refreshed = json.loads(
                service.db.execute("SELECT value FROM client_views WHERE id='paired-client-1'").fetchone()[0]
            )
            assert refreshed['updatedAt'] >= first_updated
            assert ro.execute('PRAGMA main.data_version').fetchone()[0] > dv_before

            # Pre-upgrade record without activityTracked persists immediately on re-attach.
            save_calls.clear()
            service.clients.records['paired-client-1'].pop('activityTracked', None)
            await _attach(client, 'paired-client-1', kind='native')
            assert len(save_calls) == 1
            after_legacy = json.loads(
                service.db.execute("SELECT value FROM client_views WHERE id='paired-client-1'").fetchone()[0]
            )
            assert after_legacy['activityTracked'] is True

            # Genuine view migration mutation (persisted context-inspector -> None) still persists immediately.
            service.clients.records['paired-client-1']['view']['panel'] = 'context-inspector'
            service.clients.dirty.add('paired-client-1')
            service.clients.save('paired-client-1')
            service.db.commit()
            save_calls.clear()
            await _attach(client, 'paired-client-1', kind='native')
            assert len(save_calls) == 1
            assert service.clients.records['paired-client-1']['view']['panel'] is None
        finally:
            ro.close()
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_observation_http_cache_reuses_across_clients_and_invalidates_on_mutations(authenticated_client, tmp_path, monkeypatch):
    app, client = await _make_client(authenticated_client, tmp_path)
    try:
        service = app['service']
        _seed_session_with_notice(service, 's1', 'Alpha')
        _seed_session_with_notice(service, 's2', 'Beta')
        await _attach(client, 'client-a', kind='native')
        await _attach(client, 'client-b', kind='native')

        snapshot_calls = []
        orig_read_snapshot = service.directory.read_snapshot

        def counted_snapshot(*args, **kwargs):
            snapshot_calls.append(1)
            return orig_read_snapshot(*args, **kwargs)

        monkeypatch.setattr(service.directory, 'read_snapshot', counted_snapshot)

        # 1. Sessions poll: miss -> hit from different client -> 304 on matching ETag.
        r1 = await client.get('/api/sessions?view=observation&limit=50', headers={'X-Amplifier-Client': 'client-a'})
        assert r1.status == 200
        assert r1.content_type == 'application/json'
        etag1 = r1.headers['ETag']
        body1 = await r1.json()
        assert len(snapshot_calls) == 1

        r2 = await client.get('/api/sessions?view=observation&limit=50', headers={'X-Amplifier-Client': 'client-b'})
        assert r2.status == 200
        assert r2.headers['ETag'] == etag1
        assert await r2.json() == body1
        assert len(snapshot_calls) == 1

        r3 = await client.get(
            '/api/sessions?view=observation&limit=50',
            headers={'X-Amplifier-Client': 'client-b', 'If-None-Match': etag1},
        )
        assert r3.status == 304
        assert r3.headers['ETag'] == etag1
        assert len(snapshot_calls) == 1

        # 2. Attention poll: miss -> hit -> pin invalidation updates notice.pinned immediately.
        snapshot_calls.clear()
        a1 = await client.get('/api/attention?limit=50', headers={'X-Amplifier-Client': 'client-a'})
        assert a1.status == 200
        a1_body = await a1.json()
        assert len(a1_body['items']) == 2
        assert all(item['pinned'] is False for item in a1_body['items'])
        assert len(snapshot_calls) == 1

        a2 = await client.get('/api/attention?limit=50', headers={'X-Amplifier-Client': 'client-b'})
        assert a2.status == 200
        assert a2.headers['ETag'] == a1.headers['ETag']
        assert len(snapshot_calls) == 1

        service.state['pinnedSessionIds'] = ['s1']
        service._publish_changes(globals={'pinnedSessionIds'})
        a3 = await client.get('/api/attention?limit=50', headers={'X-Amplifier-Client': 'client-a'})
        assert a3.status == 200
        by_sid = {item['target']['sessionId']: item for item in (await a3.json())['items']}
        assert by_sid['s1']['pinned'] is True
        assert by_sid['s2']['pinned'] is False
        assert len(snapshot_calls) == 2

        # 3. Presentation dismissal invalidation busts attention cache.
        dismissal = by_sid['s1']['dismissal']
        assert dismissal['dismissed'] is False
        dismiss(service, [{'id': dismissal['id'], 'fingerprint': dismissal['fingerprint']}])
        service.db.commit()
        a4 = await client.get('/api/attention?limit=50', headers={'X-Amplifier-Client': 'client-a'})
        assert a4.status == 200
        by_sid4 = {item['target']['sessionId']: item for item in (await a4.json())['items']}
        assert by_sid4['s1']['dismissal']['dismissed'] is True
        assert len(snapshot_calls) == 3

        # 4. Activity poll: miss -> hit -> 304.
        snapshot_calls.clear()
        act1 = await client.get('/api/activity?scope=roots', headers={'X-Amplifier-Client': 'client-a'})
        assert act1.status == 200
        act_etag = act1.headers['ETag']
        act_body = await act1.json()
        assert act_body['attentionCount'] == 2
        assert len(snapshot_calls) == 1

        act2 = await client.get('/api/activity?scope=roots', headers={'X-Amplifier-Client': 'client-b'})
        assert act2.status == 200
        assert act2.headers['ETag'] == act_etag
        assert await act2.json() == act_body
        assert len(snapshot_calls) == 1
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_observation_http_cache_guards_multipage_transactions_and_lru(authenticated_client, tmp_path, monkeypatch):
    app, client = await _make_client(authenticated_client, tmp_path)
    try:
        service = app['service']
        obs = app['observations']
        _seed_session_with_notice(service, 's1', 'Alpha')
        _seed_session_with_notice(service, 's2', 'Beta')
        await _attach(client, 'client-a', kind='native')

        # Multi-page responses (nextCursor != None) are never stored in response_cache.
        cache_before = len(obs.response_cache)
        mp = await client.get('/api/sessions?view=observation&limit=1', headers={'X-Amplifier-Client': 'client-a'})
        assert mp.status == 200
        mp_body = await mp.json()
        assert mp_body['nextCursor'] is not None
        assert len(obs.response_cache) == cache_before

        # Warm single-page cache first, then verify uncommitted transaction bypasses it.
        r_warm = await client.get('/api/sessions?view=observation&limit=50', headers={'X-Amplifier-Client': 'client-a'})
        assert r_warm.status == 200
        assert len(obs.response_cache) == cache_before + 1

        page_calls = []
        orig_page = obs.page

        def counted_page(*args, **kwargs):
            page_calls.append(1)
            return orig_page(*args, **kwargs)

        monkeypatch.setattr(obs, 'page', counted_page)
        service.db.execute('BEGIN')
        try:
            r_tx = await client.get('/api/sessions?view=observation&limit=50', headers={'X-Amplifier-Client': 'client-a'})
            assert r_tx.status == 200
            assert len(page_calls) == 1
        finally:
            service.db.rollback()

        # LRU bound and close() cleanup.
        for idx in range(client_observations.MAX_RESPONSE_CACHE + 10):
            obs._store_response_cache(('k', idx), f'"e{idx}"', b'{}')
        assert len(obs.response_cache) == client_observations.MAX_RESPONSE_CACHE
        obs.close()
        assert len(obs.response_cache) == 0
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_sqlite_mmap_size_configured_on_service_native_and_snapshot_connections(authenticated_client, tmp_path):
    app, client = await _make_client(authenticated_client, tmp_path)
    try:
        service = app['service']
        main_mmap = service.db.execute('PRAGMA mmap_size').fetchone()[0]
        assert main_mmap >= 536870912

        reader = service.directory.read_snapshot(service._state)
        try:
            snap_mmap = reader.db.execute('PRAGMA mmap_size').fetchone()[0]
            assert snap_mmap >= 536870912
            if reader._native_path:
                native_mmap = reader.db.execute('PRAGMA history_native.mmap_size').fetchone()[0]
                assert native_mmap >= 536870912
        finally:
            reader.close()
    finally:
        await client.close()
