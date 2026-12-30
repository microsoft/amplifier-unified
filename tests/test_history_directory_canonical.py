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


async def test_dormant_amplifier_owned_chat_tracks_workspace_availability_disappear_and_restore(app_factory, tmp_path):
    workspace = tmp_path / 'owned-ws'
    workspace.mkdir()
    app = app_factory()
    local = app._new_session({'title': 'Owned Chat', 'workspace': str(workspace)})
    sid = local['id']
    local.update(historyManaged=False, workspaceAvailable=True)
    native_session(workspace, sid, metadata={'name': 'Owned Chat', 'name_source': 'manual', 'name_revision': 1})
    other = app._new_session({'title': 'Selected other', 'workspace': app.default_workspace})
    app._state['sessions'].extend([local, other])
    app._state['selectedSessionId'] = other['id']
    app._save()
    home = app.data_dir
    await app.close()

    # Folder disappears while chat is dormant.
    moved = workspace.with_name('owned-ws-moved')
    workspace.rename(moved)
    index = NativeHistory(amplifier_home(), cache_path=home / 'native-catalog.sqlite3')
    index.scan()
    index.close()
    restored = app_factory(home=home)
    assert sid not in {row['id'] for row in restored._state['sessions']}
    assert restored.directory.resolve(sid)['workspaceAvailable'] is False
    await restored.close()

    # Folder is restored while the dormant local row itself is persisted as unavailable (available=0).
    import sqlite3 as _sqlite3
    with _sqlite3.connect(home / 'app.sqlite3') as _db:
        _db.execute('UPDATE history_local_rows SET available=0 WHERE id=?', (sid,))
        _db.commit()
    moved.rename(workspace)
    index = NativeHistory(amplifier_home(), cache_path=home / 'native-catalog.sqlite3')
    index.scan()
    index.close()
    restored_again = app_factory(home=home)
    assert sid not in {row['id'] for row in restored_again._state['sessions']}
    assert restored_again.directory.resolve(sid)['workspaceAvailable'] is True
    await restored_again.close()


async def test_reconcile_dormant_native_names_applies_unnamed_equal_revision_policy_change(app_factory, tmp_path):
    from pathlib import Path
    app = app_factory()
    workspace = Path(app.default_workspace)
    local = app._new_session({'title': 'Untitled conversation', 'workspace': str(workspace)})
    sid = local['id']
    local.update(title='Untitled conversation', titleSource='automatic', autoName=True,
                 historyManaged=False, nativeNameRevision=0, nativeNamePolicyRevision=0)
    other = app._new_session({'title': 'Selected other', 'workspace': str(workspace)})
    app._state['sessions'].extend([local, other])
    app._state['selectedSessionId'] = other['id']
    app._save()
    home = app.data_dir
    await app.close()

    # Unnamed native metadata with explicit name_auto=False at equal (0, 0) revisions.
    session_dir = native_session(workspace, sid, metadata={'name_auto': False, 'name_revision': 0, 'name_policy_revision': 0})
    raw_meta = json.loads((session_dir / 'metadata.json').read_text())
    raw_meta.pop('name', None)
    (session_dir / 'metadata.json').write_text(json.dumps(raw_meta))
    index = NativeHistory(amplifier_home(), cache_path=home / 'native-catalog.sqlite3')
    index.scan()
    index.close()

    restarted = app_factory(home=home)
    assert sid not in {row['id'] for row in restarted._state['sessions']}
    assert restarted.directory.resolve(sid)['autoName'] is True
    await restarted.history.refresh()
    assert restarted.directory.resolve(sid)['autoName'] is False
    # Second reconciliation is an idempotent no-op.
    assert restarted.directory.reconcile_dormant_native_names(restarted._state) is False
    await restarted.close()


async def test_reconcile_dormant_native_names_handles_null_local_auto_name_and_skips_optout_in_sql(app_factory, tmp_path, monkeypatch):
    from pathlib import Path
    from amplifier_web.native_catalog import NativeCatalog
    app = app_factory()
    workspace = Path(app.default_workspace)
    null_auto = app._new_session({'title': 'Same Title', 'workspace': str(workspace)})
    null_sid = null_auto['id']
    null_auto.update(title='Same Title', titleSource='generated', historyManaged=False,
                     nativeNameSource='generated', nativeNameRevision=1, nativeNamePolicyRevision=0)
    null_auto.pop('autoName', None)
    optout = app._new_session({'title': 'Manual Optout', 'workspace': str(workspace)})
    optout_sid = optout['id']
    optout.update(title='Manual Optout', titleSource='manual', autoName=False, historyManaged=False,
                  nativeNameRevision=1, nativeNamePolicyRevision=0)
    gen_optout = app._new_session({'title': 'Generated Old', 'workspace': str(workspace)})
    gen_sid = gen_optout['id']
    gen_optout.update(title='Generated Old', titleSource='generated', autoName=False, historyManaged=False,
                      nativeNameRevision=1, nativeNamePolicyRevision=0)
    other = app._new_session({'title': 'Selected other', 'workspace': str(workspace)})
    app._state['sessions'].extend([null_auto, optout, gen_optout, other])
    app._state['selectedSessionId'] = other['id']
    app._save()
    home = app.data_dir
    await app.close()

    native_session(workspace, null_sid, metadata={
        'name': 'Same Title', 'name_source': 'generated', 'name_auto': True,
        'name_revision': 1, 'name_policy_revision': 0,
    })
    native_session(workspace, optout_sid, metadata={
        'name': 'Generated Overwrite Attempt', 'name_source': 'generated',
        'name_revision': 2, 'name_policy_revision': 0,
    })
    native_session(workspace, gen_sid, metadata={
        'name': 'Generated Newer', 'name_source': 'generated',
        'name_revision': 2, 'name_policy_revision': 0,
    })
    index = NativeHistory(amplifier_home(), cache_path=home / 'native-catalog.sqlite3')
    index.scan()
    index.close()

    restarted = app_factory(home=home)
    assert restarted.directory.resolve(null_sid).get('autoName') is None
    decoded_ids = []
    original_row = NativeCatalog._row

    def spy_row(project_id, native_id, native_raw):
        decoded_ids.append(native_id)
        return original_row(project_id, native_id, native_raw)

    monkeypatch.setattr(NativeCatalog, '_row', staticmethod(spy_row))
    await restarted.history.refresh()
    # SQL opt-out filter must exclude manual opt-out rows before decoding NativeCatalog._row,
    # while still admitting non-manual (titleSource='generated', autoName=False) and NULL autoName rows.
    assert optout_sid not in decoded_ids
    assert null_sid in decoded_ids
    assert gen_sid in decoded_ids
    assert restarted.directory.resolve(null_sid)['autoName'] is True
    assert restarted.directory.resolve(gen_sid)['title'] == 'Generated Newer'
    assert restarted.directory.resolve(optout_sid)['title'] == 'Manual Optout'
    assert restarted.directory.resolve(optout_sid)['autoName'] is False
    # Re-running reconcile returns False and decodes zero rows.
    decoded_ids.clear()
    assert restarted.directory.reconcile_dormant_native_names(restarted._state) is False
    assert decoded_ids == []
    await restarted.close()


async def test_external_chat_preserves_workspace_availability_when_colliding_native_folder_is_missing(app_factory, tmp_path):
    workspace = tmp_path / 'ext-colliding-ws'
    workspace.mkdir()
    app = app_factory()
    ext = app._new_session({'title': 'Soren Chat', 'workspace': str(workspace)})
    esid = ext['id']
    ext['externalAgent'] = {'id': 'soren', 'label': 'Soren', 'transport': 'acp', 'remoteSessionId': 'remote-42'}
    ext['workspaceAvailable'] = True
    native_session(workspace, esid, metadata={'name': 'Colliding Native', 'name_source': 'manual', 'name_revision': 2})
    other = app._new_session({'title': 'Selected other', 'workspace': app.default_workspace})
    app._state['sessions'].extend([ext, other])
    app._state['selectedSessionId'] = other['id']
    app._save()
    home = app.data_dir
    await app.close()

    # Remove the folder so the colliding native row becomes unavailable in native-catalog.sqlite3.
    moved = workspace.with_name('ext-colliding-ws-missing')
    workspace.rename(moved)
    index = NativeHistory(amplifier_home(), cache_path=home / 'native-catalog.sqlite3')
    index.scan()
    index.close()

    restarted = app_factory(home=home)
    assert esid not in {row['id'] for row in restarted._state['sessions']}
    resolved = restarted.directory.resolve(esid)
    assert resolved['title'] == 'Soren Chat'
    assert resolved['workspaceAvailable'] is True
    await restarted.close()


@pytest.mark.parametrize('native_meta', [
    {'name': 'Stale Native Generated Title', 'name_source': 'generated', 'name_revision': 1},
    {'name': 'Stale Native Manual Title', 'name_source': 'manual', 'name_revision': 5},
])
async def test_external_agent_rename_is_not_masked_by_colliding_native_metadata(app_factory, tmp_path, native_meta):
    from test_acp_participant import peer
    app = app_factory()
    app.server_config = {'externalAgents': [peer(tmp_path)]}
    receipt = await app.dispatch('session.create', {
        'workspace': app.default_workspace,
        'externalAgentId': 'fixture',
    }, command_id='create-ext-rename')
    sid = receipt['result']['sessionId']
    # Create a stray native session directory with the same UUID (e.g. from an earlier
    # routing bug or external artifact) carrying a colliding native name.
    from pathlib import Path
    native_session(Path(app.default_workspace), sid, metadata=native_meta)
    await app.history.refresh()
    # Even if a pre-fix record already carried nativeNameRevision=1, renaming must stick.
    session = app._session(sid, hydrate=False)
    session['nativeNameRevision'] = 1
    await app.dispatch('session.rename', {'id': sid, 'title': 'Soren Chat'})

    stale_title = native_meta['name']

    def assert_visible(service):
        resolved = service.directory.resolve(sid)
        assert resolved['title'] == 'Soren Chat'
        assert resolved['autoName'] is False
        state = {**service._state, 'view': {**service._state['view'], 'navChatScope': 'all', 'navFilter': ''}}
        page = service.directory.chats(state)
        matches = [row for row in page['items'] if row['id'] == sid or row.get('title') == stale_title]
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


@pytest.mark.parametrize('auto_name,native_meta,expected', [
    (False, {'name': 'Generated Native Name', 'name_source': 'generated', 'name_revision': 1}, 'Local Manual Name'),
    (None, {'name': 'Generated Native Name', 'name_source': 'generated', 'name_revision': 1}, 'Generated Native Name'),
    (False, {'name': 'CLI Manual Name', 'name_source': 'manual', 'name_revision': 1}, 'CLI Manual Name'),
    (False, {'name': 'Legacy Unclassified Name', 'name_revision': 1}, 'Legacy Unclassified Name'),
    (False, {'name': 'Policy Pinned Generated', 'name_source': 'generated', 'name_revision': 1, 'name_policy_revision': 1}, 'Policy Pinned Generated'),
])
async def test_local_row_is_sole_sql_read_authority_and_refresh_reconciles_dormant_native_names(
    app_factory, tmp_path, auto_name, native_meta, expected
):
    from pathlib import Path
    app = app_factory()
    workspace = Path(app.default_workspace)
    # Create an Amplifier-owned (historyManaged=False) local session with a manual title and optional autoName opt-out.
    local = app._new_session({'title': 'Local Manual Name', 'workspace': str(workspace)})
    sid = local['id']
    local.update(title='Local Manual Name', titleSource='manual', historyManaged=False, nativeNameRevision=1)
    if auto_name is None:
        local.pop('autoName', None)
    else:
        local['autoName'] = auto_name
    other = app._new_session({'title': 'Selected other', 'workspace': str(workspace)})
    app._state['sessions'].extend([local, other])
    app._state['selectedSessionId'] = other['id']
    app._save()
    home = app.data_dir
    await app.close()

    # Seed an updated native catalog row on disk without refreshing the app yet.
    native_session(workspace, sid, metadata=native_meta)
    index = NativeHistory(amplifier_home(), cache_path=home / 'native-catalog.sqlite3')
    index.scan()
    index.close()

    restarted = app_factory(home=home)
    assert sid not in {row['id'] for row in restarted._state['sessions']}
    state = {**restarted._state, 'view': {**restarted._state['view'], 'navChatScope': 'all', 'navFilter': ''}}

    # Before refresh: history_local_rows is the sole SQL read authority (no per-query native title overlay).
    assert restarted.directory.resolve(sid)['title'] == 'Local Manual Name'
    pre_item = next(row for row in restarted.directory.chats(state)['items'] if row['id'] == sid)
    assert pre_item['title'] == 'Local Manual Name'

    # On startup/full refresh: reconcile_dormant_native_names pushes canonical native changes into history_local_rows.
    await restarted.history.refresh()
    assert sid not in {row['id'] for row in restarted._state['sessions']}
    resolved = restarted.directory.resolve(sid)
    assert resolved['title'] == expected
    if expected == 'Local Manual Name':
        assert resolved['autoName'] is False
    page = restarted.directory.chats(state)
    item = next(row for row in page['items'] if row['id'] == sid)
    assert item['title'] == expected
    if expected == 'Local Manual Name':
        assert item['autoName'] is False
    await restarted.close()


def test_legacy_external_side_table_cleanup_and_rollback_compatibility(tmp_path):
    import sqlite3
    from amplifier_web import history_directory
    db = sqlite3.connect(tmp_path / 'legacy.sqlite3')
    col_defs = ','.join(f'{name} ' + ('REAL' if name in {'created', 'recent'} else
        'INTEGER' if name in {'managed', 'available', 'agent_created', 'unread',
                              'execution', 'preparing', 'loading', 'notice_count', 'history_managed',
                              'auto_name', 'name_revision', 'name_policy_revision'} else 'TEXT')
        for name in history_directory.COLUMNS)
    db.execute(f'CREATE TABLE history_local_rows ({col_defs}, startup INTEGER NOT NULL DEFAULT 0, PRIMARY KEY(id))')
    # Seed legacy history_local_external table + triggers (including PR #3366's hle epoch trigger).
    db.execute('CREATE TABLE history_local_external(id TEXT PRIMARY KEY)')
    db.execute("INSERT INTO history_local_external(id) VALUES ('ext-1')")
    db.execute('CREATE TABLE history_local_epoch(id INTEGER PRIMARY KEY CHECK(id=1), epoch INTEGER NOT NULL DEFAULT 0)')
    db.execute('INSERT INTO history_local_epoch VALUES(1, 0)')
    db.execute(
        'CREATE TRIGGER history_local_external_ai AFTER INSERT ON history_local_rows BEGIN '
        'DELETE FROM history_local_external WHERE id=NEW.id; END'
    )
    db.execute(
        'CREATE TRIGGER history_local_external_au AFTER UPDATE OF summary ON history_local_rows BEGIN '
        'DELETE FROM history_local_external WHERE id=NEW.id; END'
    )
    db.execute(
        'CREATE TRIGGER history_local_external_ad AFTER DELETE ON history_local_rows BEGIN '
        'DELETE FROM history_local_external WHERE id=OLD.id; END'
    )
    db.execute(
        'CREATE TRIGGER history_local_epoch_hle_ai AFTER INSERT ON history_local_external BEGIN '
        'UPDATE history_local_epoch SET epoch=epoch+1 WHERE id=1; END'
    )
    marks = ','.join('?' for _ in range(len(history_directory.COLUMNS) + 1))
    ext_summary = json.dumps({'id': 'ext-1', 'title': 'External', 'externalAgent': {'id': 'soren', 'label': 'Soren'}})
    nat_summary = json.dumps({'id': 'nat-1', 'title': 'Native'})
    def row(sid, summary, startup):
        vals = {c: 0 for c in history_directory.COLUMNS}
        vals.update(id=sid, title=sid, summary=summary, source='local', session_kind='root', ordinal=sid)
        return tuple(vals[c] for c in history_directory.COLUMNS) + (startup,)
    db.execute(f'INSERT INTO history_local_rows VALUES({marks})', row('ext-1', ext_summary, 1))
    db.execute(f'INSERT INTO history_local_rows VALUES({marks})', row('nat-1', nat_summary, 0))
    db.execute(f'INSERT INTO history_local_rows VALUES({marks})', row('bad-json', '{not json', 0))
    db.execute('CREATE TABLE navigation_fact_versions(version INTEGER PRIMARY KEY)')
    db.execute('INSERT INTO navigation_fact_versions VALUES(3)')
    db.execute('CREATE TABLE managed_deletions(id TEXT PRIMARY KEY, token TEXT, phase TEXT, value TEXT)')
    db.commit()

    # Initialization atomically retires legacy side table and its triggers without altering history_local_rows's 38-column layout.
    history_directory.initialize(db)
    assert db.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name='history_local_external'"
    ).fetchone() is None
    assert db.execute(
        "SELECT name FROM sqlite_master WHERE type='trigger' AND "
        "(name LIKE 'history_local_external_%' OR name LIKE 'history_local_epoch_hle_%')"
    ).fetchall() == []
    assert len(db.execute('PRAGMA table_info(history_local_rows)').fetchall()) == len(history_directory.COLUMNS) + 1

    # Rollback safety: positional 38-value inserts into history_local_rows continue to work,
    # and dormant rollback external chats keep their local title against colliding native manual rows
    # without needing any side table or triggers.
    db.execute(f'INSERT OR REPLACE INTO history_local_rows VALUES({marks})', row('nat-old-host', nat_summary, 0))
    rollback_ext_summary = json.dumps({'id': 'ext-rollback', 'title': 'Rollback External', 'externalAgent': {'id': 'soren', 'label': 'Soren'}})
    db.execute(f'INSERT OR REPLACE INTO history_local_rows VALUES({marks})', row('ext-rollback', rollback_ext_summary, 0))
    db.commit()

    from amplifier_web.native_catalog import NativeCatalog
    workspace = tmp_path / 'rollback-ws'
    workspace.mkdir()
    native_session(workspace, 'ext-rollback', metadata={'name': 'Colliding Native Manual', 'name_source': 'manual', 'name_revision': 5})
    native_session(workspace, 'bad-json', metadata={'name': 'Colliding Bad JSON', 'name_source': 'manual', 'name_revision': 5})
    catalog = NativeCatalog(tmp_path / 'rollback-native.sqlite3', amplifier_home())
    index = NativeHistory(amplifier_home(), cache_path=catalog.path)
    index.scan()
    index.close()
    proj = project_slug(workspace)
    db.execute('UPDATE history_local_rows SET native_project=?, native_id=?, title=? WHERE id=?',
               (proj, 'ext-rollback', 'Rollback External', 'ext-rollback'))
    db.execute('UPDATE history_local_rows SET native_project=?, native_id=?, title=? WHERE id=?',
               (proj, 'bad-json', 'Bad JSON Local', 'bad-json'))
    db.commit()

    service = type('S', (), {'db': db, '_state': {'sessions': [], 'attentionRead': {}, 'runtimeControl': {}}})()
    directory = history_directory.HistoryDirectory(service)
    directory.bind(catalog)
    assert directory.resolve('ext-rollback')['title'] == 'Rollback External'
    # Dormant reconciliation skips external chats and tolerates corrupt JSON without failing.
    assert directory.reconcile_dormant_native_names(service._state) is False
    assert directory.resolve('ext-rollback')['title'] == 'Rollback External'
    db.close()


def test_merge_native_metadata_single_owner_and_dormant_title_source_parity():
    from amplifier_web.naming import merge_native_metadata

    native_manual = {
        'nativeProject': 'proj', 'nativeIdentity': 'chat-1',
        'name': 'CLI Renamed', 'title': 'CLI Renamed', 'nameSource': 'manual',
        'autoName': False, 'nameRevision': 2, 'namePolicyRevision': 1,
    }
    # External-agent rows are never modified by native metadata.
    ext = {'id': 'chat-1', 'title': 'Soren Chat', 'titleSource': 'manual', 'autoName': False, 'externalAgent': {'id': 'soren'}}
    assert merge_native_metadata(ext, native_manual) == (False, False)
    assert ext['title'] == 'Soren Chat'

    # Non-history-managed dormant row updates both title and titleSource when native manual name wins.
    dormant = {'id': 'chat-1', 'title': 'Old Auto', 'titleSource': 'automatic', 'autoName': True,
               'historyManaged': False, 'nativeNameRevision': 1, 'nativeNamePolicyRevision': 0}
    changed, name_current = merge_native_metadata(dormant, native_manual)
    assert (changed, name_current) == (True, True)
    assert dormant['title'] == 'CLI Renamed'
    assert dormant['titleSource'] == 'manual'
    assert dormant['autoName'] is False
    assert dormant['nativeNameRevision'] == 2
    assert dormant['nativeNamePolicyRevision'] == 1
    # Re-applying the same native row is idempotent.
    assert merge_native_metadata(dormant, native_manual) == (False, True)

    # Local manual opt-out blocks unpinned generated native names.
    optout = {'id': 'chat-1', 'title': 'My Manual', 'titleSource': 'manual', 'autoName': False,
              'historyManaged': False, 'nativeNameRevision': 1, 'nativeNamePolicyRevision': 0}
    native_gen = {
        'nativeProject': 'proj', 'nativeIdentity': 'chat-1',
        'name': 'Generated', 'title': 'Generated', 'nameSource': 'generated',
        'autoName': True, 'nameRevision': 1, 'namePolicyRevision': 0,
    }
    assert merge_native_metadata(optout, native_gen) == (False, False)
    assert optout['title'] == 'My Manual'
    assert optout['autoName'] is False

    # Policy-revision ordering: newer name revision updates title, older policy revision keeps local autoName.
    policy_guarded = {'id': 'chat-1', 'title': 'Old', 'titleSource': 'generated', 'autoName': False,
                      'historyManaged': False, 'nativeNameRevision': 1, 'nativeNamePolicyRevision': 3}
    native_older_policy = {
        'nativeProject': 'proj', 'nativeIdentity': 'chat-1',
        'name': 'Newer Name', 'title': 'Newer Name', 'nameSource': 'generated',
        'autoName': True, 'nameRevision': 2, 'namePolicyRevision': 1,
    }
    assert merge_native_metadata(policy_guarded, native_older_policy) == (True, True)
    assert policy_guarded['title'] == 'Newer Name'
    assert policy_guarded['autoName'] is False
    assert policy_guarded['nativeNamePolicyRevision'] == 3

    # History-managed row preserves local manual provenance and confirmed proof allows revision rollback.
    managed = {'id': 'chat-1', 'title': 'Older Title', 'titleSource': 'manual', 'autoName': False,
               'historyManaged': True, 'nativeNameRevision': 5, 'nativeNamePolicyRevision': 2}
    native_reset = {
        'nativeProject': 'proj', 'nativeIdentity': 'chat-1',
        'name': 'Reset Native', 'title': 'Reset Native', 'nameSource': 'generated',
        'autoName': True, 'nameRevision': 1, 'namePolicyRevision': 0,
    }
    proofs = {('proj', 'chat-1'): {(5, 2, 'Older Title')}}
    assert merge_native_metadata(managed, native_reset, naming_proofs=proofs) == (True, True)
    assert managed['title'] == 'Reset Native'
    assert managed['titleSource'] == 'manual'
    assert managed['nativeNameRevision'] == 1
    assert managed['nativeNamePolicyRevision'] == 0


def test_dormant_refresh_native_updates_title_source_parity(tmp_path):
    import sqlite3
    from amplifier_web import history_directory
    from amplifier_web.history_directory_observations import initialize as obs_init

    db = sqlite3.connect(':memory:')
    history_directory.initialize(db)
    obs_init(db)
    service = type('S', (), {'db': db, '_state': {'sessions': [], 'attentionRead': {}, 'runtimeControl': {}}})()
    directory = history_directory.HistoryDirectory(service, db=db)
    dormant_row = {
        'id': 'dormant-1',
        'title': 'Initial Auto',
        'titleSource': 'automatic',
        'autoName': True,
        'historyManaged': False,
        'workspace': str(tmp_path),
        'status': 'idle',
        'sessionKind': 'root',
        'nativeProject': 'proj-1',
        'nativeIdentity': 'dormant-1',
        'nativeNameRevision': 1,
    }
    managed_row = {
        'id': 'managed-1',
        'title': 'Managed Title',
        'description': 'Keep Description',
        'titleSource': 'native',
        'autoName': True,
        'historyManaged': True,
        'workspace': str(tmp_path),
        'status': 'idle',
        'sessionKind': 'root',
        'nativeProject': 'proj-1',
        'nativeIdentity': 'managed-1',
        'nativeNameRevision': 5,
    }
    directory.sync([dormant_row, managed_row], service._state)
    directory.refresh_native(
        [
            {
                'nativeProject': 'proj-1',
                'nativeIdentity': 'dormant-1',
                'name': 'CLI Renamed',
                'title': 'CLI Renamed',
                'nameSource': 'manual',
                'autoName': False,
                'nameRevision': 2,
                'namePolicyRevision': 1,
                'workspace': str(tmp_path),
                'workspaceId': 'ws-1',
            },
            {
                'nativeProject': 'proj-1',
                'nativeIdentity': 'managed-1',
                'name': 'Stale Name',
                'title': 'Stale Name',
                'description': 'Stale Description',
                'nameSource': 'generated',
                'autoName': True,
                'nameRevision': 1,
                'namePolicyRevision': 0,
                'workspace': str(tmp_path),
                'workspaceId': 'ws-1',
            },
        ],
        [],
        service._state,
    )
    saved_summary = json.loads(
        db.execute('SELECT summary FROM history_local_rows WHERE id=?', ('dormant-1',)).fetchone()[0]
    )
    assert saved_summary['title'] == 'CLI Renamed'
    assert saved_summary['titleSource'] == 'manual'
    assert saved_summary['autoName'] is False
    assert saved_summary['nativeNameRevision'] == 2
    assert saved_summary['nativeNamePolicyRevision'] == 1
    # Stale native revision must not overwrite description on a dormant history-managed row.
    managed_summary = json.loads(
        db.execute('SELECT summary FROM history_local_rows WHERE id=?', ('managed-1',)).fetchone()[0]
    )
    assert managed_summary['title'] == 'Managed Title'
    assert managed_summary['description'] == 'Keep Description'
    db.close()


async def test_naming_rename_helper_handles_native_and_external_uniformly(app_factory):
    from pathlib import Path
    from amplifier_foundation.session.metadata import SessionMetadataStore
    from amplifier_web.cold_display import ColdRecord, MARKER
    from amplifier_web.naming import rename as rename_session

    app = app_factory()
    workspace = Path(app.default_workspace)
    # Direct helper rejects blank/whitespace titles without mutating the record.
    blank_target = {'id': 'blank-1', 'title': 'Keep Me', 'titleSource': 'automatic', 'autoName': True}
    with pytest.raises(ValueError, match='Enter a title.'):
        rename_session(app.data_dir, blank_target, '   ')
    assert blank_target['title'] == 'Keep Me'
    assert blank_target['autoName'] is True

    # ColdRecord rename must never hydrate cold body fields (external or native).
    class NoHydration:
        def __getattr__(self, name):
            raise AssertionError(f'ColdRecord should not be hydrated during rename ({name})')

    cold_ext = ColdRecord({
        'id': 'cold-ext',
        'title': 'Before',
        'externalAgent': {'id': 'soren'},
        MARKER: {'messages': {'$resource': 'a' * 64}},
    }, NoHydration())
    rename_session(app.data_dir, cold_ext, 'After Cold Rename')
    assert dict.get(cold_ext, 'title') == 'After Cold Rename'
    assert dict.get(cold_ext, 'titleSource') == 'manual'
    assert dict.get(cold_ext, 'autoName') is False
    assert 'messages' in dict.get(cold_ext, MARKER)
    assert not dict.__contains__(cold_ext, 'messages')

    cold_native_dir = native_session(workspace, 'cold-nat', metadata={'name': 'Before Native', 'name_source': 'generated', 'name_revision': 1})
    cold_native = ColdRecord({
        'id': 'cold-nat',
        'title': 'Before Native',
        'workspace': str(workspace),
        'nativeProject': project_slug(workspace),
        'nativeIdentity': 'cold-nat',
        MARKER: {'messages': {'$resource': 'b' * 64}},
    }, NoHydration())
    rename_session(app.data_dir, cold_native, 'After Native Cold Rename')
    assert dict.get(cold_native, 'title') == 'After Native Cold Rename'
    assert 'messages' in dict.get(cold_native, MARKER)
    assert not dict.__contains__(cold_native, 'messages')
    assert SessionMetadataStore(cold_native_dir).read()['name'] == 'After Native Cold Rename'

    # Native session: rename updates local display metadata and mirrors to metadata.json.
    native = app._new_session({'title': 'Auto Title', 'workspace': str(workspace)})
    nsid = native['id']
    native_dir = native_session(workspace, nsid, metadata={'name': 'Auto Title', 'name_source': 'generated', 'name_revision': 1})
    app._state['sessions'].append(native)
    app._save()
    await app.dispatch('session.rename', {'id': nsid, 'title': '  Renamed Native  '})
    updated_native = app._session(nsid, hydrate=False)
    assert updated_native['title'] == 'Renamed Native'
    assert updated_native['titleSource'] == 'manual'
    assert updated_native['autoName'] is False
    assert SessionMetadataStore(native_dir).read()['name'] == 'Renamed Native'

    # External session without native dir: rename never creates a native session directory.
    ext_clean = app._new_session({'title': 'Soren Clean', 'workspace': str(workspace)})
    clean_id = ext_clean['id']
    ext_clean['externalAgent'] = {'id': 'soren', 'label': 'Soren', 'transport': 'acp', 'remoteSessionId': 'remote-8'}
    app._state['sessions'].append(ext_clean)
    app._save()
    await app.dispatch('session.rename', {'id': clean_id, 'title': '  Soren Clean New  '})
    assert app._session(clean_id, hydrate=False)['title'] == 'Soren Clean New'
    assert not (amplifier_home() / 'projects' / project_slug(workspace) / 'sessions' / clean_id).exists()

    # External session with colliding native dir: rename leaves colliding metadata.json untouched.
    ext = app._new_session({'title': 'Soren Old', 'workspace': str(workspace)})
    esid = ext['id']
    ext['externalAgent'] = {'id': 'soren', 'label': 'Soren', 'transport': 'acp', 'remoteSessionId': 'remote-9'}
    colliding_dir = native_session(workspace, esid, metadata={'name': 'Colliding Native', 'name_source': 'generated', 'name_revision': 1})
    app._state['sessions'].append(ext)
    app._save()
    await app.dispatch('session.rename', {'id': esid, 'title': '  Soren New  '})
    updated_ext = app._session(esid, hydrate=False)
    assert updated_ext['title'] == 'Soren New'
    assert updated_ext['titleSource'] == 'manual'
    assert updated_ext['autoName'] is False
    assert SessionMetadataStore(colliding_dir).read()['name'] == 'Colliding Native'
