"""Explicit maintenance includes dormant owners without making them resident."""
import asyncio
import copy
import json
import tarfile
import time

import pytest

from amplifier_web.host.storage import SessionStore
from amplifier_web.management import Management
from amplifier_web.recovery import backup, reset
from amplifier_web.state_records import load, load_owner
from amplifier_web.updates import UpdateManager
from test_automatic_history import app_factory


def seed_local(app, workspace, *, count=4):
    rows=[]
    for number in range(count):
        row=app._new_session({'workspace':str(workspace),'title':f'Keep local title {number}'})
        row.update(createdAt=1,updatedAt=1,status='idle')
        row['messages']=[{'id':f'original-{number}','role':'assistant','text':f'Saved display {number}','createdAt':1}]
        SessionStore.for_app(app.data_dir,row['workspace']).save(row['id'],
            [{'role':'assistant','content':f'Canonical transcript {number}'}],
            {'working_dir':row['workspace'],'name':'Original imported title','bundle_name':'anchors'})
        rows.append(row)
    app._state['sessions'].extend(rows)
    app._state['selectedSessionId']=rows[0]['id']
    app._save()
    return rows


async def test_backup_includes_dormant_workspace_files_and_worker_without_admission(app_factory,tmp_path):
    app=app_factory()
    workspace=tmp_path/'dormant-workspace';workspace.mkdir()
    rows=seed_local(app,workspace)
    active=app._new_session({'title':'Selected elsewhere'})
    app._state['sessions'].append(active)
    app._state['selectedSessionId']=active['id']
    rows[-1]['workers']=[{'id':'saved-worker','status':'completed'}]
    SessionStore.for_app(app.data_dir,str(workspace)).save('saved-worker',
        [{'role':'assistant','content':'Saved worker transcript'}],{})
    settings=workspace/'.amplifier'/'settings.yaml'
    settings.parent.mkdir(exist_ok=True);settings.write_text('bundle: anchors\n')
    app._save()
    await app.close()
    restored=app_factory(home=app.data_dir)
    assert {row['id'] for row in restored._state['sessions']}=={active['id']}
    result=await backup(restored)
    with tarfile.open(result['backup']) as archive:
        names=archive.getnames()
        for row in rows:
            assert any(name.endswith('/'+row['id']+'/transcript.jsonl') for name in names)
        assert any(name.endswith('/saved-worker/transcript.jsonl') for name in names)
        assert any(name.startswith('workspace-settings/') and name.endswith('/settings.yaml') for name in names)
    assert {row['id'] for row in restored._state['sessions']}=={active['id']}
    assert not restored.runtime.started and not restored.runtime.sent


async def test_cleanup_previews_dormant_owners_preserves_recent_and_publishing_then_allows_reimport(app_factory,tmp_path,monkeypatch):
    app=app_factory()
    rows=seed_local(app,tmp_path)
    rows[2]['messages'][-1]['createdAt']=time.time()
    app._save()
    await app.close()
    restored=app_factory(home=app.data_dir)
    monkeypatch.setattr(restored.publishing,'owns_records',lambda identity:identity==rows[3]['id'])
    manager=Management(restored)
    before=copy.deepcopy(load_owner(restored.db,rows[1]['id']))
    await manager.perform('history.cleanup',{'days':1,'purge':True})
    assert {row['id'] for row in restored.state['cleanupPreview']['sessions']}=={rows[1]['id']}
    assert load_owner(restored.db,rows[1]['id'])==before
    assert {row['id'] for row in restored._state['sessions']}=={rows[0]['id']}
    await manager.perform('history.cleanup',{'days':1,'apply':True,'purge':True,
        'confirmationToken':restored.state['cleanupPreview']['confirmationToken']})
    assert load_owner(restored.db,rows[1]['id'])==(None,None)
    assert len(load(restored.db)['sessions'])==3
    assert restored.directory.resolve(rows[1]['id']) is None
    await restored.close()
    again=app_factory(home=app.data_dir)
    assert again.directory.resolve(rows[1]['id']) is None
    await Management(again).perform('history.import',{'id':rows[1]['id']})
    assert again.directory.resolve(rows[1]['id']) is not None
    assert len(load(again.db)['sessions'])==4
    assert again._session()['messages'][0]['text']=='Canonical transcript 1'
    assert not again.runtime.started and not again.runtime.sent


async def cleanup_review(manager, *, days=30, purge=False, source=None):
    await manager.perform('history.cleanup', {'days': days, 'purge': purge}, source=source)
    review = copy.deepcopy(manager.service.state['cleanupPreview'])
    return review, {'days': days, 'purge': purge, 'apply': True,
                    'confirmationToken': review.get('confirmationToken', 'missing-original-binding')}


async def test_cleanup_refuses_apply_without_review(app_factory, tmp_path):
    app = app_factory()
    rows = seed_local(app, tmp_path, count=2)
    with pytest.raises(ValueError, match='Preview'):
        await Management(app).perform('history.cleanup', {'days': 30, 'apply': True})
    assert app.directory.resolve(rows[1]['id']) is not None


@pytest.mark.parametrize('change', [{'days': 1}, {'purge': True}])
async def test_cleanup_refuses_changed_review_criteria(app_factory, tmp_path, change):
    app = app_factory()
    rows = seed_local(app, tmp_path, count=2)
    manager = Management(app)
    _, args = await cleanup_review(manager)
    with pytest.raises(ValueError, match='changed'):
        await manager.perform('history.cleanup', {**args, **change})
    assert app.directory.resolve(rows[1]['id']) is not None


async def test_cleanup_refuses_new_eligible_session_instead_of_growing_review(app_factory, tmp_path):
    app = app_factory()
    rows = seed_local(app, tmp_path, count=2)
    manager = Management(app)
    review, args = await cleanup_review(manager)
    added = app._new_session({'title': 'Never reviewed'})
    added.update(createdAt=1, updatedAt=1, status='idle')
    app._state['sessions'].append(added)
    app._save()
    assert {row['id'] for row in review['sessions']} == {rows[1]['id']}
    with pytest.raises(ValueError, match='changed'):
        await manager.perform('history.cleanup', args)
    assert all(app.directory.resolve(sid) is not None for sid in (rows[1]['id'], added['id']))


@pytest.mark.parametrize('change', ['disappeared', 'active', 'selected', 'publishing',
                                  'activity', 'title', 'workspace', 'nativeIdentity'])
async def test_cleanup_refuses_changed_reviewed_session(app_factory, tmp_path, monkeypatch, change):
    app = app_factory()
    rows = seed_local(app, tmp_path, count=2)
    target = rows[1]
    manager = Management(app)
    _, args = await cleanup_review(manager)
    if change == 'disappeared':
        app.history.hide_session(target)
        app.forget_session_records({target['id']})
        app._state['sessions'].remove(target)
        app._publish_full(reason='Synthetic disappearance before cleanup apply')
    elif change == 'selected':
        app.state['selectedSessionId'] = target['id']
    elif change == 'publishing':
        monkeypatch.setattr(app.publishing, 'owns_records', lambda sid: sid == target['id'])
    else:
        target.update({'active': {'status': 'working'},
                       'activity': {'updatedAt': 2},  # Still old enough: exact activity changed.
                       'title': {'title': 'Different reviewed title'},
                       'nativeIdentity': {'nativeIdentity': 'different-native-session'},
                       'workspace': {'workspace': str(tmp_path/'other-project')}}[change])
    hidden = []
    monkeypatch.setattr(app.history, 'hide_session', lambda row: hidden.append(row['id']))
    with pytest.raises(ValueError, match='changed|Preview|identities'):
        await manager.perform('history.cleanup', args)
    assert hidden == []


@pytest.mark.parametrize('token', [None, '', 'not-issued', '0'*32])
async def test_cleanup_rejects_invalid_binding_without_effects(app_factory, tmp_path, token):
    app = app_factory()
    rows = seed_local(app, tmp_path, count=2)
    manager = Management(app)
    _, args = await cleanup_review(manager)
    args['confirmationToken'] = token
    with pytest.raises(ValueError, match='Preview'):
        await manager.perform('history.cleanup', args)
    assert app.directory.resolve(rows[1]['id']) is not None


async def test_cleanup_token_is_bound_to_client_and_caller(app_factory, tmp_path):
    app = app_factory()
    rows = seed_local(app, tmp_path, count=2)
    manager = Management(app)
    for client in ('reviewer', 'other-browser'):
        app.clients.attach(client)
    source = {'origin': 'agent', 'callerSessionId': rows[0]['id']}
    with app.clients.bind('reviewer'):
        _, args = await cleanup_review(manager, source=source)
    with app.clients.bind('other-browser'), pytest.raises(ValueError, match='Preview'):
        await manager.perform('history.cleanup', args, source=source)
    with app.clients.bind('reviewer'):
        with pytest.raises(ValueError, match='Preview'):
            await manager.perform('history.cleanup', args,
                                  source={**source, 'callerSessionId': 'another-caller'})
        await manager.perform('history.cleanup', args, source=source)
    assert app.directory.resolve(rows[1]['id']) is None


async def test_cleanup_new_preview_supersedes_and_restart_requires_review(app_factory, tmp_path):
    app = app_factory()
    rows = seed_local(app, tmp_path, count=2)
    manager = Management(app)
    first, old = await cleanup_review(manager)
    second, current = await cleanup_review(manager)
    assert first['confirmationToken'] != second['confirmationToken']
    with pytest.raises(ValueError, match='Preview'):
        await manager.perform('history.cleanup', old)
    # Public persisted preview is display, never execution authority.
    with pytest.raises(ValueError, match='Preview'):
        await Management(app).perform('history.cleanup', current)
    assert app.directory.resolve(rows[1]['id']) is not None


@pytest.mark.parametrize('purge', [False, True])
async def test_cleanup_exact_review_keeps_shared_history_and_consumes_token(app_factory, tmp_path, purge):
    app = app_factory()
    rows = seed_local(app, tmp_path, count=3)
    # Repeated titles must not conflate exact identities.
    for row in rows:
        row['title'] = 'Same title'
    app._save()
    local = SessionStore(app.data_dir/'sessions').directory(rows[1]['id'])
    local.mkdir(parents=True)
    (local/'legacy.txt').write_text('Only explicitly requested legacy purge')
    shared = SessionStore.for_app(app.data_dir, rows[1]['workspace']).directory(rows[1]['id'])
    shared_before = (shared/'transcript.jsonl').read_bytes()
    manager = Management(app)
    review, args = await cleanup_review(manager, purge=purge)
    assert review['days'] == 30 and review['purge'] is purge and not review['applied']
    assert len({row['id'] for row in review['sessions']}) == 2
    # Preview/cancel-without-submit has no effect.
    assert local.exists() and all(app.directory.resolve(row['id']) for row in rows)
    await manager.perform('history.cleanup', args)
    assert app.state['cleanupPreview']['applied']
    assert 'confirmationToken' not in app.state['cleanupPreview']
    assert app.directory.resolve(rows[0]['id']) is not None
    assert all(app.directory.resolve(row['id']) is None for row in rows[1:])
    assert local.exists() is not purge
    assert (shared/'transcript.jsonl').read_bytes() == shared_before
    with pytest.raises(ValueError, match='Preview'):
        await manager.perform('history.cleanup', args)
    assert not app.runtime.started and not app.runtime.sent


async def test_cleanup_rejects_ambiguous_duplicate_ids(app_factory, tmp_path, monkeypatch):
    app = app_factory()
    rows = seed_local(app, tmp_path, count=2)
    manager = Management(app)
    _, args = await cleanup_review(manager)
    # Exercise the real producer before its ID-keyed overlays can collapse rows.
    app._state['sessions'].append(dict(rows[1]))
    with pytest.raises(ValueError, match='identities'):
        await manager.perform('history.cleanup', args)
    assert app.directory.resolve(rows[1]['id']) is not None


async def test_cleanup_dormant_owner_uses_current_canonical_activity(app_factory, tmp_path, monkeypatch):
    app = app_factory()
    rows = seed_local(app, tmp_path, count=2)
    await app.close()
    app = app_factory(home=app.data_dir)
    assert rows[1]['id'] not in {row['id'] for row in app._state['sessions']}
    manager = Management(app)
    _, args = await cleanup_review(manager)
    select = app.directory.select
    def canonical_change(*values, **options):
        result = select(*values, **options)
        for row in result:
            if row['id'] == rows[1]['id']:
                row['updatedAt'] = time.time()
        return result
    monkeypatch.setattr(app.directory, 'select', canonical_change)
    with pytest.raises(ValueError, match='changed'):
        await manager.perform('history.cleanup', args)
    assert load_owner(app.db, rows[1]['id'])[0] is not None


async def test_cleanup_resident_keeps_current_directory_facts_without_mutating_owner(app_factory, tmp_path, monkeypatch):
    app = app_factory()
    rows = seed_local(app, tmp_path, count=2)
    before = copy.deepcopy(rows[1])
    manager = Management(app)
    _, args = await cleanup_review(manager)
    select = app.directory.select
    def canonical_rename(*values, **options):
        result = select(*values, **options)
        for row in result:
            if row['id'] == rows[1]['id']:
                row['title'] = 'New canonical title'
        return result
    monkeypatch.setattr(app.directory, 'select', canonical_rename)
    with pytest.raises(ValueError, match='changed'):
        await manager.perform('history.cleanup', args)
    assert rows[1] == before


@pytest.mark.parametrize('source', ['resident', 'directory'])
async def test_cleanup_rejects_same_public_id_for_different_scoped_owner(app_factory, tmp_path, monkeypatch, source):
    app = app_factory()
    rows = seed_local(app, tmp_path, count=2)
    manager = Management(app)
    _, args = await cleanup_review(manager)
    if source == 'resident':
        rows[1]['runtimeSessionId'] = 'different-native-id'
    else:
        select = app.directory.select
        def ambiguous_owner(*values, **options):
            result = select(*values, **options)
            for row in result:
                if row['id'] == rows[1]['id']:
                    row['workspace'] = str(tmp_path/'another-project')
            return result
        monkeypatch.setattr(app.directory, 'select', ambiguous_owner)
    with pytest.raises(ValueError, match='identities'):
        await manager.perform('history.cleanup', args)
    assert load_owner(app.db, rows[1]['id'])[0] is not None


async def test_cleanup_aliases_keep_effective_native_scope(app_factory, tmp_path):
    from amplifier_web.automatic_history import identity
    from amplifier_web.recovery import bulk_sessions
    from amplifier_web.session_files import project_slug
    app = app_factory()
    rows = seed_local(app, tmp_path, count=2)
    target = rows[1]
    target.update(runtimeSessionId='native-alias-target', nativeIdentity='native-alias-target',
                  nativeProject=project_slug(target['workspace']))
    app._save()
    before = copy.deepcopy(target)
    ordinary = bulk_sessions(app, include_native=True)
    cleanup = bulk_sessions(app, include_native=True, for_cleanup=True)
    assert {row['id'] for row in ordinary} == {row['id'] for row in cleanup}
    assert target == before
    manager = Management(app)
    _, args = await cleanup_review(manager)
    await manager.perform('history.cleanup', args)
    assert app.directory.resolve(target['id']) is None
    assert identity(project_slug(target['workspace']), 'native-alias-target') in app.state['hiddenNativeSessions']


async def test_cleanup_real_canonical_append_invalidates_dormant_review(app_factory, tmp_path):
    import os
    from amplifier_web.native_history import NativeHistory
    from amplifier_web.session_files import amplifier_home
    from test_automatic_history import native_session
    workspace = tmp_path/'native-project'
    path = native_session(workspace, 'dormant-native')
    for name in ('transcript.jsonl', 'metadata.json'):
        os.utime(path/name, (1, 1))
    app = app_factory()
    index = NativeHistory(amplifier_home(), cache_path=app.data_dir/'native-catalog.sqlite3')
    app._state['workspaces'].extend(index.scan()['workspaces'])
    index.close()
    owner = app._session('dormant-native')
    owner.update(createdAt=1, updatedAt=1, messages=[])
    active = app._new_session({'title': 'Selected elsewhere'})
    app._state['sessions'].append(active)
    app._state['selectedSessionId'] = active['id']
    app._save()
    await app.close()
    app = app_factory(home=app.data_dir)
    manager = Management(app)
    review, args = await cleanup_review(manager)
    assert 'dormant-native' in {row['id'] for row in review['sessions']}
    assert 'dormant-native' not in {row['id'] for row in app._state['sessions']}
    before = copy.deepcopy(load_owner(app.db, 'dormant-native'))
    with (path/'transcript.jsonl').open('a') as stream:
        stream.write('{"role":"assistant","content":"New canonical work"}\n')
    index = NativeHistory(amplifier_home(), cache_path=app.data_dir/'native-catalog.sqlite3')
    index.scan()
    index.close()
    with pytest.raises(ValueError, match='changed'):
        await manager.perform('history.cleanup', args)
    assert (path/'transcript.jsonl').read_text().endswith('New canonical work"}\n')
    assert load_owner(app.db, 'dormant-native') == before
    assert app.directory.resolve('dormant-native') is not None


async def test_cleanup_dormant_web_owner_rejects_refreshed_native_append(app_factory, tmp_path):
    import os
    from amplifier_web.native_history import NativeHistory
    from amplifier_web.session_files import amplifier_home, project_slug

    app = app_factory()
    rows = seed_local(app, tmp_path, count=2)
    target = rows[1]
    target['historyManaged'] = False  # Ordinary Web input owns its display.
    app._save()
    path = SessionStore.for_app(app.data_dir, target['workspace']).directory(target['id'])
    metadata = path/'metadata.json'
    value = json.loads(metadata.read_text())
    value.update(created=1, updated_at=1)
    metadata.write_text(json.dumps(value))
    os.utime(path/'transcript.jsonl', (1, 1))
    index = NativeHistory(amplifier_home(), cache_path=app.data_dir/'native-catalog.sqlite3')
    index.scan()
    before_native = index._catalog.get(project_slug(target['workspace']), target['id'])
    index.close()
    await app.close()
    app = app_factory(home=app.data_dir)
    assert target['id'] not in {row['id'] for row in app._state['sessions']}
    directory_before = app.directory.resolve(target['id'])
    assert directory_before['historyManaged'] is False
    assert directory_before['updatedAt'] == 1
    manager = Management(app)
    review, args = await cleanup_review(manager)
    assert target['id'] in {row['id'] for row in review['sessions']}
    before = copy.deepcopy(load_owner(app.db, target['id']))
    with (path/'transcript.jsonl').open('a') as stream:
        stream.write('{"role":"assistant","content":"Later native CLI work"}\n')
    index = NativeHistory(amplifier_home(), cache_path=app.data_dir/'native-catalog.sqlite3')
    index.scan()
    current = index._catalog.get(project_slug(target['workspace']), target['id'])
    index.close()
    assert current['updatedAt'] > before_native['updatedAt']
    # The presentation intentionally keeps its older Web-owned display stamp.
    assert app.directory.resolve(target['id'])['updatedAt'] == 1
    with pytest.raises(ValueError, match='changed'):
        await manager.perform('history.cleanup', args)
    assert load_owner(app.db, target['id']) == before
    assert app.directory.resolve(target['id']) is not None
    assert (path/'transcript.jsonl').read_text().endswith('Later native CLI work"}\n')


@pytest.mark.parametrize('dormant', [False, True])
async def test_cleanup_canonical_activity_keeps_newer_web_activity_and_alias_scope(app_factory, tmp_path, dormant):
    import os
    import shutil
    from amplifier_web.native_history import NativeHistory
    from amplifier_web.recovery import bulk_sessions
    from amplifier_web.session_files import amplifier_home

    app = app_factory()
    rows = seed_local(app, tmp_path, count=2)
    target = rows[1]
    target.update(historyManaged=False, updatedAt=time.time(), runtimeSessionId='web-native-alias')
    store = SessionStore.for_app(app.data_dir, target['workspace'])
    shutil.rmtree(store.directory(target['id']))  # Replace synthetic pre-alias fixture only.
    store.save('web-native-alias', [{'role': 'user', 'content': 'Canonical alias history'}],
               {'working_dir': target['workspace']})
    os.utime(store.directory('web-native-alias')/'transcript.jsonl', (1, 1))
    metadata = store.directory('web-native-alias')/'metadata.json'
    value = json.loads(metadata.read_text())
    value.update(created=1, updated_at=1)
    metadata.write_text(json.dumps(value))
    app._save()
    index = NativeHistory(amplifier_home(), cache_path=app.data_dir/'native-catalog.sqlite3')
    index.scan()
    index.close()
    if dormant:
        await app.close()
        app = app_factory(home=app.data_dir)
        assert target['id'] not in {row['id'] for row in app._state['sessions']}
    before = copy.deepcopy(load_owner(app.db, target['id']))
    ordinary = next(row for row in bulk_sessions(app) if row['id'] == target['id'])
    cleanup = next(row for row in bulk_sessions(app, include_native=True, for_cleanup=True)
                   if row['id'] == target['id'])
    assert app.directory.cleanup_activity(cleanup) == 1
    assert cleanup['updatedAt'] == ordinary['updatedAt'] == target['updatedAt']
    assert load_owner(app.db, target['id']) == before
    await Management(app).perform('history.cleanup', {'days': 30})
    assert target['id'] not in {row['id'] for row in app.state['cleanupPreview']['sessions']}


async def test_cleanup_partial_failure_cannot_replay_review(app_factory, tmp_path, monkeypatch):
    app = app_factory()
    seed_local(app, tmp_path, count=3)
    manager = Management(app)
    _, args = await cleanup_review(manager)
    hidden = []
    def fail_after_first(row):
        hidden.append(row['id'])
        if len(hidden) == 2:
            raise OSError('Synthetic partial cleanup failure')
    monkeypatch.setattr(app.history, 'hide_session', fail_after_first)
    with pytest.raises(OSError, match='partial'):
        await manager.perform('history.cleanup', args)
    with pytest.raises(ValueError, match='Preview'):
        await manager.perform('history.cleanup', args)
    assert len(hidden) == 2


async def test_cleanup_cancelled_before_lock_has_no_effect(app_factory, tmp_path):
    app = app_factory()
    rows = seed_local(app, tmp_path, count=2)
    manager = Management(app)
    _, args = await cleanup_review(manager)
    await app.publishing.lock.acquire()
    task = asyncio.create_task(manager.perform('history.cleanup', args))
    try:
        await asyncio.sleep(0)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    finally:
        app.publishing.lock.release()
    assert app.directory.resolve(rows[1]['id']) is not None
    assert not app.state['cleanupPreview']['applied']


async def test_cleanup_dispatch_reports_exact_operation_and_keeps_receipt_replay(app_factory, tmp_path):
    app = app_factory()
    rows = seed_local(app, tmp_path, count=2)
    app.management = Management(app)

    async def dispatch(args, command):
        receipt = await app.dispatch('history.cleanup', args, command_id=command)
        for _ in range(100):
            status = app.state.get('actionStatus', {}).get('history.cleanup', {})
            if status.get('commandId') == command and status.get('phase') in {'ready', 'error'}:
                return receipt, status
            await asyncio.sleep(0.01)
        pytest.fail('Synthetic cleanup command did not settle')

    receipt, status = await dispatch({'days': 30, 'purge': False}, 'cleanup-review')
    assert receipt['operationId'] == status['commandId'] == 'cleanup-review'
    assert status['phase'] == 'ready', status
    args = {'days': 30, 'purge': False, 'apply': True,
            'confirmationToken': app.state['cleanupPreview']['confirmationToken']}
    receipt, status = await dispatch(args, 'cleanup-apply')
    assert status['phase'] == 'ready', status
    assert app.directory.resolve(rows[1]['id']) is None
    # A same-command receipt read is not a second effect or a new authorization.
    replay = await app.dispatch('history.cleanup', args, command_id='cleanup-apply')
    assert replay['duplicate'] and replay['operationId'] == 'cleanup-apply'
    _, status = await dispatch(args, 'cleanup-replay')
    assert status['phase'] == 'error' and 'Preview' in status['error']


async def test_import_selects_dormant_local_owner_without_replacing_saved_presentation(app_factory,tmp_path):
    app=app_factory()
    rows=seed_local(app,tmp_path)
    target=rows[-1]
    target['selection']={'instance':'openai','model':'fixture-model','effort':'high'}
    app._save()
    await app.close()
    restored=app_factory(home=app.data_dir)
    assert target['id'] not in {row['id'] for row in restored._state['sessions']}
    await Management(restored).perform('history.import',{'id':target['id']})
    selected=restored._session()
    assert selected['id']==target['id']
    assert selected['title']==target['title']
    assert selected['selection']==target['selection']
    assert selected['messages']==target['messages']
    assert len(load(restored.db)['sessions'])==len(rows)
    assert not restored.runtime.started and not restored.runtime.sent


async def test_reset_forgets_dormant_records_and_preserves_private_backup(app_factory,tmp_path):
    app=app_factory()
    rows=seed_local(app,tmp_path)
    await app.close()
    restored=app_factory(home=app.data_dir)
    assert len(restored._state['sessions'])==1
    manager=Management(restored);restored.management=manager
    restored.update_manager=UpdateManager(restored)
    await reset(manager,{'parts':['conversations'],'apply':True,'confirmation':'RESET'})
    assert not load(restored.db)['sessions']
    assert not restored.directory.select(limit=-1)
    with tarfile.open(restored.state['maintenance']['backup']) as archive:
        names=archive.getnames()
        assert all(any(name.endswith('/'+row['id']+'/transcript.jsonl') for name in names) for row in rows)
    await restored.close()
    again=app_factory(home=app.data_dir)
    assert not load(again.db)['sessions']
    assert not again._state['sessions']


async def test_reset_rejects_dormant_publishing_owner_before_replacing_runtime(app_factory,tmp_path,monkeypatch):
    app=app_factory()
    rows=seed_local(app,tmp_path)
    await app.close()
    restored=app_factory(home=app.data_dir)
    monkeypatch.setattr(restored.publishing,'owns_records',lambda identity:identity==rows[-1]['id'])
    original=restored.runtime
    with pytest.raises(ValueError,match='publishing releases'):
        await reset(Management(restored),{'parts':['conversations'],'apply':True,'confirmation':'RESET'})
    assert restored.runtime is original
    assert len(load(restored.db)['sessions'])==len(rows)


async def test_update_retention_protects_generation_referenced_only_by_dormant_workspace(app_factory, tmp_path, monkeypatch):
    from amplifier_web import update_retention
    from test_update_retention import manager_fixture

    app = app_factory()
    active = app._new_session({'title': 'Active'})
    dormant = app._new_session({'title': 'Dormant'})
    dormant['workspace'] = str(tmp_path / 'dormant-project')
    app._state['sessions'] = [active, dormant]
    app._state['selectedSessionId'] = active['id']
    app._save()
    await app.close()
    restored = app_factory(home=app.data_dir)
    assert [row['id'] for row in restored._state['sessions']] == [active['id']]
    configuration_references = update_retention.configuration_references
    manager, names, _ = manager_fixture(tmp_path / 'generation-fixture', monkeypatch)
    manager.service = restored
    retained = manager.directory / 'releases' / names[3]
    settings = tmp_path / 'dormant-project' / '.amplifier' / 'settings.yaml'
    settings.parent.mkdir(parents=True)
    settings.write_text('module: ' + str(retained / 'source') + '\n')
    monkeypatch.setattr(update_retention, 'configuration_references', configuration_references)
    from amplifier_web import state_records
    monkeypatch.setattr(state_records, 'load', lambda *_: pytest.fail('Retention loaded all saved metadata'))
    monkeypatch.setattr(restored.directory, 'decode', lambda *_: pytest.fail('Retention decoded session metadata'))
    assert str(retained) in configuration_references(manager)
    assert (await update_retention.reclaim(manager))['removed'] == 1
    assert retained.is_dir()
    assert not (manager.directory / 'releases' / names[2]).exists()
    assert [row['id'] for row in restored._state['sessions']] == [active['id']]


async def test_update_retention_probes_native_workspace_paths_without_decoding_27000_owners(app_factory, tmp_path, monkeypatch):
    from types import SimpleNamespace
    from amplifier_web import update_retention
    from amplifier_web.native_catalog import NativeCatalog
    from amplifier_web.session_files import amplifier_home
    from test_native_directory import seed

    app = app_factory()
    catalog = NativeCatalog(app.data_dir / 'native-catalog.sqlite3', amplifier_home())
    _, workspace = seed(catalog, tmp_path / 'archive')
    app.directory.bind(catalog)
    manager = SimpleNamespace(home=app.data_dir, service=app)
    monkeypatch.setattr(app.directory, 'decode', lambda *_: pytest.fail('Retention decoded native metadata'))
    calls = []
    async def probe(operation, values, *, timeout):
        calls.append((operation, values, timeout))
        return 'reference-check-completed'
    monkeypatch.setattr(update_retention, '_probe', probe)
    assert await update_retention.inspect_references(manager, timeout=2) == 'reference-check-completed'
    assert calls == [('references', {'home': str(app.data_dir), 'workspaces': sorted({
        app._state['settings']['workspace'], workspace['path']})}, 2)]
    assert app._state['sessions'] == []
