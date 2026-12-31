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
    # Stop background startup history refresh so synthetic DB tests never race it.
    await app['service'].history.close()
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
async def test_repeat_attach_throttles_sqlite_writes_and_persists_real_reconcile_changes(
    authenticated_client, tmp_path, monkeypatch,
):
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

            # Genuine canvas_apps.sync() reconciliation mutation during repeat attach MUST persist.
            _seed_session_with_notice(service, 's-app', 'App Chat')
            service._state['canvasArtifacts'] = [{
                'id': 'art-1',
                'sessionId': 's-app',
                'kind': 'mcp-app',
                'title': 'Updated App Title',
                'contentResource': {'$resource': 'res-2', 'bytes': 10},
                'app': {'revision': 1, 'stateRevision': 2},
            }]
            rec = service.clients.records['paired-client-1']
            rec['selectedSessionId'] = 's-app'
            rec['canvas'] = {
                'id': 'art-1',
                'kind': 'mcp-app',
                'title': 'Old Title',
                'open': True,
                'contentResource': {'$resource': 'res-1', 'bytes': 10},
                'app': {'revision': 1, 'stateRevision': 1},
            }
            service.clients.dirty.add('paired-client-1')
            service.clients.save('paired-client-1')
            service.db.commit()
            save_calls.clear()
            await _attach(client, 'paired-client-1', kind='native')
            assert len(save_calls) == 1
            persisted = json.loads(
                service.db.execute("SELECT value FROM client_views WHERE id='paired-client-1'").fetchone()[0]
            )
            assert persisted['canvas']['app']['stateRevision'] == 2
            assert persisted['canvas']['title'] == 'Updated App Title'
        finally:
            ro.close()
    finally:
        await client.close()


def test_prune_stale_honors_reattach_throttle_grace_across_restart():
    from types import SimpleNamespace

    db = sqlite3.connect(':memory:')
    db.execute('CREATE TABLE client_views (id TEXT PRIMARY KEY, value TEXT NOT NULL)')
    base_ts = 1_800_000_000.0
    # Client re-attached at base_ts + 3500s (within the 1h throttle, so persisted updatedAt stayed base_ts).
    # Keep a second fresh client so the never-empty guard does not mask retention.
    db.execute(
        'INSERT INTO client_views VALUES (?, ?)',
        ('recent-reattach', json.dumps({'kind': 'native', 'view': {}, 'canvas': {}, 'updatedAt': base_ts, 'activityTracked': True})),
    )
    db.execute(
        'INSERT INTO client_views VALUES (?, ?)',
        ('active-peer', json.dumps({'kind': 'web', 'view': {}, 'canvas': {}, 'updatedAt': base_ts + 20 * 86400, 'activityTracked': True})),
    )
    db.commit()

    svc = SimpleNamespace(
        db=db,
        _state={'view': {}, 'sessions': [], 'canvasArtifacts': []},
        queue_clients={},
        _client_snapshots={},
        _client_snapshot_preferences={},
        ink_overlay=SimpleNamespace(_subscribers={}, reconcile_client=lambda _cid: None),
        computer_visual=SimpleNamespace(reconcile=lambda _cid: None),
    )
    reloaded = client_views.ClientViews(svc)
    # At 30d + 1s after persisted base_ts (still < 30d after T + 3500s re-attach): MUST survive.
    res_early = reloaded.prune_stale(max_age_days=30, now=base_ts + 30 * 86400 + 1, startup_grace_seconds=0)
    assert res_early == {'removed': 0, 'reclaimedBytes': 0}
    assert 'recent-reattach' in reloaded.records

    # Past 30d + REATTACH_PERSIST_INTERVAL + 1s: prunes cleanly.
    res_late = reloaded.prune_stale(
        max_age_days=30,
        now=base_ts + 30 * 86400 + client_views.REATTACH_PERSIST_INTERVAL + 1,
        startup_grace_seconds=0,
    )
    assert res_late['removed'] == 1
    assert 'recent-reattach' not in reloaded.records


@pytest.mark.asyncio
async def test_observation_http_cache_reuses_across_clients_and_invalidates_on_mutations(
    authenticated_client, tmp_path, monkeypatch,
):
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

        # 2. chatStatus=1 poll MUST invalidate when a plain idle chat is marked unread (idle -> unread).
        plain_idle = {
            'id': 's-idle',
            'title': 'Plain Idle',
            'status': 'idle',
            'workspace': service.default_workspace,
            'sessionKind': 'root',
            'createdAt': time.time(),
            'recentActivityAt': time.time(),
        }
        service.state['sessions'].append(plain_idle)
        service._publish_changes(sessions={'s-idle'})
        cs1 = await client.get(
            '/api/sessions?view=observation&chatStatus=1&limit=50',
            headers={'X-Amplifier-Client': 'client-a'},
        )
        assert cs1.status == 200
        cs1_etag = cs1.headers['ETag']
        cs1_idle = next(item for item in (await cs1.json())['items'] if item['id'] == 's-idle')
        assert cs1_idle['chatStatus']['kind'] == 'idle'
        plain_idle['manualUnread'] = 'u-1'
        service._publish_changes(sessions={'s-idle'})
        cs2 = await client.get(
            '/api/sessions?view=observation&chatStatus=1&limit=50',
            headers={'X-Amplifier-Client': 'client-a', 'If-None-Match': cs1_etag},
        )
        assert cs2.status == 200
        assert cs2.headers['ETag'] != cs1_etag
        cs2_idle = next(item for item in (await cs2.json())['items'] if item['id'] == 's-idle')
        assert cs2_idle['chatStatus']['kind'] == 'unread'

        # 3. Attention poll: miss -> hit -> pin invalidation updates notice.pinned immediately.
        snapshot_calls.clear()
        a1 = await client.get('/api/attention?limit=50', headers={'X-Amplifier-Client': 'client-a'})
        assert a1.status == 200
        a1_body = await a1.json()
        assert len(a1_body['items']) >= 2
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

        # 4. Presentation dismissal invalidation busts attention cache.
        dismissal = by_sid['s1']['dismissal']
        assert dismissal['dismissed'] is False
        dismiss(service, [{'id': dismissal['id'], 'fingerprint': dismissal['fingerprint']}])
        service.db.commit()
        a4 = await client.get('/api/attention?limit=50', headers={'X-Amplifier-Client': 'client-a'})
        assert a4.status == 200
        by_sid4 = {item['target']['sessionId']: item for item in (await a4.json())['items']}
        assert by_sid4['s1']['dismissal']['dismissed'] is True
        assert len(snapshot_calls) == 3

        # 5. Activity poll: miss -> hit -> 304.
        snapshot_calls.clear()
        act1 = await client.get('/api/activity?scope=roots', headers={'X-Amplifier-Client': 'client-a'})
        assert act1.status == 200
        act_etag = act1.headers['ETag']
        act_body = await act1.json()
        assert len(snapshot_calls) == 1

        act2 = await client.get('/api/activity?scope=roots', headers={'X-Amplifier-Client': 'client-b'})
        assert act2.status == 200
        assert act2.headers['ETag'] == act_etag
        assert await act2.json() == act_body
        assert len(snapshot_calls) == 1
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_stale_attention_pins_from_multipage_traversal_never_poison_response_cache(
    authenticated_client, tmp_path,
):
    app, client = await _make_client(authenticated_client, tmp_path)
    try:
        service = app['service']
        _seed_session_with_notice(service, 's1', 'Alpha')
        _seed_session_with_notice(service, 's2', 'Beta')
        await _attach(client, 'client-a', kind='native')
        await _attach(client, 'client-b', kind='native')

        # Client A starts a multipage attention traversal with no pins.
        p1 = await client.get('/api/attention?limit=1', headers={'X-Amplifier-Client': 'client-a'})
        assert p1.status == 200
        p1_body = await p1.json()
        assert p1_body['nextCursor'] is not None

        # Pin s1 while A's multipage snapshot is active.
        service.state['pinnedSessionIds'] = ['s1']
        service._publish_changes(globals={'pinnedSessionIds'})

        # Client B requests single-page attention while A's snapshot is open; must NOT poison cache under new pins.
        b_during = await client.get('/api/attention?limit=50', headers={'X-Amplifier-Client': 'client-b'})
        assert b_during.status == 200

        # Finish A's traversal so the old snapshot closes.
        cursor = p1_body['nextCursor']
        while cursor:
            pn = await client.get(f'/api/attention?limit=1&cursor={cursor}', headers={'X-Amplifier-Client': 'client-a'})
            assert pn.status == 200
            cursor = (await pn.json())['nextCursor']

        # Client B's next poll MUST observe s1 pinned=True (never stuck on stale cached False).
        b_after = await client.get('/api/attention?limit=50', headers={'X-Amplifier-Client': 'client-b'})
        assert b_after.status == 200
        by_sid = {item['target']['sessionId']: item for item in (await b_after.json())['items']}
        assert by_sid['s1']['pinned'] is True
        assert by_sid['s2']['pinned'] is False
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_observation_http_cache_guards_multipage_transactions_and_lru(
    authenticated_client, tmp_path, monkeypatch,
):
    app, client = await _make_client(authenticated_client, tmp_path)
    try:
        service = app['service']
        obs = app['observations']
        _seed_session_with_notice(service, 's1', 'Alpha')
        _seed_session_with_notice(service, 's2', 'Beta')
        await _attach(client, 'client-a', kind='native')

        # Warm single-page cache BEFORE opening a multipage traversal so no leased
        # snapshot suppresses admission, then verify uncommitted transaction bypasses it.
        cache_before = len(obs.response_cache)
        r_warm = await client.get('/api/sessions?view=observation&limit=50', headers={'X-Amplifier-Client': 'client-a'})
        assert r_warm.status == 200
        assert len(obs.response_cache) == cache_before + 1

        # Multi-page responses (nextCursor != None) are never stored in response_cache.
        mp = await client.get('/api/sessions?view=observation&limit=1', headers={'X-Amplifier-Client': 'client-a'})
        assert mp.status == 200
        assert (await mp.json())['nextCursor'] is not None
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
            obs._store_response_cache(('k', idx), ('v', idx), f'"e{idx}"', b'{}')
        assert len(obs.response_cache) == client_observations.MAX_RESPONSE_CACHE
        obs.close()
        assert len(obs.response_cache) == 0
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_sqlite_mmap_size_configured_on_service_native_and_snapshot_connections(authenticated_client, tmp_path):
    # Probe the effective mmap_size this SQLite build grants when requesting 512 MiB
    # so the test remains portable across constrained or clamped SQLite builds.
    scratch = sqlite3.connect(tmp_path / 'probe.sqlite3')
    try:
        row = scratch.execute('PRAGMA mmap_size=536870912').fetchone()
        expected = row[0] if row is not None else None
    finally:
        scratch.close()

    app, client = await _make_client(authenticated_client, tmp_path)
    try:
        service = app['service']
        main_row = service.db.execute('PRAGMA mmap_size').fetchone()
        assert (main_row[0] if main_row is not None else None) == expected

        from amplifier_web.native_catalog import NativeCatalog

        catalog = NativeCatalog(service.data_dir / 'native-catalog.sqlite3', service.history.index.home)
        ndb = catalog._open_connection()
        try:
            nrow = ndb.execute('PRAGMA mmap_size').fetchone()
            assert (nrow[0] if nrow is not None else None) == expected
        finally:
            ndb.close()

        reader = service.directory.read_snapshot(service._state)
        try:
            snap_row = reader.db.execute('PRAGMA mmap_size').fetchone()
            assert (snap_row[0] if snap_row is not None else None) == expected
            if reader._native_path:
                hn_row = reader.db.execute('PRAGMA history_native.mmap_size').fetchone()
                assert (hn_row[0] if hn_row is not None else None) == expected
        finally:
            reader.close()
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_leased_snapshot_never_poisons_response_cache_on_mark_unread_or_native_rename(
    authenticated_client, tmp_path,
):
    from amplifier_web.native_catalog import NativeCatalog

    app, client = await _make_client(authenticated_client, tmp_path)
    try:
        service = app['service']
        await _attach(client, 'client-a', kind='native')
        await _attach(client, 'client-b', kind='native')

        # Case 1 (P1): session.markUnread during another client's chatStatus=1 multipage traversal.
        for sid, title in (('idle-1', 'Idle One'), ('idle-2', 'Idle Two')):
            service.state['sessions'].append({
                'id': sid,
                'title': title,
                'status': 'idle',
                'workspace': service.default_workspace,
                'sessionKind': 'root',
                'createdAt': time.time(),
                'recentActivityAt': time.time(),
            })
        service._publish_changes(sessions={'idle-1', 'idle-2'})

        walk = await client.get(
            '/api/sessions?view=observation&chatStatus=1&limit=1',
            headers={'X-Amplifier-Client': 'client-a'},
        )
        assert walk.status == 200
        walk_body = await walk.json()
        assert walk_body['nextCursor'] is not None

        # Mark idle-1 unread while client-a holds the leased snapshot.
        idle_row = next(r for r in service.state['sessions'] if r['id'] == 'idle-1')
        idle_row['manualUnread'] = 'u-lease'
        service._publish_changes(sessions={'idle-1'})

        # Single-page poll during lease must NOT poison cache under the new physical stamp.
        during = await client.get(
            '/api/sessions?view=observation&chatStatus=1&limit=50',
            headers={'X-Amplifier-Client': 'client-b'},
        )
        assert during.status == 200
        during_etag = during.headers['ETag']

        # Finish client-a's traversal so the leased snapshot closes.
        cursor = walk_body['nextCursor']
        while cursor:
            step = await client.get(
                f'/api/sessions?view=observation&chatStatus=1&limit=1&cursor={cursor}',
                headers={'X-Amplifier-Client': 'client-a'},
            )
            assert step.status == 200
            cursor = (await step.json())['nextCursor']

        after = await client.get(
            '/api/sessions?view=observation&chatStatus=1&limit=50',
            headers={'X-Amplifier-Client': 'client-b', 'If-None-Match': during_etag},
        )
        assert after.status == 200
        after_idle = next(item for item in (await after.json())['items'] if item['id'] == 'idle-1')
        assert after_idle['chatStatus']['kind'] == 'unread'

        # Case 2 (P3): Native CLI rename during an active attention traversal.
        import uuid
        from amplifier_web.native_catalog import CatalogPatchRows, CatalogRows
        from amplifier_web.session_files import project_slug

        cli_ws = tmp_path / 'cli-ws'
        cli_ws.mkdir()
        proj = project_slug(cli_ws)
        wid = uuid.uuid5(uuid.NAMESPACE_URL, str(cli_ws)).hex
        summary = {
            'id': wid, 'nativeProject': proj, 'path': str(cli_ws), 'name': cli_ws.name,
            'available': True, 'sessionCount': 1, 'workerSessionCount': 0, 'internalSessionCount': 0,
        }
        catalog = NativeCatalog(service.data_dir / 'native-catalog.sqlite3', service.history.index.home)
        before = {'workspace': summary, 'sessions': CatalogRows(catalog, proj)}
        initial_row = {
            'id': uuid.uuid5(uuid.NAMESPACE_URL, f'amplifier-session:{proj}/cli-1').hex,
            'nativeProject': proj, 'nativeIdentity': 'cli-1', 'workspaceId': wid,
            'workspace': str(cli_ws), 'title': 'Old Name', 'description': '', 'sessionKind': 'root',
            'parentId': None, 'createdAt': 1, 'updatedAt': 1, 'recentActivityAt': 1, 'turnCount': 1,
        }
        catalog.save({proj: {**before, 'sessions': CatalogPatchRows(before['sessions'], [initial_row])}}, {}, {}, set())
        service.directory.bind(catalog)

        service.state['sessions'].append({
            'id': 'cli-1',
            'nativeIdentity': 'cli-1',
            'nativeProject': proj,
            'historyManaged': True,
            'title': 'Old Name',
            'status': 'idle',
            'workspace': str(cli_ws),
            'sessionKind': 'root',
            'createdAt': 1,
            'recentActivityAt': 1,
            'approvals': [
                {'id': 'ap-1', 'title': 'bash', 'status': 'pending', 'createdAt': 1},
                {'id': 'ap-2', 'title': 'bash', 'status': 'pending', 'createdAt': 2},
            ],
        })
        service._publish_changes(sessions={'cli-1'})

        att_walk = await client.get('/api/attention?limit=1', headers={'X-Amplifier-Client': 'client-a'})
        assert att_walk.status == 200
        att_cursor = (await att_walk.json())['nextCursor']
        assert att_cursor is not None

        # Rename in native catalog while att_walk holds the leased attention snapshot.
        before_edit = {'workspace': summary, 'sessions': CatalogRows(catalog, proj)}
        renamed_row = {**catalog.get(proj, 'cli-1'), 'title': 'Renamed CLI', 'name': 'Renamed CLI', 'nameRevision': 1}
        catalog.save(
            {proj: {**before_edit, 'sessions': CatalogPatchRows(before_edit['sessions'], [renamed_row])}},
            {proj: before_edit}, {}, set(),
        )

        b_during = await client.get('/api/attention?limit=50', headers={'X-Amplifier-Client': 'client-b'})
        assert b_during.status == 200
        b_during_etag = b_during.headers['ETag']

        while att_cursor:
            step = await client.get(
                f'/api/attention?limit=1&cursor={att_cursor}',
                headers={'X-Amplifier-Client': 'client-a'},
            )
            assert step.status == 200
            att_cursor = (await step.json())['nextCursor']

        b_after = await client.get(
            '/api/attention?limit=50',
            headers={'X-Amplifier-Client': 'client-b', 'If-None-Match': b_during_etag},
        )
        assert b_after.status == 200
        cli_items = [item for item in (await b_after.json())['items'] if item['target']['sessionId'] == 'cli-1']
        assert cli_items
        assert all(item['title'] == 'Renamed CLI' for item in cli_items)
    finally:
        await client.close()
