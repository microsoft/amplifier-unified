"""Dormant app presentation cannot mask newer canonical native metadata."""
import json

import pytest

from amplifier_web.native_history import NativeHistory
from amplifier_web.session_files import amplifier_home, project_slug
from test_automatic_history import app_factory, native_session


async def saved_overlay(app_factory, tmp_path, *, title_source='native', loaded=False):
    workspace = tmp_path / 'native-project'
    path = native_session(workspace, 'dormant-native', metadata={'name': 'Original canonical name'})
    app = app_factory()
    index = NativeHistory(amplifier_home(), cache_path=app.data_dir / 'native-catalog.sqlite3')
    discovered = index.scan()
    app._state['workspaces'].extend(discovered['workspaces'])
    index.close()
    owner = app._session('dormant-native')
    owner.update(title='Saved local title', titleSource=title_source, historyLoaded=loaded)
    if loaded:
        owner['messages'] = [{'id': 'old-message', 'role': 'assistant', 'text': 'Saved loaded transcript'}]
    old_revision = owner['nativeRevision']
    active = app._new_session({'title': 'Unrelated selected owner'})
    app._state['sessions'].append(active)
    app._state['selectedSessionId'] = active['id']
    app._save()
    await app.close()
    return app.data_dir, path, workspace, old_revision


def refresh_cache(home, workspace, path, *, name='Current canonical name', available=True):
    metadata = json.loads((path / 'metadata.json').read_text())
    if name is None:
        metadata.pop('name', None)
    else:
        metadata.update(name=name, name_source='manual')
    metadata['bundle'] = 'bundle:new-canonical'
    (path / 'metadata.json').write_text(json.dumps(metadata))
    with (path / 'transcript.jsonl').open('a') as stream:
        stream.write(json.dumps({'role': 'assistant', 'content': 'New canonical transcript body'}) + '\n')
    if not available:
        workspace.rename(workspace.with_name('unavailable-project'))
    index = NativeHistory(amplifier_home(), cache_path=home / 'native-catalog.sqlite3')
    index.scan()
    current = index._catalog.get(project_slug(workspace), 'dormant-native')
    index.close()
    return current


@pytest.mark.parametrize('title_source,name', [('native', None), ('native', 'Current canonical name'),
                                              ('manual', None), ('manual', 'Current canonical name')])
async def test_dormant_overlay_uses_canonical_title_authority_before_admission(app_factory, tmp_path, title_source, name):
    home, path, workspace, _ = await saved_overlay(app_factory, tmp_path, title_source=title_source)
    current = refresh_cache(home, workspace, path, name=name)
    restored = app_factory(home=home)
    expected = 'Saved local title' if title_source == 'manual' and name is None else current['title']
    before = {row['id'] for row in restored._state['sessions']}
    assert 'dormant-native' not in before
    metadata = restored.directory.resolve('dormant-native')
    assert metadata['title'] == expected
    state = {**restored._state, 'view': {**restored._state['view'], 'navChatScope': 'all', 'navFilter': expected}}
    page = restored.directory.chats(state)
    assert [row['id'] for row in page['items']] == ['dormant-native']
    assert page['items'][0]['title'] == expected
    assert {row['id'] for row in restored._state['sessions']} == before
    assert restored._session('dormant-native', hydrate=False)['title'] == expected
    assert not restored.runtime.started and not restored.runtime.sent


@pytest.mark.parametrize('loaded', [False, True])
async def test_dormant_metadata_refresh_keeps_loaded_transcript_freshness_boundary(app_factory, tmp_path, loaded):
    home, path, workspace, old_revision = await saved_overlay(app_factory, tmp_path, loaded=loaded, title_source='manual')
    current = refresh_cache(home, workspace, path)
    assert current['transcriptRevision'] != old_revision
    restored = app_factory(home=home)
    metadata = restored.directory.resolve('dormant-native')
    assert metadata['bundle'] == current['bundle']
    assert metadata['nativeRevision'] == (old_revision if loaded else current['transcriptRevision'])
    assert 'dormant-native' not in {row['id'] for row in restored._state['sessions']}
    admitted = restored._session('dormant-native', hydrate=False)
    assert admitted['nativeRevision'] == metadata['nativeRevision']
    assert admitted['bundle'] == current['bundle']
    if loaded:
        # Native presentations are disposable. Admission cannot revive a
        # metadata-only loaded flag after $native hydration cleared its body.
        assert admitted['historyLoaded'] is False
        await restored.history.load(admitted['id'])
        assert admitted['messages'][-1]['text'] == 'New canonical transcript body'
    assert not restored.runtime.started and not restored.runtime.sent


async def test_newly_observed_native_rename_is_not_reverted_by_older_cache(app_factory, tmp_path):
    home, path, workspace, _ = await saved_overlay(app_factory, tmp_path, title_source='manual')
    app = app_factory(home=home)
    # The normal rename writes canonical metadata and records its revision
    # before the asynchronous native discovery watcher can update its cache.
    await app.dispatch('session.rename', {'id': 'dormant-native', 'title': 'Newest user rename'}, include_state=False)
    current = json.loads((path / 'metadata.json').read_text())
    assert current['name'] == 'Newest user rename' and current['name_revision'] > 0
    assert app.directory.resolve('dormant-native')['title'] == 'Newest user rename'
    await app.close()
    restarted = app_factory(home=home)
    assert 'dormant-native' not in {row['id'] for row in restarted._state['sessions']}
    assert restarted.directory.resolve('dormant-native')['title'] == 'Newest user rename'
    # A later external canonical rename has a newer revision and takes over.
    current.update(name='Later external rename', name_revision=current['name_revision'] + 1)
    (path / 'metadata.json').write_text(json.dumps(current))
    index = NativeHistory(amplifier_home(), cache_path=home / 'native-catalog.sqlite3')
    index.scan(); index.close()
    assert restarted.directory.resolve('dormant-native')['title'] == 'Later external rename'
    assert not restarted.runtime.started and not restarted.runtime.sent


async def test_dormant_native_overlay_uses_current_workspace_availability(app_factory, tmp_path):
    home, path, workspace, _ = await saved_overlay(app_factory, tmp_path)
    refresh_cache(home, workspace, path, available=False)
    restored = app_factory(home=home)
    metadata = restored.directory.resolve('dormant-native')
    assert metadata['workspace'] == str(workspace)
    assert metadata['workspaceAvailable'] is False
    assert 'dormant-native' not in {row['id'] for row in restored._state['sessions']}
    assert not restored.runtime.started and not restored.runtime.sent


async def test_external_agent_rename_is_not_masked_by_colliding_native_metadata(app_factory, tmp_path):
    from test_acp_participant import peer
    app = app_factory()
    app.server_config = {'externalAgents': [peer(tmp_path)]}
    receipt = await app.dispatch('session.create', {
        'workspace': app.default_workspace,
        'externalAgentId': 'fixture',
    }, command_id='create-ext-rename')
    sid = receipt['result']['sessionId']
    # Create a stray native session directory with the same UUID (e.g. from an earlier
    # routing bug or external artifact) carrying a generated native name at revision 1.
    from pathlib import Path
    native_session(Path(app.default_workspace), sid, metadata={
        'name': 'Stale Native Generated Title',
        'name_source': 'generated',
        'name_revision': 1,
    })
    await app.history.refresh()
    # Even if a pre-fix record already carried nativeNameRevision=1, renaming must stick.
    session = app._session(sid, hydrate=False)
    session['nativeNameRevision'] = 1
    await app.dispatch('session.rename', {'id': sid, 'title': 'Soren Chat'})

    def assert_visible(service):
        resolved = service.directory.resolve(sid)
        assert resolved['title'] == 'Soren Chat'
        assert resolved['autoName'] is False
        state = {**service._state, 'view': {**service._state['view'], 'navChatScope': 'all', 'navFilter': ''}}
        page = service.directory.chats(state)
        matches = [row for row in page['items'] if row['id'] == sid or row.get('title') == 'Stale Native Generated Title']
        assert len(matches) == 1
        assert matches[0]['id'] == sid
        assert matches[0]['title'] == 'Soren Chat'
        assert matches[0]['autoName'] is False

    assert_visible(app)
    # Refreshing catalog must not overwrite the external chat's name or stamp native identity.
    await app.history.refresh()
    assert app._session(sid, hydrate=False)['title'] == 'Soren Chat'
    assert 'nativeIdentity' not in app._session(sid, hydrate=False)
    assert_visible(app)

    # Select another chat and restart so the external chat is dormant in SQLite.
    other = app._new_session({'title': 'Other chat'})
    app._state['sessions'].append(other)
    app._state['selectedSessionId'] = other['id']
    app._save()
    home = app.data_dir
    await app.close()

    restarted = app_factory(home=home)
    assert sid not in {row['id'] for row in restarted._state['sessions']}
    assert_visible(restarted)
    await restarted.history.refresh()
    assert_visible(restarted)
    assert not restarted.runtime.started and not restarted.runtime.sent


@pytest.mark.parametrize('native_meta,expected', [
    ({'name': 'Generated Native Name', 'name_source': 'generated', 'name_revision': 1}, 'Local Manual Name'),
    ({'name': 'CLI Manual Name', 'name_source': 'manual', 'name_revision': 1}, 'CLI Manual Name'),
    ({'name': 'Legacy Unclassified Name', 'name_revision': 1}, 'Legacy Unclassified Name'),
    ({'name': 'Policy Pinned Generated', 'name_source': 'generated', 'name_revision': 1, 'name_policy_revision': 1}, 'Policy Pinned Generated'),
])
async def test_sql_directory_and_effective_index_honor_local_manual_optout(app_factory, tmp_path, native_meta, expected):
    from pathlib import Path
    app = app_factory()
    workspace = Path(app.default_workspace)
    # Create a non-history-managed local session with an explicit manual opt-out.
    local = app._new_session({'title': 'Local Manual Name', 'workspace': str(workspace)})
    sid = local['id']
    local.update(title='Local Manual Name', titleSource='manual', autoName=False, historyManaged=False, nativeNameRevision=1)
    other = app._new_session({'title': 'Selected other', 'workspace': str(workspace)})
    app._state['sessions'].extend([local, other])
    app._state['selectedSessionId'] = other['id']
    app._save()
    home = app.data_dir
    await app.close()

    # Seed a colliding native catalog row on disk without updating the local row.
    native_session(workspace, sid, metadata=native_meta)
    index = NativeHistory(amplifier_home(), cache_path=home / 'native-catalog.sqlite3')
    index.scan()
    index.close()

    restarted = app_factory(home=home)
    assert sid not in {row['id'] for row in restarted._state['sessions']}
    resolved = restarted.directory.resolve(sid)
    assert resolved['title'] == expected
    if expected == 'Local Manual Name':
        assert resolved['autoName'] is False
    state = {**restarted._state, 'view': {**restarted._state['view'], 'navChatScope': 'all', 'navFilter': ''}}
    page = restarted.directory.chats(state)
    item = next(row for row in page['items'] if row['id'] == sid)
    assert item['title'] == expected
    if expected == 'Local Manual Name':
        assert item['autoName'] is False
    await restarted.close()


def test_history_local_rows_migration_adds_and_backfills_external_agent(tmp_path):
    import sqlite3
    from amplifier_web import history_directory
    db = sqlite3.connect(tmp_path / 'legacy.sqlite3')
    old_columns = [name for name in history_directory.COLUMNS if name != 'external_agent']
    col_defs = ','.join(f'{name} ' + ('REAL' if name in {'created', 'recent'} else
        'INTEGER' if name in {'managed', 'available', 'agent_created', 'unread',
                              'execution', 'preparing', 'loading', 'notice_count', 'history_managed',
                              'auto_name', 'name_revision', 'name_policy_revision'} else 'TEXT')
        for name in old_columns)
    db.execute(f'CREATE TABLE history_local_rows ({col_defs}, startup INTEGER NOT NULL DEFAULT 0, PRIMARY KEY(id))')
    marks = ','.join('?' for _ in range(len(old_columns) + 1))
    ext_summary = json.dumps({'id': 'ext-1', 'title': 'External', 'externalAgent': {'id': 'soren', 'label': 'Soren'}})
    nat_summary = json.dumps({'id': 'nat-1', 'title': 'Native'})
    def row(sid, summary, startup):
        vals = {c: 0 for c in old_columns}
        vals.update(id=sid, title=sid, summary=summary, source='local', session_kind='root', ordinal=sid)
        return tuple(vals[c] for c in old_columns) + (startup,)
    db.execute(f'INSERT INTO history_local_rows VALUES({marks})', row('ext-1', ext_summary, 1))
    db.execute(f'INSERT INTO history_local_rows VALUES({marks})', row('nat-1', nat_summary, 0))
    db.commit()

    history_directory.initialize(db)
    rows = {sid: (ext, startup) for sid, ext, startup in db.execute(
        'SELECT id, external_agent, startup FROM history_local_rows'
    ).fetchall()}
    assert rows == {'ext-1': (1, 1), 'nat-1': (0, 0)}

    # Explicit-column sync after ALTER TABLE must not swap external_agent and startup.
    service = type('S', (), {'db': db, '_state': {'sessions': [], 'attentionRead': {}, 'runtimeControl': {}}})()
    directory = history_directory.HistoryDirectory(service)
    directory.sync([
        {'id': 'ext-2', 'title': 'External 2', 'workspace': str(tmp_path), 'status': 'idle',
         'sessionKind': 'root', 'externalAgent': {'id': 'soren', 'label': 'Soren'}},
    ], service._state)
    ext2 = db.execute('SELECT external_agent, startup FROM history_local_rows WHERE id=?', ('ext-2',)).fetchone()
    assert ext2 == (1, 0)
    db.close()
