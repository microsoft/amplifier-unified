import asyncio
from contextlib import contextmanager
import copy
import json
from pathlib import Path
import sqlite3
import threading
from types import SimpleNamespace
import uuid

import pytest

from amplifier_web.service import AppError, AppService
from amplifier_web.session_files import amplifier_home, project_slug
from amplifier_web import managed_deletion
from test_service import Runtime
from test_live_clients import command
from test_automatic_history import native_session


@pytest.fixture
async def app(tmp_path):
    service = AppService(tmp_path/'app', Runtime(), workspace=tmp_path)
    for client in ('web','agent'):
        service.clients.attach(client, kind='web' if client=='web' else 'api')
    yield service
    if not service.closed:
        await service.close()


async def create(app, command_id=None):
    result = await command(app, 'web', 'session.create', {'location':{'kind':'managed'}}, command_id=command_id)
    return app._session(result['sessionId'])


async def preview(app, sid, client='web'):
    return (await command(app, client, 'session.deletePreview', {'id':sid}, origin='agent' if client=='agent' else 'ui'))['result']


async def delete(app, value, client='web'):
    return await command(app, client, 'session.delete', {'id':value['id'],'confirmationToken':value['confirmationToken']},
                         origin='agent' if client=='agent' else 'ui',
                         **({'caller_session_id': value['id']} if client=='agent' else {}))


@pytest.mark.parametrize('client',['web','agent'])
async def test_delete_owned_files_history_and_creation_receipt_without_replay(app, tmp_path, client):
    row = await create(app, 'first-send'); sid=row['id']; files=Path(row['workspace'])
    (files/'result.txt').write_text('Delete only this result')
    native = native_session(files, sid)
    await app.history.refresh()
    # Runtime settings are separate from managed user files and native history.
    runtime = app.data_dir/'sessions'/sid; runtime.mkdir(parents=True, exist_ok=True)
    (runtime/'configuration.json').write_text('{}')
    value = await preview(app, sid, client)
    assert value['summary']['conversationCount']==1 and value['summary']['fileBytes']>0
    assert files.is_dir() and app._session(sid)
    result = await delete(app, value, client)
    assert result['result']=={'id':sid,'deleted':True,'cleanupPending':False}
    assert not app.state['sessions']
    await managed_deletion.wait_pending_purges(app)
    assert not files.parent.exists() and not runtime.exists()
    assert not (amplifier_home()/'projects'/project_slug(files)/'sessions'/sid).exists()
    assert not app.runtime.sent and not app.runtime.started
    again=await delete(app,value,client);assert again['result']['deleted']
    retry=await command(app,'web','session.create',{'location':{'kind':'managed'}},command_id='first-send')
    assert retry['deleted'] and retry['accepted'] is False
    with pytest.raises(AppError,match='permanently deleted'):
        await command(app,'web','session.create',{'id':sid,'location':{'kind':'managed'}})
    await app.history.refresh();assert not app.state['sessions']
    await app.close()
    restored=AppService(app.data_dir,Runtime(),workspace=tmp_path)
    try:
        await restored.history.refresh();assert not restored.state['sessions']
        assert not files.parent.exists()
    finally:await restored.close()


async def test_workspace_chat_deletes_history_while_preserving_workspace_files(app, tmp_path):
    project_file = tmp_path / 'project-code.py'
    project_file.write_text('print("keep me")\n')
    first = await command(app, 'web', 'session.create', {})
    second = await command(app, 'web', 'session.create', {})
    sid, sibling_id = first['sessionId'], second['sessionId']
    native = native_session(tmp_path, sid)
    sibling_native = native_session(tmp_path, sibling_id)
    child = str(uuid.uuid4())
    child_native = native_session(tmp_path, child, metadata={'parent_id': sid})
    # Direct delete without a prior preview token works for workspace chats too.
    result = await command(app, 'web', 'session.delete', {'id': sid})
    assert result['result']['deleted'] is True and not result['result']['cleanupPending']
    assert not any(row['id'] == sid for row in app.state['sessions'])
    await managed_deletion.wait_pending_purges(app)
    assert not native.exists() and not child_native.exists()
    # Workspace files and sibling chats are untouched.
    assert project_file.read_text() == 'print("keep me")\n'
    assert sibling_native.is_dir() and app._session(sibling_id)


async def test_confirmation_expiry_and_active_work_refuse(app):
    row = await create(app); files = Path(row['workspace']); sid = row['id']
    value = await preview(app, sid)
    encoded = app.db.execute('SELECT value FROM managed_deletions WHERE id=?', (sid,)).fetchone()[0]
    saved = json.loads(encoded); saved['expiresAt'] = 0
    app.db.execute('UPDATE managed_deletions SET value=? WHERE id=?', (json.dumps(saved), sid)); app.db.commit()
    with pytest.raises(AppError, match='expired'):
        await delete(app, value)
    row['status'] = 'working'
    with pytest.raises(AppError, match='active work'):
        await preview(app, sid)
    with pytest.raises(AppError, match='active work'):
        await command(app, 'web', 'session.delete', {'id': sid})
    row['status'] = 'idle'; row['approvals'] = [{'id': 'a', 'status': 'pending'}]
    with pytest.raises(AppError, match='active work'):
        await preview(app, sid)
    row['approvals'] = []
    # Unrelated file changes or app revisions after preview no longer cause 409s.
    (files / 'new.txt').write_text('Added before direct delete')
    result = await command(app, 'web', 'session.delete', {'id': sid})
    assert result['result']['deleted'] is True
    await managed_deletion.wait_pending_purges(app)
    assert not files.parent.exists()


@pytest.mark.parametrize('state', ['requested', 'checkpointed', 'paused', 'claimed'])
async def test_idle_view_cannot_delete_retained_execution_before_owner_cancels(app, state):
    from unittest.mock import AsyncMock

    from amplifier_web.execution_suspension import Suspension, read
    from amplifier_web.host.config import write_private

    row = await create(app)
    sid = row['id']
    frame = {'id': 'frame-1', 'tool': {'arguments': {'api_key': 'private-fixture'}}}
    binding = {'kind': 'generation', 'generation': 'a' * 32,
               'sourceGeneration': 'a' * 32, 'receipts': {}}
    record = {'version': 1, 'state': 'paused' if state == 'claimed' else state,
              'epoch': 'pause-1', 'sessionId': sid,
              'revision': 1, 'interruptionRevision': 0, 'runtime': binding,
              'frame': frame, 'children': [],
              'envelope': {'session_id': sid, 'epoch': 'pause-1',
                           'turn': {'continuation': frame}}}
    directory = app.data_dir / 'sessions' / sid
    directory.mkdir(parents=True, exist_ok=True)
    private = directory / 'control-state.json'
    write_private(private, json.dumps({'executionSuspension': record}))
    checks = []
    runtime = SimpleNamespace(stop_requested=False, pause_epoch=None, suspended=None, emit=AsyncMock())
    owner = Suspension(app.data_dir, SimpleNamespace(session_id=sid), runtime,
                       binding=binding, interruption_revision=lambda: 0,
                       check_writer=lambda: checks.append('held-native-writer'), checkpoint=None)
    if state == 'claimed':
        # The original writer consumes the checkpoint; loading its claim later
        # does not transfer authority to cancel that execution.
        assert await owner.claim(frame)
        checks.clear()
    assert read(app.data_dir, sid)['state'] == state
    before = private.read_bytes()
    row['status'] = 'idle'  # A closed worker or restored view is not cancellation.

    with pytest.raises(AppError, match='Cancel.*paused response'):
        await preview(app, sid)
    with pytest.raises(ValueError, match='Cancel.*paused response'):
        managed_deletion._idle(app, [], {sid})  # Native history need not have an open view.
    assert private.read_bytes() == before and Path(row['workspace']).is_dir()

    if state == 'claimed':
        later = Suspension(app.data_dir, SimpleNamespace(session_id=sid), runtime,
                           binding=binding, interruption_revision=lambda: 0,
                           check_writer=lambda: checks.append('later-native-writer'), checkpoint=None)
        later.finish('cancelled')
        assert not checks and private.read_bytes() == before
    owner.finish('cancelled')
    assert checks and read(app.data_dir, sid)['state'] == 'cancelled'
    assert read(app.data_dir, sid)['frame'] == frame
    value = await preview(app, sid)
    result = await delete(app, value)
    assert result['result'] == {'id': sid, 'deleted': True, 'cleanupPending': False}
    await managed_deletion.wait_pending_purges(app)
    assert not private.exists()


def test_startup_preview_expiry_preserves_unknown_and_current_records(tmp_path, monkeypatch):
    monkeypatch.setattr(managed_deletion.time, 'time', lambda: 1000)
    values = {
        'expired': '{"expiresAt":999}',
        'expired-fractional': '{"expiresAt":999.9}',
        'expired-negative': '{"expiresAt":-1}',
        'expired-minimum-integer': '{"expiresAt":-9223372036854775808}',
        'expired-minimum-finite': '{"expiresAt":-1.7976931348623157e308}',
        'positive-overflow': '{"expiresAt":1e999}',
        'negative-overflow': '{"expiresAt":-1e999}',
        'boundary': '{"expiresAt":1000}',
        'future': '{"expiresAt":1001}',
        'missing': '{}',
        'text': '{"expiresAt":"0"}',
        'null': '{"expiresAt":null}',
        'boolean': '{"expiresAt":false}',
        'malformed': 'incomplete saved preview',
    }
    with sqlite3.connect(tmp_path/'app.sqlite3') as db:
        managed_deletion.initialize(db)
        db.executemany('INSERT INTO managed_deletions VALUES (?,?,?,?)',
                       [(key, key, 'preview', value) for key, value in values.items()])
        db.commit()
        managed_deletion.recover(tmp_path, db, {})
        remaining = dict(db.execute('SELECT id,value FROM managed_deletions'))
        assert remaining == {key: value for key, value in values.items() if not key.startswith('expired')}
        assert not db.in_transaction


@pytest.mark.parametrize('history', [False, True])
async def test_restart_reaps_only_expired_unconfirmed_preview(app, tmp_path, history):
    expired, fresh, completed = [await create(app) for _ in range(3)]
    files = Path(expired['workspace'])
    (files/'keep.txt').write_text('An expired review is not a deletion.')
    native_session(files, expired['id'])
    if history:
        review = (await app.dispatch('storage.historyDeletePreview', {
            'project': project_slug(files), 'nativeId': expired['id']}))['result']
    else:
        review = await preview(app, expired['id'])
    expired_key = review['id']
    encoded = app.db.execute('SELECT value FROM managed_deletions WHERE id=?', (expired_key,)).fetchone()[0]
    plan = json.loads(encoded); plan['expiresAt'] = 0
    app.db.execute('UPDATE managed_deletions SET value=? WHERE id=?', (json.dumps(plan), expired_key))
    app.db.commit()
    await preview(app, fresh['id'])
    completed_review = await preview(app, completed['id'])
    await delete(app, completed_review)
    await managed_deletion.wait_pending_purges(app)
    retained = app.db.execute('SELECT * FROM managed_deletions WHERE id != ? ORDER BY id', (expired_key,)).fetchall()
    await app.close()
    restored = AppService(app.data_dir, Runtime(), workspace=tmp_path)
    try:
        assert restored.db.execute('SELECT * FROM managed_deletions ORDER BY id').fetchall() == retained
        assert (files/'keep.txt').read_text() == 'An expired review is not a deletion.'
        assert (amplifier_home()/'projects'/project_slug(files)/'sessions'/expired['id']).exists()
        assert managed_deletion.removed(restored.db, completed['id'])
        assert not managed_deletion.removed(restored.db, expired['id'])
        with pytest.raises(AppError, match='Review this chat'):
            await restored.dispatch('session.delete', {'id':expired_key, 'confirmationToken':review['confirmationToken']})
        assert not restored.runtime.sent and not restored.runtime.started
    finally:
        await restored.close()


async def test_in_tree_symlinks_unlink_safely_while_root_symlink_and_unowned_marker_refuse(app, tmp_path):
    outside = tmp_path / 'outside'; outside.mkdir(); (outside / 'keep').write_text('keep')
    # In-tree symlinks (e.g. node_modules/.bin, .venv/bin/python) are unlinked safely without following.
    first = await create(app, 'with-in-tree-symlink'); first_files = Path(first['workspace'])
    (first_files / 'link').symlink_to(outside, target_is_directory=True)
    result = await command(app, 'web', 'session.delete', {'id': first['id']})
    assert result['result']['deleted'] is True
    await managed_deletion.wait_pending_purges(app)
    assert not first_files.parent.exists()
    assert (outside / 'keep').read_text() == 'keep'

    # Corrupted ownership marker and root-level symlink replacement still refuse without touching outside.
    row = await create(app); files = Path(row['workspace'])
    marker = files.parent / 'managed-chat.json'; saved = marker.read_text(); marker.write_text('{}')
    with pytest.raises(AppError, match='ownership'):
        await preview(app, row['id'])
    marker.write_text(saved)
    (files / 'safe.txt').write_text('safe')
    value = await preview(app, row['id'])
    files.rename(files.with_name('old-files'))
    files.symlink_to(outside, target_is_directory=True)
    with pytest.raises(AppError, match='symbolic link'):
        await delete(app, value)
    assert (outside / 'keep').read_text() == 'keep'


async def test_other_root_sharing_managed_folder_is_blocked_even_without_location(app):
    row=await create(app)
    second=copy.deepcopy(row);second['id']=str(uuid.uuid4());second.pop('location');app.state['sessions'].append(second)
    with pytest.raises(AppError,match='Another conversation uses'):
        await preview(app,row['id'])
    assert Path(row['workspace']).is_dir()


async def test_children_are_owned_and_unrelated_history_refuses(app):
    row=await create(app);files=Path(row['workspace'])
    native_session(files,row['id'])
    child=str(uuid.uuid4());native_session(files,child,metadata={'parent_id':row['id']})
    value=await preview(app,row['id']);assert value['summary']['workerCount']==1
    foreign=str(uuid.uuid4());native_session(files,foreign)
    with pytest.raises(AppError,match='Unrelated history'):await preview(app,row['id'])
    import shutil
    shutil.rmtree(amplifier_home()/'projects'/project_slug(files)/'sessions'/foreign)
    value=await preview(app,row['id']);await delete(app,value)
    await managed_deletion.wait_pending_purges(app)
    assert not (amplifier_home()/'projects'/project_slug(files)/'sessions'/child).exists()


def worker_history(row):
    files = Path(row['workspace'])
    root = native_session(files, row['id'])
    child = '0000000000000000-123456789abcdef0_self'
    nested = '123456789abcdef0-abcdef0123456789_self'
    return {
        row['id']: root,
        child: native_session(files, child, metadata={'parent_id': row['id']}),
        nested: native_session(files, nested, metadata={'parent_id': child}),
    }


@contextmanager
def shared_lease(store, **diagnostics):
    held = store.acquire(**diagnostics)
    try:
        yield held
    finally:
        held.release()


@pytest.mark.parametrize('client', ['web', 'agent'])
async def test_native_workers_preview_and_confirm_keep_complete_scope(app, tmp_path, monkeypatch, client):
    from amplifier_foundation.session.shared_state import SharedSessionStore
    row = await create(app); sid = row['id']; files = Path(row['workspace'])
    owned = worker_history(row)
    legacy = str(uuid.uuid4())
    owned[legacy] = native_session(files, legacy, metadata={'parent_id': sid})
    store = SharedSessionStore(files, legacy)
    with shared_lease(store, app='synthetic-legacy-worker') as lease:
        lease.write([{'role': 'user', 'content': 'Legacy worker checkpoint'}], bundle='work')
    # Relocated captures and runtime records still belong to native-only workers.
    captures = tmp_path/'captures'/project_slug(files)/'sessions'
    monkeypatch.setenv('AMPLIFIER_CONTEXT_INTELLIGENCE_BASE_PATH', str(tmp_path/'captures'))
    for identity in owned:
        capture = captures/identity
        capture.mkdir(parents=True)
        (capture/'events.jsonl').write_text('synthetic capture')
        runtime = app.data_dir/'sessions'/identity
        runtime.mkdir(parents=True, exist_ok=True)
        (runtime/'configuration.json').write_text('{}')
    other = await create(app)
    (Path(other['workspace'])/'keep.txt').write_text('Unrelated chat')
    before = {path: path.read_bytes() for directory in owned.values() for path in directory.rglob('*') if path.is_file()}
    value = await preview(app, sid, client)
    assert value['summary']['workerCount'] == 3 and value['summary']['conversationCount'] == 1
    assert all(path.read_bytes() == content for path, content in before.items())
    plan = json.loads(app.db.execute('SELECT value FROM managed_deletions WHERE id=?', (sid,)).fetchone()[0])
    assert set(plan['nativeIds']) == set(owned) <= set(plan['ids'])
    assert set(plan['sharedIds']) == {sid, legacy}
    assert len(plan['coordinationLocks']) == 2 and len(plan['metadataLocks']) == 4
    expected_paths = {*owned.values(), *(captures/identity for identity in owned), *(app.data_dir/'sessions'/identity for identity in owned), store.checkpoint_path}
    assert expected_paths <= {Path(entry['path']) for entry in plan['paths']}
    assert (await delete(app, value, client))['result'] == {'id': sid, 'deleted': True, 'cleanupPending': False}
    await managed_deletion.wait_pending_purges(app)
    assert not files.parent.exists() and not store.checkpoint_path.exists()
    assert all(not path.exists() for path in expected_paths)
    assert (Path(other['workspace'])/'keep.txt').read_text() == 'Unrelated chat'
    assert all(managed_deletion.removed(app.db, identity) for identity in owned)
    assert not app.runtime.started and not app.runtime.sent
    # Native metadata coordination remains stable after history is gone.
    assert all(Path(path).is_file() for path in plan['metadataLocks'])
    assert (await delete(app, value, client))['result']['deleted']
    await app.close()
    restored = AppService(app.data_dir, Runtime(), workspace=tmp_path)
    try:
        await restored.history.refresh()
        assert all(managed_deletion.removed(restored.db, identity) for identity in owned)
        assert not files.parent.exists()
        assert not restored.runtime.started and not restored.runtime.sent
        assert (Path(other['workspace'])/'keep.txt').exists()
    finally:
        await restored.close()


async def test_native_worker_ancestry_corruption_after_preview_preserves_files(app):
    row = await create(app); files = Path(row['workspace']); owned = worker_history(row)
    child = next(identity for identity in owned if identity != row['id'])
    value = await preview(app, row['id'])
    metadata = owned[child] / 'metadata.json'
    metadata.write_text(json.dumps({**json.loads(metadata.read_text()), 'parent_id': child}))
    with pytest.raises(AppError, match='Unrelated history'):
        await delete(app, value)
    assert files.exists() and all(path.exists() for path in owned.values())
    assert app.db.execute('SELECT phase FROM managed_deletions WHERE id=?', (row['id'],)).fetchone()[0] == 'preview'


@pytest.mark.parametrize('fault', ['foreign', 'cycle', 'missing-metadata', 'capture', 'fence'])
async def test_native_worker_ownership_faults_refuse_preview(app, tmp_path, monkeypatch, fault):
    row = await create(app); files = Path(row['workspace']); owned = worker_history(row)
    child = next(identity for identity in owned if identity != row['id'])
    if fault in {'foreign', 'cycle'}:
        metadata = owned[child]/'metadata.json'
        metadata.write_text(json.dumps({**json.loads(metadata.read_text()), 'parent_id': child if fault == 'cycle' else 'foreign-root'}))
    elif fault == 'missing-metadata':
        (owned[child]/'metadata.json').unlink()
    elif fault == 'fence':
        (owned[child]/'transfer-fence.json').write_text('Synthetic uncertain fence')
    else:
        capture = tmp_path/'captures'/project_slug(files)/'sessions'/'foreign-worker'
        capture.mkdir(parents=True)
        monkeypatch.setenv('AMPLIFIER_CONTEXT_INTELLIGENCE_BASE_PATH', str(tmp_path/'captures'))
    with pytest.raises(AppError, match='Unrelated history|ownership|symbolic|Unexpected capture|transfer fence'):
        await preview(app, row['id'])
    assert files.exists() and all(path.exists() for path in owned.values())


@pytest.mark.parametrize(('owner', 'refusal'), [
    pytest.param('root', 'Another application owns this conversation. Close it there before deleting this chat.', id='root'),
    pytest.param('metadata', 'Another application owns this conversation. Close it there before deleting this chat.', id='metadata'),
    pytest.param('transfer', 'This task is fenced for transfer; it cannot change or start work here.', id='transfer'),
])
async def test_native_workers_cannot_bypass_execution_or_metadata_ownership(app, owner, refusal):
    from amplifier_foundation.session.shared_state import SharedSessionStore
    from filelock import FileLock
    row = await create(app); files = Path(row['workspace']); owned = worker_history(row)
    store = SharedSessionStore(files, row['id'])
    held = None
    if owner in {'root', 'transfer'}:
        held = store.acquire(app='synthetic-other-host')
        if owner == 'transfer':
            held.fence_transfer('synthetic-transfer', 'synthetic-destination')
            held.release(); held = None
    else:
        child = next(path for identity, path in owned.items() if identity != row['id'])
        held = FileLock(child.parent/f'.{child.name}.metadata.lock')
        held.acquire(timeout=0)
    before = {path: path.read_bytes() for directory in owned.values() for path in directory.rglob('*') if path.is_file()}
    value = await preview(app, row['id'])
    try:
        # A root transfer fence is rejected by the service write boundary before
        # deletion acquires locks; ownership conflicts reach deletion's lock check.
        with pytest.raises(AppError) as caught:
            await delete(app, value)
        assert str(caught.value) == refusal
        assert all(path.exists() for path in owned.values()) and files.exists()
        assert not store.checkpoint_path.exists()  # execution lock is required even without a checkpoint
        assert all(path.read_bytes() == content for path, content in before.items())
        assert app.db.execute('SELECT phase FROM managed_deletions WHERE id=?', (row['id'],)).fetchone()[0] == 'preview'
        assert not managed_deletion.removed(app.db, row['id']) and not row.get('_deleting')
        if owner == 'transfer':
            assert store.transfer_fence_path in before
            assert store.transfer_fence_path.read_bytes() == before[store.transfer_fence_path]
    finally:
        if held is not None:
            held.release()
    if owner == 'metadata':
        # Failed metadata acquisition must release the earlier shared root lease.
        with shared_lease(store, app='synthetic-lock-recheck'):
            pass


@pytest.mark.parametrize('owner', ['lease', 'transfer'])
async def test_uuid_worker_without_checkpoint_still_requires_its_lease(app, owner):
    from amplifier_foundation.session.shared_state import SharedSessionStore
    row = await create(app); files = Path(row['workspace']); owned = worker_history(row)
    legacy = str(uuid.uuid4())
    directory = native_session(files, legacy, metadata={'parent_id': row['id']})
    store = SharedSessionStore(files, legacy)
    held = store.acquire(app='synthetic-legacy-owner')
    try:
        if owner == 'transfer':
            held.fence_transfer('synthetic-transfer', 'synthetic-destination')
            held.release(); held = None
        value = await preview(app, row['id'])
        with pytest.raises(AppError, match='Another application owns'):
            await delete(app, value)
        assert not store.checkpoint_path.exists()
        assert directory.exists() and all(path.exists() for path in owned.values())
        with shared_lease(SharedSessionStore(files, row['id']), app='synthetic-root-release-recheck'):
            pass
    finally:
        if held is not None:
            held.release()


async def test_metadata_protocol_survives_cross_thread_release(tmp_path):
    from amplifier_foundation.session.metadata import metadata_lock
    from filelock import FileLock, Timeout
    directory = tmp_path/'root_worker'; directory.mkdir()
    path = directory.parent/f'.{directory.name}.metadata.lock'
    with metadata_lock(directory):
        inode = path.stat().st_ino
        with pytest.raises(ValueError, match='Another application owns'):
            await asyncio.to_thread(managed_deletion._hold, {'nativeIds': [], 'metadataLocks': [str(path)]})
    held = await asyncio.to_thread(managed_deletion._hold, {'nativeIds': [], 'metadataLocks': [str(path)]})
    try:
        with pytest.raises(Timeout):
            with FileLock(path, timeout=0):
                pass
    finally:
        for handle in reversed(held):
            handle.release()
    with metadata_lock(directory):
        assert path.stat().st_ino == inode


def test_partial_shared_acquisition_releases_earlier_lease(tmp_path):
    from amplifier_foundation.session.shared_state import SharedSessionStore
    first = SharedSessionStore(tmp_path, 'a-root')
    last = SharedSessionStore(tmp_path, 'z-worker')
    blocker = last.acquire(app='synthetic-blocker')
    try:
        with pytest.raises(ValueError, match='Another application owns'):
            managed_deletion._hold({'workspace': str(tmp_path), 'nativeIds': ['a-root', 'z-worker'], 'sharedIds': ['a-root', 'z-worker']})
        with shared_lease(first, app='synthetic-release-recheck'):
            pass
    finally:
        blocker.release()


def fail_release_diagnostics(monkeypatch, store):
    """Fail the real HeldSession diagnostic write, not its finally/unlock."""
    from amplifier_foundation.session import shared_state
    original = shared_state._atomic_json
    attempts = []
    def write(path, value):
        if Path(path) == store.checkpoint_path.with_name('owner.json') and value.get('active') is False:
            attempts.append(path)
            raise OSError('Synthetic owner diagnostics failure')
        return original(path, value)
    monkeypatch.setattr(shared_state, '_atomic_json', write)
    return attempts


def two_shared_stores(workspace):
    from amplifier_foundation.session.shared_state import SharedSessionStore
    return [SharedSessionStore(workspace, str(uuid.UUID(int=value))) for value in (1, 2)]


def test_release_error_is_reported_after_all_shared_handles_are_attempted(tmp_path, monkeypatch):
    first, second = two_shared_stores(tmp_path)
    handles = [first.acquire(app='synthetic-root'), second.acquire(app='synthetic-UUID-worker')]
    with monkeypatch.context() as patcher:
        attempts = fail_release_diagnostics(patcher, second)
        with pytest.raises(ExceptionGroup, match='Conversation lock release failed') as caught:
            managed_deletion._release_all(handles)
        assert attempts and len(caught.value.exceptions) == 1
        assert str(caught.value.exceptions[0]) == 'Synthetic owner diagnostics failure'
    for store in (first, second):
        with shared_lease(store, app='synthetic-all-release-recheck'):
            pass


def test_partial_rollback_keeps_acquisition_cause_and_releases_all(tmp_path, monkeypatch, caplog):
    from amplifier_foundation.session.shared_state import SharedSessionStore
    first, second = two_shared_stores(tmp_path)
    blocked = SharedSessionStore(tmp_path, 'z-blocked')
    blocker = blocked.acquire(app='synthetic-blocker')
    try:
        with monkeypatch.context() as patcher:
            attempts = fail_release_diagnostics(patcher, second)
            with pytest.raises(ValueError, match='Another application owns') as caught:
                managed_deletion._hold({
                    'workspace': str(tmp_path),
                    'nativeIds': [store.session_id for store in (first, second, blocked)],
                })
            assert attempts and caught.value.__cause__ is not None
            assert any('cleanup also failed' in note for note in caught.value.__cause__.__notes__)
            assert 'Synthetic owner diagnostics failure' in caplog.text
        for store in (first, second):
            with shared_lease(store, app='synthetic-rollback-recheck'):
                pass
    finally:
        blocker.release()


async def test_cancel_late_result_releases_two_real_leases_despite_diagnostics_error(tmp_path, monkeypatch, caplog):
    from amplifier_foundation.session.metadata import metadata_lock
    first, second = two_shared_stores(tmp_path)
    native = tmp_path/'synthetic_worker'; native.mkdir()
    lock = native.parent/f'.{native.name}.metadata.lock'
    with metadata_lock(native):
        inode = lock.stat().st_ino
    loop = asyncio.get_running_loop()
    acquired, cleaned = asyncio.Event(), asyncio.Event()
    finish = threading.Event()
    original_hold, original_release = managed_deletion._hold, managed_deletion._release_all
    causes = []
    def delayed(plan):
        handles = original_hold(plan)
        loop.call_soon_threadsafe(acquired.set)
        if not finish.wait(5):
            original_release(handles)
            raise TimeoutError('Synthetic late-result gate timed out')
        return handles  # the callback receives two actual HeldSessions and a metadata flock
    def observe_release(handles, *, cause=None):
        causes.append(cause)
        try:
            return original_release(handles, cause=cause)
        finally:
            cleaned.set()
    with monkeypatch.context() as patcher:
        attempts = fail_release_diagnostics(patcher, second)
        patcher.setattr(managed_deletion, '_hold', delayed)
        patcher.setattr(managed_deletion, '_release_all', observe_release)
        task = asyncio.create_task(managed_deletion._acquire({
            'workspace': str(tmp_path), 'nativeIds': [first.session_id, second.session_id],
            'metadataLocks': [str(lock)],
        }))
        try:
            await asyncio.wait_for(acquired.wait(), 5)
            task.cancel()
            with pytest.raises(asyncio.CancelledError) as caught:
                await task
        finally:
            finish.set()
        await asyncio.wait_for(cleaned.wait(), 5)
        assert attempts and causes == [caught.value]
        assert any('cleanup also failed' in note for note in caught.value.__notes__)
        assert 'Synthetic owner diagnostics failure' in caplog.text
    for store in (first, second):
        with shared_lease(store, app='synthetic-cancel-two-lease-recheck'):
            pass
    with metadata_lock(native):
        assert lock.stat().st_ino == inode


async def test_dispatch_final_cleanup_does_not_mask_primary_failure_or_leak_root(app, monkeypatch, caplog):
    from amplifier_foundation.session.shared_state import SharedSessionStore
    row = await create(app); files = Path(row['workspace'])
    worker_history(row)
    worker_id = str(uuid.uuid4())
    native_session(files, worker_id, metadata={'parent_id': row['id']})
    root, worker = (SharedSessionStore(files, identity) for identity in (row['id'], worker_id))
    value = await preview(app, row['id'])
    original_hold, original_stat = managed_deletion._hold, managed_deletion._target_stat
    def hold(plan):
        # Put the worker last to reproduce root starvation on reverse release.
        return original_hold({**plan, 'sharedIds': [row['id'], worker_id]})
    def changed(path, **kwargs):
        raise ValueError('Synthetic primary inventory failure')
    with monkeypatch.context() as patcher:
        attempts = fail_release_diagnostics(patcher, worker)
        patcher.setattr(managed_deletion, '_hold', hold)
        # Plan enumeration must finish before failing the post-acquisition check.
        async def acquire(plan):
            handles = await asyncio.to_thread(hold, plan)
            patcher.setattr(managed_deletion, '_target_stat', changed)
            return handles
        patcher.setattr(managed_deletion, '_acquire', acquire)
        with pytest.raises(AppError, match='Synthetic primary inventory failure') as caught:
            await delete(app, value)
        assert attempts and any('cleanup also failed' in note for note in caught.value.__notes__)
        assert 'Synthetic owner diagnostics failure' in caplog.text
    assert managed_deletion._target_stat is original_stat and files.exists()
    for store in (root, worker):
        with shared_lease(store, app='synthetic-final-cleanup-recheck'):
            pass


async def test_cancelled_acquisition_releases_handles_that_finish_late(tmp_path, monkeypatch):
    from amplifier_foundation.session.shared_state import SharedSessionStore
    from amplifier_foundation.session.metadata import metadata_lock
    loop = asyncio.get_running_loop()
    acquired, released = asyncio.Event(), asyncio.Event()
    finish = threading.Event()
    original = managed_deletion._hold
    def delayed(plan):
        handles = original(plan)
        loop.call_soon_threadsafe(acquired.set)
        try:
            if not finish.wait(5):
                raise TimeoutError('Synthetic acquisition gate timed out')
        except BaseException:
            for handle in reversed(handles):
                handle.release()
            raise
        def release():
            for handle in reversed(handles):
                handle.release()
            released.set()
        return [SimpleNamespace(release=release)]
    monkeypatch.setattr(managed_deletion, '_hold', delayed)
    native = tmp_path/'synthetic-root_worker'; native.mkdir()
    lock = native.parent/f'.{native.name}.metadata.lock'
    with metadata_lock(native):
        inode = lock.stat().st_ino
    task = asyncio.create_task(managed_deletion._acquire({
        'workspace': str(tmp_path), 'nativeIds': ['synthetic-root'], 'metadataLocks': [str(lock)]}))
    try:
        await asyncio.wait_for(acquired.wait(), 5)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    finally:
        finish.set()
    await asyncio.wait_for(released.wait(), 5)
    with shared_lease(SharedSessionStore(tmp_path, 'synthetic-root'), app='synthetic-cancel-recheck'):
        pass
    with metadata_lock(native):
        assert lock.stat().st_ino == inode


@pytest.mark.parametrize('identity', ['root_worker', 'root.worker', 'a'*129])
def test_native_identity_support_does_not_relax_shared_root_contract(tmp_path, identity):
    from amplifier_foundation.session.shared_state import SharedSessionStore
    assert not managed_deletion.shared_identity(identity)
    with pytest.raises(ValueError, match='session_id must'):
        SharedSessionStore(tmp_path, identity)


async def test_native_worker_cleanup_recovers_with_stable_lock_inodes(app, tmp_path, monkeypatch):
    row = await create(app); files = Path(row['workspace']); owned = worker_history(row)
    value = await preview(app, row['id'])
    original = managed_deletion._purge
    monkeypatch.setattr(managed_deletion, '_purge', lambda *args: (_ for _ in ()).throw(OSError('Synthetic cleanup interruption')))
    assert (await delete(app, value))['result'] == {'id': row['id'], 'deleted': True, 'cleanupPending': False}
    await managed_deletion.wait_pending_purges(app)
    assert app.db.execute('SELECT phase FROM managed_deletions WHERE id=?', (row['id'],)).fetchone()[0] == 'confirmed'
    assert (await delete(app, value))['result']['cleanupPending'] is True
    saved = json.loads(app.db.execute('SELECT value FROM managed_deletions WHERE id=?', (row['id'],)).fetchone()[0])
    locks = {Path(path): Path(path).stat().st_ino for path in [*saved['coordinationLocks'], *saved['metadataLocks']]}
    assert files.exists()
    await app.close()
    monkeypatch.setattr(managed_deletion, '_purge', original)
    restored = AppService(app.data_dir, Runtime(), workspace=tmp_path)
    try:
        assert restored.db.execute('SELECT phase FROM managed_deletions WHERE id=?', (row['id'],)).fetchone()[0] == 'done'
        assert not files.parent.exists() and all(not path.exists() for path in owned.values())
        assert all(path.stat().st_ino == inode for path, inode in locks.items())
        assert all(managed_deletion.removed(restored.db, identity) for identity in owned)
    finally:
        await restored.close()


async def test_old_preview_requires_review_instead_of_reusing_old_lock_scope(app):
    row = await create(app); value = await preview(app, row['id'])
    saved = json.loads(app.db.execute('SELECT value FROM managed_deletions WHERE id=?', (row['id'],)).fetchone()[0])
    saved.pop('sharedIds'); saved.pop('metadataLocks')
    app.db.execute('UPDATE managed_deletions SET value=? WHERE id=?', (json.dumps(saved), row['id'])); app.db.commit()
    with pytest.raises(AppError, match='changed since'):
        await delete(app, value)
    assert Path(row['workspace']).exists()


async def test_preserves_shared_attachments_and_artifact_bodies_revokes_share(app):
    from amplifier_web.attachments import save
    from amplifier_web.resource_files import put
    row=await create(app);other=await create(app)
    unique=save(app.data_dir,'unique.txt','dW5pcXVl');shared=save(app.data_dir,'shared.txt','c2hhcmVk')
    row['messages']=[{'id':'m','role':'user','text':'uploaded','attachments':[unique,shared]}]
    other['messages']=[{'id':'m2','role':'user','text':'independent copy','attachments':[shared]}]
    body=put(app.db,{'html':'shared artifact'});private=put(app.db,{'text':'private artifact'})
    app.state['canvasArtifacts']=[{'id':'a','sessionId':row['id'],'body':body},{'id':'b','sessionId':other['id'],'body':body},{'id':'c','sessionId':row['id'],'body':private}]
    app.db.execute('INSERT INTO conversation_shares VALUES (?,?,?,?,?)',('share','token',row['id'],0,json.dumps({'sessionId':row['id'],'content':private})))
    app._save()
    value=await preview(app,row['id']);assert value['summary']['attachmentCount']==1 and value['summary']['shareCount']==1
    await delete(app,value)
    await managed_deletion.wait_pending_purges(app)
    assert not (app.data_dir/'attachments'/unique['id']).exists()
    assert (app.data_dir/'attachments'/shared['id']/'content').exists()
    assert (app.data_dir/'artifacts'/(body['$resource']+'.json')).exists()
    assert not (app.data_dir/'artifacts'/(private['$resource']+'.json')).exists()
    assert not app.db.execute('SELECT id FROM conversation_shares').fetchall()
    assert app._session(other['id'])['messages']


async def test_confirmed_cleanup_recovers_before_view_hydration(app,tmp_path,monkeypatch):
    row=await create(app,'recover');sid=row['id'];files=Path(row['workspace'])
    value=await preview(app,sid)
    original=managed_deletion._purge
    monkeypatch.setattr(managed_deletion,'_purge',lambda *a: (_ for _ in ()).throw(OSError('simulated disk interruption')))
    result=await delete(app,value);assert result['result']=={'id':sid,'deleted':True,'cleanupPending':False}
    await managed_deletion.wait_pending_purges(app)
    assert app.db.execute('SELECT phase FROM managed_deletions WHERE id=?',(sid,)).fetchone()[0]=='confirmed'
    assert (await delete(app,value))['result']['cleanupPending'] is True
    assert not app.state['sessions'] and files.exists()
    await app.close();monkeypatch.setattr(managed_deletion,'_purge',original)
    restored=AppService(app.data_dir,Runtime(),workspace=tmp_path)
    try:
        assert not files.parent.exists() and not restored.state['sessions']
        assert restored.db.execute('SELECT phase FROM managed_deletions WHERE id=?',(sid,)).fetchone()[0]=='done'
    finally:await restored.close()


@pytest.mark.parametrize('deleted_role', ['owner', 'member', 'task-reference'])
@pytest.mark.parametrize('restart', [False, True])
async def test_deleted_assignment_header_closes_current_task_children_only(app, tmp_path, deleted_role, restart):
    from test_assignment_tasks import create as create_task, change as change_task
    owner, member, other = [await create(app, identity) for identity in ('task-owner', 'task-member', 'other-owner')]
    value = app.assignments.ensure(owner, 'owned-assignment')
    value['members'][member['id']] = {'status': 'bound', 'role': 'helper'}
    member['assignmentId'] = value['id']
    app.assignments.save(value)
    task = await create_task(app, owner, identity='retained-item')
    dependent = await create_task(app, owner, dependencies=[task['id']], identity='dependent-item')
    victim = owner if deleted_role == 'owner' else member
    if deleted_role == 'task-reference':
        victim = await create(app, 'independent-reference')
        claimed = (await change_task(app, owner, 'claim', task))['result']['task']
        await change_task(app, owner, 'complete', claimed, report='Related evidence', references=[victim['id']])
        assert not managed_deletion._mentions(app.assignments.current(owner), {victim['id']})
    app.assignments.ensure(other, 'other-assignment')
    unrelated = await create_task(app, other, identity='unrelated-item')
    unrelated_key = app.assignments.tasks.key(unrelated['id'])
    unrelated_before = app.db.execute('SELECT receipt FROM commands WHERE id=?', (unrelated_key,)).fetchone()[0]
    # An old command containing only assignment identity did not mention the
    # deleted chat before normalization. Do not broaden historical deletion.
    historical = {'commandAction': 'historical.observation', 'assignmentId': value['id'], 'result': 'Kept'}
    app.collaboration.insert('unrelated-history', 'historical', historical)
    app._save()
    observed = await preview(app, victim['id'])
    if restart:
        # Crash point after confirmation is durable, before any DB scrub. The
        # real startup recovery runs before Assignments is assembled.
        app.db.execute("UPDATE managed_deletions SET phase='confirmed' WHERE id=?", (victim['id'],))
        app.db.commit()
        await app.close()
        active = AppService(app.data_dir, Runtime(), workspace=tmp_path)
    else:
        await delete(app, observed)
        active = app
    try:
        assert active.collaboration.receipt(value['id'])['deleted']
        assert active.collaboration.receipt(active.assignments.tasks.key(task['id']))['deleted']
        assert active.collaboration.receipt(active.assignments.tasks.key(dependent['id']))['deleted']
        assert active.db.execute('SELECT receipt FROM commands WHERE id=?', (unrelated_key,)).fetchone()[0] == unrelated_before
        assert active.collaboration.receipt('unrelated-history') == historical
    finally:
        if active is not app:
            await active.close()


async def test_independent_recovery_copy_can_delete_without_deleting_original(app):
    original = await create(app)
    result = await command(app, 'web', 'session.recover', {'id': original['id']})
    copied = app._session(result['result']['sessionId'])
    assert copied.get('parentId') == original['id']
    await delete(app, await preview(app, copied['id']))
    assert Path(original['workspace']).is_dir() and app._session(original['id'])
    await delete(app, await preview(app, original['id']))


async def test_shared_checkpoint_is_deleted_but_other_host_lock_refuses(app):
    from amplifier_foundation.session.shared_state import SharedSessionStore
    row = await create(app)
    store = SharedSessionStore(row['workspace'], row['id'])
    held = store.acquire(app='test-other-host')
    held.write([{'role':'user','content':'private saved history'}], bundle='work')
    value = await preview(app, row['id'])
    try:
        with pytest.raises(AppError, match='Another application owns'):
            await delete(app, value)
        assert store.checkpoint_path.is_file()
    finally:
        held.release()
    await delete(app, await preview(app, row['id']))
    await managed_deletion.wait_pending_purges(app)
    assert not store.checkpoint_path.exists()


async def test_new_shared_reference_during_retirement_is_preserved_without_409(app, monkeypatch):
    from amplifier_web.resource_files import put
    row = await create(app); other = await create(app)
    body = put(app.db, {'html': 'must survive the new reference'})
    app.state['canvasArtifacts'] = [{'id': 'owned', 'sessionId': row['id'], 'body': body}]
    app._save()
    original_stop = app.runtime.stop
    async def stop(sid):
        await original_stop(sid)
        if sid == row['id']:
            # Another chat adopts the same artifact and bumps app revision while retiring.
            app.state['canvasArtifacts'].append({'id': 'copy', 'sessionId': other['id'], 'body': body})
            app._publish()
    monkeypatch.setattr(app.runtime, 'stop', stop)
    result = await command(app, 'web', 'session.delete', {'id': row['id']})
    assert result['result']['deleted'] is True
    assert (app.data_dir / 'artifacts' / (body['$resource'] + '.json')).is_file()
    assert not any(item['id'] == row['id'] for item in app.state['sessions'])
    assert app._session(other['id'])


async def test_delete_cleans_all_auxiliary_orphans_and_empty_dirs(app, tmp_path):
    import hashlib
    from amplifier_foundation.session.shared_state import SharedSessionStore
    row = await create(app, 'orphan-check'); sid = row['id']; files = Path(row['workspace'])
    native = native_session(files, sid)
    store = SharedSessionStore(files, sid)
    with shared_lease(store, app='orphan-check') as lease:
        lease.write([{'role': 'user', 'content': 'hi'}], bundle='work')
    checkpoint_dir = store.checkpoint_path.parent
    reports_dir = app.data_dir / 'runtime-reports' / sid
    reports_dir.mkdir(parents=True)
    (reports_dir / 'report.json').write_text('{}')
    owned_res = app.data_dir / 'workspace-resources' / 'owned' / hashlib.sha256(sid.encode()).hexdigest()
    owned_res.mkdir(parents=True)
    (owned_res / 'artifact.txt').write_text('temp')
    legacy_ext_view = app.data_dir / 'external-conversations' / hashlib.sha256(sid.encode()).hexdigest()
    legacy_ext_view.mkdir(parents=True)
    (legacy_ext_view / 'view.json').write_text('{}')
    # Seed auxiliary app.sqlite3 tables
    app.db.execute('CREATE TABLE IF NOT EXISTS suggestion_cache (session_id TEXT PRIMARY KEY, source_key TEXT NOT NULL, suggestion TEXT, updated_at REAL NOT NULL)')
    app.db.execute('CREATE TABLE IF NOT EXISTS automatic_naming_attempts (id TEXT PRIMARY KEY, source TEXT NOT NULL)')
    app.db.execute('CREATE TABLE IF NOT EXISTS feedback_excerpts (id TEXT PRIMARY KEY, session_id TEXT NOT NULL, payload TEXT NOT NULL)')
    app.db.execute('CREATE TABLE IF NOT EXISTS new_chat_handoffs (id TEXT PRIMARY KEY, owner TEXT NOT NULL, source TEXT NOT NULL, status TEXT NOT NULL, updated REAL NOT NULL, value TEXT NOT NULL)')
    app.db.execute('CREATE TABLE IF NOT EXISTS collaboration_preparations (request_id TEXT PRIMARY KEY, configuration TEXT NOT NULL)')
    app.db.execute('INSERT INTO suggestion_cache VALUES (?,?,?,?)', (sid, 'k', 's', 1.0))
    app.db.execute('INSERT INTO automatic_naming_attempts VALUES (?,?)', (sid, 'src'))
    app.db.execute('INSERT INTO feedback_excerpts VALUES (?,?,?)', ('ex-1', sid, '{}'))
    app.db.execute('INSERT INTO new_chat_handoffs VALUES (?,?,?,?,?,?)', ('ho-1', 'web', sid, 'done', 1.0, json.dumps({'source': sid})))
    app.db.execute('INSERT INTO collaboration_preparations VALUES (?,?)', ('req-1', json.dumps({'sessionId': sid})))
    app.db.commit()
    result = await command(app, 'web', 'session.delete', {'id': sid})
    assert result['result']['deleted'] is True and not result['result']['cleanupPending']
    await managed_deletion.wait_pending_purges(app)
    assert not reports_dir.exists()
    assert not owned_res.exists()
    assert not legacy_ext_view.exists()
    assert not native.exists()
    assert not store.checkpoint_path.exists()
    for table in ('suggestion_cache', 'automatic_naming_attempts', 'feedback_excerpts', 'new_chat_handoffs', 'collaboration_preparations'):
        assert app.db.execute(f'SELECT count(*) FROM {table}').fetchone()[0] == 0
    # Empty directories without retained flock anchor files are pruned cleanly.
    empty_dir = tmp_path / 'empty-checkpoint-dir'
    empty_dir.mkdir()
    managed_deletion._cleanup_empty_dirs({'checkpointDirs': [str(empty_dir)]})
    assert not empty_dir.exists()


async def test_delete_preserves_post_staging_external_dir_and_evicts_external_view_cache(app, monkeypatch):
    import hashlib
    from amplifier_web.session_projection import view_path

    # 1. A replacement external-conversations/<digest> directory created after staging
    # must NOT be removed by post-purge _cleanup_workspace_resources().
    row = await create(app, 'ext-post-stage')
    sid = row['id']
    legacy_dir = app.data_dir / 'external-conversations' / hashlib.sha256(sid.encode()).hexdigest()
    legacy_dir.mkdir(parents=True)
    (legacy_dir / 'view.json').write_text('{"old":true}', encoding='utf-8')

    original_stage = managed_deletion._stage
    recreated = {'done': False}

    def stage_then_recreate(plan, **kwargs):
        original_stage(plan, **kwargs)
        if not recreated['done']:
            recreated['done'] = True
            legacy_dir.mkdir(parents=True, exist_ok=True)
            (legacy_dir / 'view.json').write_text('{"replacement":true}', encoding='utf-8')

    monkeypatch.setattr(managed_deletion, '_stage', stage_then_recreate)
    result = await command(app, 'web', 'session.delete', {'id': sid})
    assert result['result']['deleted'] is True
    await managed_deletion.wait_pending_purges(app)
    assert recreated['done'] is True
    assert (legacy_dir / 'view.json').read_text(encoding='utf-8') == '{"replacement":true}'

    # 2. Deleting a chat whose external view cache key has no on-disk sidecar directory
    # still evicts that key from app._view_cache.
    monkeypatch.setattr(managed_deletion, '_stage', original_stage)
    row2 = await create(app, 'ext-cache-evict')
    sid2 = row2['id']
    fake_ext_key = str(view_path(app.data_dir, {'id': sid2, 'externalAgent': {'id': 'fixture'}}))
    app._view_cache[fake_ext_key] = '{"cached":true}'
    assert not (app.data_dir / 'external-conversations' / hashlib.sha256(sid2.encode()).hexdigest()).exists()
    result2 = await command(app, 'web', 'session.delete', {'id': sid2})
    assert result2['result']['deleted'] is True
    await managed_deletion.wait_pending_purges(app)
    assert fake_ext_key not in app._view_cache


async def test_new_identical_resource_after_staging_is_preserved(app, monkeypatch):
    from amplifier_web.resource_files import put
    row = await create(app); other = await create(app)
    content = {'text': 'identical new resource'}
    body = put(app.db, content)
    app.state['canvasArtifacts'] = [{'id': 'owned', 'sessionId': row['id'], 'body': body}]
    app._save(); value = await preview(app, row['id'])
    original_stage = managed_deletion._stage
    published = {'done': False}

    def stage(plan, **kwargs):
        original_stage(plan, **kwargs)
        db = kwargs.get('db')
        if db is None or published['done']:
            return
        published['done'] = True
        db.rollback()  # Release the staging-only lock before a new publication.
        # Simulate another publication after the atomic staging boundary.
        fresh = put(db, content)
        db.commit()
        app.state['canvasArtifacts'].append({'id': 'new', 'sessionId': other['id'], 'body': fresh})

    monkeypatch.setattr(managed_deletion, '_stage', stage)
    result = await delete(app, value)
    assert not result['result']['cleanupPending']
    await managed_deletion.wait_pending_purges(app)
    assert published['done'] is True
    assert (app.data_dir / 'artifacts' / (body['$resource'] + '.json')).is_file()
    assert app.db.execute('SELECT id FROM state_resources WHERE id=?', (body['$resource'],)).fetchone()


async def test_workspace_chat_delete_preserves_independent_forks(app, tmp_path):
    first = await command(app, 'web', 'session.create', {})
    sid = first['sessionId']
    native = native_session(tmp_path, sid)
    fork_id = str(uuid.uuid4())
    fork_dir = native_session(
        tmp_path, fork_id,
        metadata={'parent_id': sid, 'forked_from_turn': 1, 'forked_at': '2026-12-15T00:00:00Z'},
    )
    worker_id = str(uuid.uuid4())
    worker_dir = native_session(tmp_path, worker_id, metadata={'parent_id': sid})
    result = await command(app, 'web', 'session.delete', {'id': sid})
    assert result['result']['deleted'] is True and not result['result']['cleanupPending']
    await managed_deletion.wait_pending_purges(app)
    assert not native.exists()
    assert not worker_dir.exists()
    # Independent fork must remain completely untouched and not tombstoned.
    assert fork_dir.is_dir()
    assert not managed_deletion.removed(app.db, fork_id)


async def test_concurrent_attachment_adoption_during_final_plan_preserves_attachment(app, monkeypatch):
    from amplifier_web.attachments import save
    row = await create(app); other = await create(app)
    shared = save(app.data_dir, 'adopted.txt', 'YWRvcHRlZA==')
    row['messages'] = [{'id': 'm1', 'role': 'user', 'text': 'initial', 'attachments': [shared]}]
    app._save()
    original_read_plan = managed_deletion._read_plan
    calls = {'n': 0}

    def read_plan_with_concurrent_adoption(*args, **kwargs):
        result = original_read_plan(*args, **kwargs)
        calls['n'] += 1
        if calls['n'] == 1:
            # Another chat adopts the attachment after the single off-thread plan snapshot was taken.
            other['messages'] = [{'id': 'm2', 'role': 'user', 'text': 'adopted', 'attachments': [shared]}]
        return result

    monkeypatch.setattr(managed_deletion, '_read_plan', read_plan_with_concurrent_adoption)
    result = await command(app, 'web', 'session.delete', {'id': row['id']})
    assert result['result']['deleted'] is True
    assert calls['n'] == 1
    await managed_deletion.wait_pending_purges(app)
    assert (app.data_dir / 'attachments' / shared['id'] / 'content').is_file()
    assert not any(item['id'] == row['id'] for item in app.state['sessions'])


async def test_agent_delete_requires_token_and_reviewed_token_enforces_scope(app):
    row = await create(app); other = await create(app); files = Path(row['workspace'])
    # Non-UI (agent) caller must supply a confirmationToken from session.deletePreview.
    with pytest.raises(AppError, match='session.deletePreview'):
        await command(app, 'agent', 'session.delete', {'id': row['id']}, origin='agent', caller_session_id=row['id'])
    # Token-bearing delete enforces BOTH record scope AND owned-file scope.
    value = await preview(app, row['id'], 'agent')
    (files / 'added-after-preview.txt').write_text('unreviewed file')
    with pytest.raises(AppError, match='changed since'):
        await delete(app, value, 'agent')
    assert (files / 'added-after-preview.txt').read_text() == 'unreviewed file'
    value = await preview(app, row['id'], 'agent')
    row['messages'] = [{'id': 'm-new', 'role': 'user', 'text': 'changed after preview'}]
    app._save()
    with pytest.raises(AppError, match='changed since'):
        await delete(app, value, 'agent')
    # Fresh preview succeeds even if an unrelated chat bumps app revision afterwards.
    value = await preview(app, row['id'], 'agent')
    other['title'] = 'Unrelated rename'
    app._publish()
    result = await delete(app, value, 'agent')
    assert result['result']['deleted'] is True


async def test_active_test_environment_refuses_delete_while_retired_and_passive_allocations_clean_up(app):
    from amplifier_web import task_resources
    row = await create(app, 'env-owner'); sid = row['id']
    with task_resources.connect(app.data_dir) as rdb:
        task_resources.save(rdb, {'id': 'env-1', 'workspaceId': 'ws-1', 'sessionId': sid, 'status': 'running', 'kind': 'test-environment'})
        task_resources.save(rdb, {'id': 'scratch-1', 'workspaceId': 'ws-1', 'sessionId': sid, 'status': 'ready', 'kind': 'scratch-directory'})
        rdb.commit()
    with pytest.raises(AppError, match='active test environment'):
        await command(app, 'web', 'session.delete', {'id': sid})
    # Allocation rows stay intact on refusal.
    with task_resources.connect(app.data_dir) as rdb:
        assert rdb.execute('SELECT status FROM allocations WHERE id=?', ('env-1',)).fetchone()[0] == 'running'
        rdb.execute("UPDATE allocations SET status='retired' WHERE id=?", ('env-1',))
        rdb.commit()
    # Once the test-environment is retired, passive ready scratch-directory allocations do not block deletion and are cleaned up.
    result = await command(app, 'web', 'session.delete', {'id': sid})
    assert result['result']['deleted'] is True
    await managed_deletion.wait_pending_purges(app)
    with task_resources.connect(app.data_dir) as rdb:
        assert rdb.execute('SELECT count(*) FROM allocations WHERE root=?', (sid,)).fetchone()[0] == 0


def test_check_no_mounts_refuses_cross_device_and_bind_mounts_while_allowing_symlinks(tmp_path, monkeypatch):
    root = tmp_path / 'managed'
    sub = root / 'mounted-dir'
    sub.mkdir(parents=True)
    outside = tmp_path / 'outside'
    outside.mkdir()
    (root / 'link').symlink_to(outside, target_is_directory=True)
    # Ordinary directory with in-tree symlink passes cleanly.
    managed_deletion._check_no_mounts(root)
    # Same-filesystem bind mount reported in /proc/self/mountinfo is refused.
    monkeypatch.setattr(managed_deletion, '_mountpoints', lambda: (sub.resolve(),))
    with pytest.raises(ValueError, match='mounted filesystem'):
        managed_deletion._check_no_mounts(root)
    # Cross-device mount (st_dev mismatch) is also refused even without mountinfo.
    monkeypatch.setattr(managed_deletion, '_mountpoints', lambda: ())
    with pytest.raises(ValueError, match='mounted filesystem'):
        managed_deletion._check_no_mounts(root, root_dev=root.stat().st_dev + 1)


async def test_mid_deletion_selected_chat_does_not_break_unrelated_worker_events(tmp_path, monkeypatch, caplog):
    import logging
    import sys
    from amplifier_web.runtime import RuntimeManager

    script = (
        "import json, sys, time\n"
        "for line in sys.stdin:\n"
        "    data = json.loads(line)\n"
        "    op = data.get('op')\n"
        "    if op == 'start':\n"
        "        print(json.dumps({'type': 'runtime.ready', 'sessionId': data['session']['id']}), flush=True)\n"
        "    elif op == 'send':\n"
        "        req = data.get('id')\n"
        "        iid = data['input_id']\n"
        "        print(json.dumps({'op': 'reply', 'id': req, 'result': {'accepted': True}}), flush=True)\n"
        "        print(json.dumps({'type': 'generation.started', 'generation_id': 'gen-' + iid, 'initial_input_id': iid, 'observedAt': time.time()}), flush=True)\n"
        "        print(json.dumps({'type': 'assistant.message', 'input_id': iid, 'text': 'still alive during peer delete'}), flush=True)\n"
        "        print(json.dumps({'type': 'generation.finished', 'generation_id': 'gen-' + iid, 'input_ids': [iid], 'disposition': 'manager_turn_finished'}), flush=True)\n"
        "    elif op == 'stop':\n"
        "        break\n"
    )
    manager = RuntimeManager(command=[sys.executable, '-c', script])
    manager.retention.wake = lambda: None
    app = AppService(tmp_path / 'app', manager, workspace=tmp_path)
    app.clients.attach('web', kind='web')
    app.clients.attach('peer', kind='web')
    browser_queue = session_queue = delete_task = None
    entered = threading.Event()
    release = threading.Event()
    try:
        running = await create(app)
        deleting = await create(app)
        deleting['messages'] = [{'id': 'm-del', 'role': 'user', 'text': 'chat being deleted'}]
        app._save()
        # User selects the chat being deleted in the browser client while `running` has a live worker.
        await command(app, 'web', 'session.select', {'id': deleting['id']})
        await command(app, 'peer', 'session.select', {'id': running['id']})
        with app.clients.bind('web'):
            browser_queue = app.subscribe()
            session_queue = app.subscribe(deleting['id'])
        await manager.start(running, app.on_runtime_event)
        worker_row = manager.workers[running['id']]

        original_read_plan = managed_deletion._read_plan

        def paused_read_plan(*args, **kwargs):
            if deleting.get('_deleting') and not entered.is_set():
                # Runs off-thread after row['_deleting'] = True is set and app.lock is released.
                entered.set()
                assert release.wait(timeout=10)
            return original_read_plan(*args, **kwargs)

        monkeypatch.setattr(managed_deletion, '_read_plan', paused_read_plan)
        delete_task = asyncio.create_task(command(app, 'web', 'session.delete', {'id': deleting['id']}))
        assert await asyncio.to_thread(entered.wait, 5)
        assert deleting.get('_deleting') is True

        # Drain any pre-window frames and force a cold cache-miss projection during the delete window.
        while not browser_queue.empty():
            browser_queue.get_nowait()
        while not session_queue.empty():
            session_queue.get_nowait()
        pre_window_revision = app.state['revision']
        app._client_snapshots.clear()
        app._browser_snapshot = None

        # Mutating actions on the deleting chat are still refused with 409.
        with pytest.raises(AppError, match='chat is being deleted') as exc_info:
            await command(app, 'web', 'conversation.send', {'sessionId': deleting['id'], 'text': 'blocked'})
        assert exc_info.value.status == 409

        with caplog.at_level(logging.WARNING):
            # Cold passive browser/session projections (including transcript_windows._wire) succeed
            # without 409 and without leaking private deletion markers.
            with app.clients.bind('web'):
                browser_snap = app.browser_state()
                session_snap = app.session_state(deleting['id'])
            assert all('_deleting' not in row and '_deleting_preserve_workspace' not in row
                       for row in browser_snap.get('sessions', []))
            assert all('_deleting' not in row and '_deleting_preserve_workspace' not in row
                       for row in session_snap.get('sessions', []))

            # Unrelated fan-outs outside _publish (e.g. peer session.pin) also succeed cleanly.
            pin_result = await command(app, 'peer', 'session.pin', {'id': running['id'], 'pinned': True})
            assert pin_result['accepted'] is True

            # While `deleting` is selected and mid-deletion, the unrelated live worker completes its turn.
            send_result = await command(app, 'peer', 'conversation.send', {
                'sessionId': running['id'], 'text': 'run while sibling deletes'})
            assert send_result['delivery'] == 'accepted'
            async with asyncio.timeout(5):
                while not (
                    any(m.get('role') == 'assistant' and m.get('text') == 'still alive during peer delete'
                        for m in running['messages'])
                    and (running.get('collaborationGeneration') or {}).get('terminal') is True
                ):
                    await asyncio.sleep(0.02)

        assert worker_row['process'].returncode is None
        assert manager.workers.get(running['id']) is worker_row
        assert running.get('status') != 'error'
        assert running.get('errorType') != 'WorkerCommunicationError'
        # Fresh post-window frames arrived for the browser watching `deleting` with zero projection warnings.
        frames = []
        while not browser_queue.empty():
            frames.append(browser_queue.get_nowait())
        assert frames and frames[-1]['revision'] > pre_window_revision
        assert not any('Failed to project state' in rec.message for rec in caplog.records)

        release.set()
        deleted = await asyncio.wait_for(delete_task, 10)
        assert deleted['result']['deleted'] is True
        assert not any(item['id'] == deleting['id'] for item in app.state['sessions'])
        assert worker_row['process'].returncode is None
    finally:
        release.set()
        if delete_task is not None and not delete_task.done():
            delete_task.cancel()
            await asyncio.gather(delete_task, return_exceptions=True)
        if browser_queue is not None:
            app.unsubscribe(browser_queue)
        if session_queue is not None:
            app.unsubscribe(session_queue)
        await app.close()


async def test_publish_deliver_isolates_single_client_projection_error(app, monkeypatch, caplog):
    import logging

    app.clients.attach('bad-web', kind='web')
    app.clients.attach('good-web', kind='web')
    session = await create(app)
    await command(app, 'bad-web', 'session.select', {'id': session['id']})
    await command(app, 'good-web', 'session.select', {'id': session['id']})
    with app.clients.bind('bad-web'):
        bad_queue = app.subscribe()
    with app.clients.bind('good-web'):
        good_queue = app.subscribe()

    original_browser_state = app.browser_state
    fault = {'mode': 'runtime'}

    def flaky_browser_state(session_id=None, **options):
        if app.clients.current.get() == 'bad-web':
            if fault['mode'] == 'runtime':
                raise RuntimeError('synthetic client projection failure')
            if fault['mode'] == 'assertion':
                raise AssertionError('invariant violation must propagate')
        return original_browser_state(session_id=session_id, **options)

    monkeypatch.setattr(app, 'browser_state', flaky_browser_state)
    try:
        with caplog.at_level(logging.WARNING):
            await app.on_runtime_event('assistant.message', {
                'sessionId': session['id'],
                'text': 'delivered to healthy clients',
            })
        assert bad_queue.empty()
        assert not good_queue.empty()
        snapshot = good_queue.get_nowait()
        assert snapshot['revision'] == app.state['revision']
        assert app._progress_dirty is False
        assert any('Failed to project state for client bad-web' in rec.message and 'RuntimeError' in rec.message
                   and rec.exc_info is None
                   for rec in caplog.records)
        assert not any('synthetic client projection failure' in rec.message for rec in caplog.records)

        # Transient failure must not poison subsequent publications once cleared.
        fault['mode'] = None
        await app.on_runtime_event('assistant.message', {
            'sessionId': session['id'],
            'text': 'recovered on next publish',
        })
        assert not bad_queue.empty()
        assert bad_queue.get_nowait()['revision'] == app.state['revision']

        # Programming/test AssertionErrors must still propagate loudly.
        fault['mode'] = 'assertion'
        with pytest.raises(AssertionError, match='invariant violation'):
            await app.on_runtime_event('assistant.message', {
                'sessionId': session['id'],
                'text': 'assertion propagates',
            })
    finally:
        fault['mode'] = None
        app.unsubscribe(bad_queue)
        app.unsubscribe(good_queue)


async def test_delete_fails_closed_when_workspace_resources_ledger_unreadable_or_missing_schema(app, tmp_path, monkeypatch):
    import hashlib
    from amplifier_web import managed_deletion as md
    row = await create(app, 'ledger-guard')
    sid = row['id']
    res_dir = app.data_dir / 'workspace-resources'
    res_dir.mkdir(parents=True, exist_ok=True)
    owned_res = res_dir / 'owned' / hashlib.sha256(sid.encode()).hexdigest()
    owned_res.mkdir(parents=True, exist_ok=True)
    (owned_res / 'keep.txt').write_text('preserved')
    ledger = res_dir / 'reservations.sqlite3'

    # Case 1: Existing ledger missing allocations table -> _idle refuses deletion and _cleanup_workspace_resources fails closed.
    with sqlite3.connect(ledger) as db:
        db.execute('CREATE TABLE unrelated(x TEXT)')
    with pytest.raises(AppError, match='Workspace resource ledger could not be verified'):
        await command(app, 'web', 'session.delete', {'id': sid})
    with pytest.raises(ValueError, match='Workspace resource ledger could not be verified'):
        md._cleanup_workspace_resources(app.data_dir, {'ids': [sid]})
    assert (owned_res / 'keep.txt').is_file()

    # Case 2: Corrupt/unreadable ledger -> _idle refuses deletion and _cleanup_workspace_resources fails closed.
    ledger.write_bytes(b'not-a-valid-sqlite-database')
    with pytest.raises(AppError, match='Workspace resource ledger could not be verified'):
        await command(app, 'web', 'session.delete', {'id': sid})
    with pytest.raises(ValueError, match='Workspace resource ledger could not be verified'):
        md._cleanup_workspace_resources(app.data_dir, {'ids': [sid]})
    assert (owned_res / 'keep.txt').is_file()

    # Case 2b: Dangling symlink at reservations.sqlite3 -> fails closed before confirmation and preserves files.
    ledger.unlink()
    ledger.symlink_to(tmp_path / 'does-not-exist.sqlite3')
    with pytest.raises(AppError, match='symbolic link'):
        await command(app, 'web', 'session.delete', {'id': sid})
    with pytest.raises(ValueError, match='symbolic link'):
        md._cleanup_workspace_resources(app.data_dir, {'ids': [sid]})
    assert (owned_res / 'keep.txt').is_file()

    # Case 3: Ledger becomes corrupt or replaced by a dangling symlink AFTER confirmation (during purge & startup recovery) ->
    # resource files survive and deletion remains confirmed (pending), never compacted to done.
    ledger.unlink()
    with sqlite3.connect(ledger) as db:
        db.execute('CREATE TABLE allocations(id TEXT PRIMARY KEY, workspace TEXT, root TEXT, status TEXT, body TEXT)')
    real_purge = md._purge

    def corrupt_before_purge(home, plan):
        ledger.write_bytes(b'corrupted-after-confirmation')
        return real_purge(home, plan)

    monkeypatch.setattr(md, '_purge', corrupt_before_purge)
    result = await command(app, 'web', 'session.delete', {'id': sid})
    assert result['result']['deleted'] is True and result['result']['cleanupPending'] is False
    await managed_deletion.wait_pending_purges(app)
    assert app.db.execute('SELECT phase FROM managed_deletions WHERE id=?', (sid,)).fetchone()[0] == 'confirmed'
    assert (await command(app, 'web', 'session.delete', {'id': sid}))['result']['cleanupPending'] is True
    # Staged resource directory must still exist (was not deleted by _purge).
    token = app.db.execute('SELECT token FROM managed_deletions WHERE id=?', (sid,)).fetchone()[0]
    staged_owned = owned_res.with_name('.unified-delete-' + token + '-' + owned_res.name)
    assert (owned_res / 'keep.txt').is_file() or (staged_owned / 'keep.txt').is_file()

    # Startup recovery with the ledger still corrupt OR replaced by a dangling symlink preserves files and keeps phase='confirmed'.
    monkeypatch.setattr(md, '_purge', real_purge)
    md.recover(app.data_dir, app.db, app.state)
    assert app.db.execute('SELECT phase FROM managed_deletions WHERE id=?', (sid,)).fetchone()[0] == 'confirmed'
    assert (owned_res / 'keep.txt').is_file() or (staged_owned / 'keep.txt').is_file()

    ledger.unlink()
    ledger.symlink_to(tmp_path / 'dangling-after-confirm.sqlite3')
    md.recover(app.data_dir, app.db, app.state)
    assert app.db.execute('SELECT phase FROM managed_deletions WHERE id=?', (sid,)).fetchone()[0] == 'confirmed'
    assert (owned_res / 'keep.txt').is_file() or (staged_owned / 'keep.txt').is_file()

    # Repairing the ledger allows startup recovery to complete cleanly and compact to done.
    ledger.unlink()
    with sqlite3.connect(ledger) as db:
        db.execute('CREATE TABLE allocations(id TEXT PRIMARY KEY, workspace TEXT, root TEXT, status TEXT, body TEXT)')
    md.recover(app.data_dir, app.db, app.state)
    assert app.db.execute('SELECT phase FROM managed_deletions WHERE id=?', (sid,)).fetchone()[0] == 'done'
    assert not owned_res.exists() and not staged_owned.exists()


@pytest.mark.parametrize('voice_status', ['ended', 'disconnected', 'idle', 'error', 'failed', None])
async def test_inactive_voice_state_allows_delete_and_scrubs_dangling_voice_reference(app, voice_status):
    row = await create(app)
    sid = row['id']
    app.state['voice'] = {
        'status': voice_status,
        'sessionId': sid,
        'calls': [],
        'command': {'id': 'cmd-end', 'type': 'call.end', 'args': {'callId': 'rtc-1'}},
    }
    app.voice_service = SimpleNamespace(call=SimpleNamespace(session_id=sid, closed=True, closing=True, close_result={'ok': True}))

    result = await command(app, 'web', 'session.delete', {'id': sid})
    assert result['result']['deleted'] is True
    assert app.state['voice'] == {'status': 'disconnected'}


@pytest.mark.parametrize('voice_status', ['starting', 'connecting', 'connected', 'reconnecting', 'unknown_status'])
async def test_active_or_unknown_voice_status_refuses_delete(app, voice_status):
    row = await create(app)
    sid = row['id']
    app.state['voice'] = {'status': voice_status, 'sessionId': sid, 'calls': []}

    with pytest.raises(AppError, match='active work'):
        await preview(app, sid)
    with pytest.raises(AppError, match='active work'):
        await command(app, 'web', 'session.delete', {'id': sid})


@pytest.mark.parametrize('call_attrs', [
    {'closed': False, 'closing': False, 'close_result': None},
    {'closed': False, 'closing': True, 'close_result': None},
    {'closed': True, 'closing': True, 'close_result': None},
])
async def test_live_voice_call_refuses_delete_even_if_state_status_ended(app, call_attrs):
    row = await create(app)
    sid = row['id']
    app.state['voice'] = {'status': 'ended', 'sessionId': sid, 'calls': []}
    app.voice_service = SimpleNamespace(call=SimpleNamespace(session_id=sid, **call_attrs))

    with pytest.raises(AppError, match='active work'):
        await preview(app, sid)
    with pytest.raises(AppError, match='active work'):
        await command(app, 'web', 'session.delete', {'id': sid})


async def test_voice_calls_list_blocks_active_and_prunes_inactive_entries(app):
    row = await create(app)
    other = await create(app)
    sid, other_sid = row['id'], other['id']

    # Statusless or active call entry for the deleted session refuses fail-closed.
    for entry in ({'sessionId': sid}, {'sessionId': sid, 'status': 'connected'}):
        app.state['voice'] = {'status': 'disconnected', 'calls': [entry, {'sessionId': other_sid, 'status': 'connected'}]}
        with pytest.raises(AppError, match='active work'):
            await command(app, 'web', 'session.delete', {'id': sid})

    # Ended top-level call for deleted session with unrelated active call preserves unrelated entry.
    original_voice = {
        'status': 'ended',
        'sessionId': sid,
        'calls': [
            {'sessionId': sid, 'status': 'ended'},
            {'sessionId': other_sid, 'status': 'connected'},
        ],
    }
    app.state['voice'] = original_voice
    retained = managed_deletion._retained_view(app.state, {'ids': [sid], 'artifactIds': [], 'preserveWorkspace': True, 'workspace': row['workspace']})
    assert retained['voice'] == {'status': 'disconnected', 'calls': [{'sessionId': other_sid, 'status': 'connected'}]}
    assert app.state['voice'] is original_voice and len(app.state['voice']['calls']) == 2

    result = await command(app, 'web', 'session.delete', {'id': sid})
    assert result['result']['deleted'] is True
    assert app.state['voice'] == {
        'status': 'disconnected',
        'calls': [{'sessionId': other_sid, 'status': 'connected'}],
    }


async def test_scrub_voice_handles_command_ownership_and_unrelated_active_voice(app):
    # Direction 1: ended call for A with pending call.start for B -> deleting A preserves B's command.
    row_a = await create(app)
    row_b = await create(app)
    sid_a, sid_b = row_a['id'], row_b['id']
    cmd_b = {'id': 'cmd-b', 'type': 'call.start', 'args': {'sessionId': sid_b}}
    app.state['voice'] = {'status': 'ended', 'sessionId': sid_a, 'calls': None, 'command': cmd_b}

    result = await command(app, 'web', 'session.delete', {'id': sid_a})
    assert result['result']['deleted'] is True
    assert app.state['voice'] == {'status': 'disconnected', 'command': cmd_b}

    # Direction 2: ended call for B with pending call.start for C -> deleting C drops C's command only.
    row_c = await create(app)
    sid_c = row_c['id']
    cmd_c = {'id': 'cmd-c', 'type': 'call.start', 'args': {'sessionId': sid_c}}
    app.state['voice'] = {'status': 'ended', 'sessionId': sid_b, 'command': cmd_c}

    result = await command(app, 'web', 'session.delete', {'id': sid_c})
    assert result['result']['deleted'] is True
    assert app.state['voice'] == {'status': 'ended', 'sessionId': sid_b}

    # Unrelated live voice call on B neither blocks deleting D nor gets scrubbed.
    row_d = await create(app)
    sid_d = row_d['id']
    live_b = {'status': 'connected', 'sessionId': sid_b}
    app.state['voice'] = live_b
    app.voice_service = SimpleNamespace(call=SimpleNamespace(session_id=sid_b, closed=False, closing=False, close_result=None))

    result = await command(app, 'web', 'session.delete', {'id': sid_d})
    assert result['result']['deleted'] is True
    assert app.state['voice'] is live_b


@pytest.mark.parametrize('client', ['web', 'agent'])
async def test_session_delete_returns_without_waiting_for_background_purge_and_retains_locks(app, monkeypatch, client):
    import threading
    from filelock import FileLock, Timeout

    row = await create(app, f'async-purge-{client}')
    sid = row['id']
    files = Path(row['workspace'])
    (files / 'big.txt').write_text('payload')
    native = native_session(files, sid)
    await app.history.refresh()

    value = await preview(app, sid, client) if client == 'agent' else None

    entered = threading.Event()
    release = threading.Event()
    real_purge = managed_deletion._purge

    def blocking_purge(home, plan):
        entered.set()
        assert release.wait(timeout=10), 'test timed out waiting to unblock background purge'
        return real_purge(home, plan)

    monkeypatch.setattr(managed_deletion, '_purge', blocking_purge)

    try:
        if client == 'agent':
            result = await asyncio.wait_for(delete(app, value, client), timeout=5.0)
        else:
            result = await asyncio.wait_for(command(app, 'web', 'session.delete', {'id': sid}), timeout=5.0)
        assert result['result'] == {'id': sid, 'deleted': True, 'cleanupPending': False}

        # Chat is hidden immediately in active state, directory listing, browser_state, and history refresh.
        assert not any(s['id'] == sid for s in app.state['sessions'])
        assert not any(s['id'] == sid for s in app.directory.select(limit=-1))
        bstate = app.browser_state()
        assert not any(s['id'] == sid for s in bstate['sessions'])
        assert 'pendingDeletionCleanups' not in bstate
        await app.history.refresh()
        assert not any(s['id'] == sid for s in app.state['sessions'])
        assert not any(s['id'] == sid for s in app.directory.select(limit=-1))

        assert sid in app.deletion_purge_tasks and not app.deletion_purge_tasks[sid].done()
        assert app.db.execute('SELECT phase FROM managed_deletions WHERE id=?', (sid,)).fetchone()[0] == 'confirmed'

        # Background purge has started and is blocked; locks remain held until it finishes.
        assert await asyncio.to_thread(entered.wait, 5.0)
        saved = json.loads(app.db.execute('SELECT value FROM managed_deletions WHERE id=?', (sid,)).fetchone()[0])
        lock_paths = [*saved['coordinationLocks'], *saved['metadataLocks']]
        assert lock_paths
        for lock_path in lock_paths:
            with pytest.raises(Timeout):
                FileLock(lock_path).acquire(timeout=0)

        # Idempotent repeat while background purge is actively running reports cleanupPending=False.
        if client == 'agent':
            repeat = await delete(app, value, client)
        else:
            repeat = await command(app, 'web', 'session.delete', {'id': sid})
        assert repeat['result'] == {'id': sid, 'deleted': True, 'cleanupPending': False}
    finally:
        release.set()

    await managed_deletion.wait_pending_purges(app)
    assert sid not in app.deletion_purge_tasks
    assert app.db.execute('SELECT phase FROM managed_deletions WHERE id=?', (sid,)).fetchone()[0] == 'done'
    assert not files.parent.exists()
    assert not native.exists()
    assert not list((app.data_dir / 'chats').glob('.unified-delete-*'))
    assert not app.pending_deletion_cleanups()

    # Locks are cleanly released once background purge settles.
    for lock_path in lock_paths:
        probe = FileLock(lock_path)
        probe.acquire(timeout=0)
        probe.release()


@pytest.mark.parametrize('client', ['web', 'agent'])
async def test_session_delete_runs_single_reviewed_plan_and_no_lock_held_scans(app, monkeypatch, client):
    from amplifier_web.attachments import save
    from amplifier_web.resource_files import put

    row = await create(app, f'single-pass-{client}')
    sid = row['id']
    files = Path(row['workspace'])
    (files / 'doc.txt').write_text('hello')
    att = save(app.data_dir, 'file.txt', 'aGVsbG8=')
    art = put(app.db, {'text': 'private artifact'})
    row['messages'] = [{'id': 'm1', 'role': 'user', 'text': 'hi', 'attachments': [att]}]
    app.state['canvasArtifacts'] = [{'id': 'a1', 'sessionId': sid, 'body': art}]
    app._save()

    value = await preview(app, sid, client) if client == 'agent' else None

    reviewed_calls = []
    resources_locked = []
    reconcile_locked = []
    stage_locked = []

    orig_reviewed = managed_deletion.reviewed_plan
    orig_resources = managed_deletion._resources
    orig_reconcile = managed_deletion._reconcile_resources
    orig_stage = managed_deletion._stage

    async def counted_reviewed(*args, **kwargs):
        reviewed_calls.append((args[1], kwargs))
        return await orig_reviewed(*args, **kwargs)

    def tracked_resources(*args, **kwargs):
        resources_locked.append(app.lock.locked())
        return orig_resources(*args, **kwargs)

    async def tracked_reconcile(*args, **kwargs):
        reconcile_locked.append(app.lock.locked())
        return await orig_reconcile(*args, **kwargs)

    def tracked_stage(*args, **kwargs):
        stage_locked.append(app.lock.locked())
        return orig_stage(*args, **kwargs)

    monkeypatch.setattr(managed_deletion, 'reviewed_plan', counted_reviewed)
    monkeypatch.setattr(managed_deletion, '_resources', tracked_resources)
    monkeypatch.setattr(managed_deletion, '_reconcile_resources', tracked_reconcile)
    monkeypatch.setattr(managed_deletion, '_stage', tracked_stage)

    if client == 'agent':
        result = await delete(app, value, client)
    else:
        result = await command(app, 'web', 'session.delete', {'id': sid})
    assert result['result'] == {'id': sid, 'deleted': True, 'cleanupPending': False}
    await managed_deletion.wait_pending_purges(app)

    assert len(reviewed_calls) == 1, f'Expected 1 reviewed_plan() call, got {len(reviewed_calls)}: {reviewed_calls}'
    assert resources_locked and all(locked is False for locked in resources_locked), f'_resources held app.lock: {resources_locked}'
    assert reconcile_locked and all(locked is False for locked in reconcile_locked), f'_reconcile_resources held app.lock: {reconcile_locked}'
    assert stage_locked and all(locked is False for locked in stage_locked), f'_stage held app.lock: {stage_locked}'
    assert not files.parent.exists()


async def test_app_close_waits_for_in_flight_background_purge_before_closing_db(app, monkeypatch):
    import threading

    row = await create(app, 'close-settles-purge')
    sid = row['id']
    files = Path(row['workspace'])
    (files / 'item.txt').write_text('data')

    entered = threading.Event()
    release = threading.Event()
    real_purge = managed_deletion._purge

    def slow_purge(home, plan):
        entered.set()
        assert release.wait(timeout=10), 'test timed out waiting to unblock purge during close'
        return real_purge(home, plan)

    monkeypatch.setattr(managed_deletion, '_purge', slow_purge)

    try:
        result = await command(app, 'web', 'session.delete', {'id': sid})
        assert result['result'] == {'id': sid, 'deleted': True, 'cleanupPending': False}
        assert await asyncio.to_thread(entered.wait, 5.0)

        close_task = asyncio.create_task(app.close())
        await asyncio.sleep(0.05)
        assert not close_task.done(), 'AppService.close() must wait for in-flight background purge before closing DBs'
        release.set()
        await asyncio.wait_for(close_task, timeout=5.0)
    finally:
        release.set()

    with sqlite3.connect(app.data_dir / 'app.sqlite3') as db:
        assert db.execute('SELECT phase FROM managed_deletions WHERE id=?', (sid,)).fetchone()[0] == 'done'
    assert not list((app.data_dir / 'chats').glob('.unified-delete-*'))


async def test_background_purge_failure_records_structured_observability_and_clears_on_recovery(app, tmp_path, monkeypatch):
    row = await create(app, 'bg-fail-obs')
    sid = row['id']
    files = Path(row['workspace'])
    (files / 'keep.txt').write_text('survives background purge error')

    original_stage = managed_deletion._stage
    recorded_events = []
    orig_record = app.diagnostics.record

    def capture_diag(stream, payload, **kwargs):
        recorded_events.append((stream, payload))
        return orig_record(stream, payload, **kwargs)

    monkeypatch.setattr(app.diagnostics, 'record', capture_diag)
    monkeypatch.setattr(managed_deletion, '_stage', lambda *a, **k: (_ for _ in ()).throw(OSError('simulated disk full')))

    result = await command(app, 'web', 'session.delete', {'id': sid})
    assert result['result'] == {'id': sid, 'deleted': True, 'cleanupPending': False}
    await managed_deletion.wait_pending_purges(app)

    assert sid not in app.deletion_purge_tasks
    phase, raw_value = app.db.execute('SELECT phase, value FROM managed_deletions WHERE id=?', (sid,)).fetchone()
    assert phase == 'confirmed'
    saved = json.loads(raw_value)
    assert saved['cleanupStatus']['state'] == 'pending_retry'
    assert 'simulated disk full' in saved['cleanupStatus']['error']
    assert saved['cleanupStatus']['errorType'] == 'OSError'
    assert saved['cleanupStatus']['attempts'] == 1
    assert (files / 'keep.txt').is_file()

    # Structured observability on service helper, browser_state, repeat delete, and diagnostics.
    pending = app.pending_deletion_cleanups()
    assert len(pending) == 1 and pending[0]['id'] == sid and 'simulated disk full' in pending[0]['error']
    bstate = app.browser_state()
    assert len(bstate.get('pendingDeletionCleanups', [])) == 1
    assert bstate['pendingDeletionCleanups'][0]['id'] == sid
    repeat = await command(app, 'web', 'session.delete', {'id': sid})
    assert repeat['result']['deleted'] is True and repeat['result']['cleanupPending'] is True
    assert 'simulated disk full' in repeat['result'].get('warning', '')
    assert any(stream == 'app' and payload.get('event') == 'session:deleteCleanupFailed' for stream, payload in recorded_events)

    # Restart recovery completes purge and clears pendingDeletionCleanups (CX6).
    await app.close()
    monkeypatch.setattr(managed_deletion, '_stage', original_stage)
    restored = AppService(app.data_dir, Runtime(), workspace=tmp_path)
    try:
        assert restored.db.execute('SELECT phase FROM managed_deletions WHERE id=?', (sid,)).fetchone()[0] == 'done'
        assert not files.parent.exists()
        assert not restored.pending_deletion_cleanups()
        assert 'pendingDeletionCleanups' not in restored.browser_state()
    finally:
        await restored.close()


async def test_recovery_refuses_broken_symlink_replacement_on_unstaged_confirmed_plan(app, tmp_path, monkeypatch):
    row = await create(app, 'broken-symlink-guard')
    sid = row['id']
    files = Path(row['workspace'])
    (files / 'secret.txt').write_text('original')
    native = native_session(files, sid)

    original_purge = managed_deletion._purge
    monkeypatch.setattr(managed_deletion, '_purge', lambda *a, **k: (_ for _ in ()).throw(OSError('interrupted before staging')))
    await command(app, 'web', 'session.delete', {'id': sid})
    await managed_deletion.wait_pending_purges(app)
    assert app.db.execute('SELECT phase FROM managed_deletions WHERE id=?', (sid,)).fetchone()[0] == 'confirmed'

    saved = json.loads(app.db.execute('SELECT value FROM managed_deletions WHERE id=?', (sid,)).fetchone()[0])
    await app.close()
    monkeypatch.setattr(managed_deletion, '_purge', original_purge)

    # Replace every unstaged plan path with a broken symlink pointing outside.
    broken_target = tmp_path / 'nonexistent-outside-target'
    replaced = []
    for item in saved['paths']:
        p = Path(item['path'])
        if p.exists():
            import shutil
            if p.is_dir():
                shutil.rmtree(p)
            else:
                p.unlink()
            p.symlink_to(broken_target)
            replaced.append(p)
    assert replaced, 'Expected at least one unstaged path to replace with broken symlink'

    restored = AppService(app.data_dir, Runtime(), workspace=tmp_path)
    try:
        phase, raw_after = restored.db.execute('SELECT phase, value FROM managed_deletions WHERE id=?', (sid,)).fetchone()
        assert phase == 'confirmed', 'recover() must fail closed on broken symlinks and never mark done'
        after = json.loads(raw_after)
        assert 'symbolic link' in after['cleanupStatus']['error'].lower()
        assert any(item['id'] == sid for item in restored.pending_deletion_cleanups())
        assert all(p.is_symlink() for p in replaced)
    finally:
        await restored.close()


async def test_refusals_fail_closed_synchronously_before_hiding_committing_or_scheduling_purge(app, tmp_path):
    outside = tmp_path / 'outside-protected'
    outside.mkdir()
    (outside / 'intact.txt').write_text('must remain untouched')

    # 1) Active work refusal (working status & pending approval): chat stays visible, no confirmed row, no purge task.
    active = await create(app, 'active-work')
    active_sid = active['id']
    active_files = Path(active['workspace'])
    (active_files / 'work.txt').write_text('active')
    active['status'] = 'working'
    with pytest.raises(AppError, match='active work'):
        await command(app, 'web', 'session.delete', {'id': active_sid})
    assert any(s['id'] == active_sid for s in app.state['sessions'])
    assert any(s['id'] == active_sid for s in app.directory.select(limit=-1))
    assert app.db.execute('SELECT phase FROM managed_deletions WHERE id=?', (active_sid,)).fetchone() is None
    assert active_sid not in app.deletion_purge_tasks
    assert (active_files / 'work.txt').read_text() == 'active'

    active['status'] = 'idle'
    active['approvals'] = [{'id': 'apr-1', 'status': 'pending'}]
    with pytest.raises(AppError, match='active work'):
        await command(app, 'web', 'session.delete', {'id': active_sid})
    assert any(s['id'] == active_sid for s in app.state['sessions'])
    assert active_sid not in app.deletion_purge_tasks
    active['approvals'] = []

    # 2) Unsafe path refusal (root-level symlink replacement) on both direct UI delete and agent token delete.
    unsafe_ui = await create(app, 'unsafe-symlink-ui')
    ui_sid = unsafe_ui['id']
    ui_files = Path(unsafe_ui['workspace'])
    ui_files.rename(ui_files.with_name('real-files'))
    ui_files.symlink_to(outside, target_is_directory=True)
    with pytest.raises(AppError, match='symbolic link'):
        await command(app, 'web', 'session.delete', {'id': ui_sid})
    assert any(s['id'] == ui_sid for s in app.state['sessions'])
    assert any(s['id'] == ui_sid for s in app.directory.select(limit=-1))
    assert app.db.execute('SELECT phase FROM managed_deletions WHERE id=?', (ui_sid,)).fetchone() is None
    assert ui_sid not in app.deletion_purge_tasks
    assert (outside / 'intact.txt').read_text() == 'must remain untouched'

    unsafe_agent = await create(app, 'unsafe-symlink-agent')
    agent_sid = unsafe_agent['id']
    agent_files = Path(unsafe_agent['workspace'])
    agent_preview = await preview(app, agent_sid, 'agent')
    agent_files.rename(agent_files.with_name('real-files'))
    agent_files.symlink_to(outside, target_is_directory=True)
    with pytest.raises(AppError, match='symbolic link'):
        await delete(app, agent_preview, 'agent')
    assert any(s['id'] == agent_sid for s in app.state['sessions'])
    assert any(s['id'] == agent_sid for s in app.directory.select(limit=-1))
    assert app.db.execute('SELECT phase FROM managed_deletions WHERE id=?', (agent_sid,)).fetchone()[0] == 'preview'
    assert agent_sid not in app.deletion_purge_tasks
    assert (outside / 'intact.txt').read_text() == 'must remain untouched'


async def test_background_purge_cancellation_defers_lock_release_until_thread_exits(app, monkeypatch):
    import threading
    import time
    from filelock import FileLock, Timeout

    row = await create(app, 'cancel-defers-locks')
    sid = row['id']
    files = Path(row['workspace'])
    (files / 'item.txt').write_text('data')

    entered = threading.Event()
    release = threading.Event()
    real_purge = managed_deletion._purge

    def slow_purge(home, plan):
        entered.set()
        assert release.wait(timeout=10)
        return real_purge(home, plan)

    monkeypatch.setattr(managed_deletion, '_purge', slow_purge)

    try:
        await command(app, 'web', 'session.delete', {'id': sid})
        assert await asyncio.to_thread(entered.wait, 5.0)
        saved = json.loads(app.db.execute('SELECT value FROM managed_deletions WHERE id=?', (sid,)).fetchone()[0])
        lock_paths = [*saved['coordinationLocks'], *saved['metadataLocks']]
        assert lock_paths

        bg_task = app.deletion_purge_tasks[sid]
        bg_task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await bg_task

        # Even after the asyncio task is cancelled, locks stay held while the purge thread is still running.
        for lock_path in lock_paths:
            with pytest.raises(Timeout):
                FileLock(lock_path).acquire(timeout=0)
        assert app.db.execute('SELECT phase FROM managed_deletions WHERE id=?', (sid,)).fetchone()[0] == 'confirmed'
    finally:
        release.set()

    # Wait briefly for the worker thread to finish and trigger the done callback that releases locks.
    deadline = time.monotonic() + 5.0
    while True:
        try:
            for lock_path in lock_paths:
                probe = FileLock(lock_path)
                probe.acquire(timeout=0)
                probe.release()
            break
        except Timeout:
            assert time.monotonic() < deadline, 'Locks were not released after background purge thread exited'
            await asyncio.sleep(0.02)


async def test_concurrent_resource_and_container_adoption_during_reviewed_plan_preserves_state(app, tmp_path, monkeypatch):
    from amplifier_web.attachments import save as save_att
    from amplifier_web.resource_files import marked_references, put as put_res
    from amplifier_web.state_storage import resource as read_resource

    # Case 1: Direct content-addressed $resource adopted into surviving chat s2 via
    # INSERT OR IGNORE (0 SQLite total_changes) + in-memory mutation during off-thread reviewed_plan().
    s1 = await create(app, 'deleting-direct-res')
    s2 = await create(app, 'surviving-direct-res')
    payload = {'kind': 'direct', 'body': 'shared content-addressed resource'}
    body_ref = put_res(app.db, payload)
    rid = body_ref['$resource']
    app.state['canvasArtifacts'] = [{'id': 'art-s1', 'sessionId': s1['id'], 'body': body_ref}]
    app._save()

    # Case 2: Container $resource referencing both a nested $resource and an attachment,
    # adopted into surviving chat s4 during off-thread reviewed_plan() of s3.
    s3 = await create(app, 'deleting-container-res')
    s4 = await create(app, 'surviving-container-res')
    nested_payload = {'nested': 'must survive via container'}
    nested_ref = put_res(app.db, nested_payload)
    nested_rid = nested_ref['$resource']
    att = save_att(app.data_dir, 'nested-att.txt', 'bmVzdGVkLWF0dGFjaG1lbnQ=')
    container_payload = {'child': nested_ref, 'attachments': [att]}
    container_ref = put_res(app.db, container_payload)
    container_rid = container_ref['$resource']
    app.state['canvasArtifacts'].append({'id': 'art-s3', 'sessionId': s3['id'], 'body': container_ref})
    app._save()

    resources_locked = []
    reconcile_locked = []
    stage_locked = []
    orig_reviewed = managed_deletion.reviewed_plan
    orig_resources = managed_deletion._resources
    orig_reconcile = managed_deletion._reconcile_resources
    orig_stage = managed_deletion._stage

    def tracked_resources(*args, **kwargs):
        resources_locked.append(app.lock.locked())
        return orig_resources(*args, **kwargs)

    async def tracked_reconcile(*args, **kwargs):
        reconcile_locked.append(app.lock.locked())
        return await orig_reconcile(*args, **kwargs)

    def tracked_stage(*args, **kwargs):
        stage_locked.append(app.lock.locked())
        return orig_stage(*args, **kwargs)

    adopted_direct = {'done': False}
    adopted_container = {'done': False}

    async def reviewed_plan_with_concurrent_resource_adoption(*args, **kwargs):
        result = await orig_reviewed(*args, **kwargs)
        target_sid = args[1]
        if target_sid == s1['id'] and not adopted_direct['done']:
            adopted_direct['done'] = True
            # Simulate surviving chat s2 adopting the same content-addressed $resource
            # on the event loop while reviewed_plan() was off-lock: INSERT OR IGNORE
            # produces 0 SQLite total_changes and mutates app._state before deferred _save().
            before_changes = app.db.total_changes
            same_ref = put_res(app.db, payload)
            assert app.db.total_changes == before_changes
            app._state['canvasArtifacts'].append({'id': 'art-s2-adopted', 'sessionId': s2['id'], 'body': same_ref})
        elif target_sid == s3['id'] and not adopted_container['done']:
            adopted_container['done'] = True
            before_changes = app.db.total_changes
            same_container = put_res(app.db, container_payload)
            assert app.db.total_changes == before_changes
            app._state['canvasArtifacts'].append({'id': 'art-s4-adopted', 'sessionId': s4['id'], 'body': same_container})
        return result

    monkeypatch.setattr(managed_deletion, 'reviewed_plan', reviewed_plan_with_concurrent_resource_adoption)
    monkeypatch.setattr(managed_deletion, '_resources', tracked_resources)
    monkeypatch.setattr(managed_deletion, '_reconcile_resources', tracked_reconcile)
    monkeypatch.setattr(managed_deletion, '_stage', tracked_stage)

    r1 = await command(app, 'web', 'session.delete', {'id': s1['id']})
    assert r1['result'] == {'id': s1['id'], 'deleted': True, 'cleanupPending': False}
    await managed_deletion.wait_pending_purges(app)

    r3 = await command(app, 'web', 'session.delete', {'id': s3['id']})
    assert r3['result'] == {'id': s3['id'], 'deleted': True, 'cleanupPending': False}
    await managed_deletion.wait_pending_purges(app)

    assert adopted_direct['done'] is True
    assert adopted_container['done'] is True
    assert resources_locked and all(locked is False for locked in resources_locked)
    assert reconcile_locked and all(locked is False for locked in reconcile_locked)
    assert stage_locked and all(locked is False for locked in stage_locked)

    # All adopted resources, nested resources, and container-referenced attachments survived cleanly.
    assert app.db.execute('SELECT 1 FROM state_resources WHERE id=?', (rid,)).fetchone() is not None
    assert read_resource(app.db, rid) == payload
    assert app.db.execute('SELECT 1 FROM state_resources WHERE id=?', (container_rid,)).fetchone() is not None
    assert read_resource(app.db, container_rid) == container_payload
    assert app.db.execute('SELECT 1 FROM state_resources WHERE id=?', (nested_rid,)).fetchone() is not None
    assert read_resource(app.db, nested_rid) == nested_payload
    assert (app.data_dir / 'attachments' / att['id'] / 'content').is_file()
    assert app.db.execute('SELECT phase FROM managed_deletions WHERE id=?', (s1['id'],)).fetchone()[0] == 'done'
    assert app.db.execute('SELECT phase FROM managed_deletions WHERE id=?', (s3['id'],)).fetchone()[0] == 'done'
    assert not app.pending_deletion_cleanups()

    # Restart recovery must stay completely healthy with marked_references intact.
    await app.close()
    restored = AppService(app.data_dir, Runtime(), workspace=tmp_path)
    try:
        assert restored.db.execute('SELECT 1 FROM state_resources WHERE id=?', (rid,)).fetchone() is not None
        assert read_resource(restored.db, rid) == payload
        assert restored.db.execute('SELECT 1 FROM state_resources WHERE id=?', (container_rid,)).fetchone() is not None
        assert restored.db.execute('SELECT 1 FROM state_resources WHERE id=?', (nested_rid,)).fetchone() is not None
        assert (restored.data_dir / 'attachments' / att['id'] / 'content').is_file()
        assert restored.db.execute('SELECT phase FROM managed_deletions WHERE id=?', (s1['id'],)).fetchone()[0] == 'done'
        assert restored.db.execute('SELECT phase FROM managed_deletions WHERE id=?', (s3['id'],)).fetchone()[0] == 'done'
        assert not restored.pending_deletion_cleanups()
        assert marked_references(restored.db, restored._state) is not None
    finally:
        await restored.close()


async def test_restart_recovery_preserves_resource_readopted_after_confirmation(app, tmp_path, monkeypatch):
    """P0 regression: if a surviving chat re-adopts a hash after confirmation and before
    restart recovery runs, recover() must NOT delete its state_resources row or file."""
    from amplifier_web import managed_deletion
    from amplifier_web.resource_files import marked_references, put as put_res
    from amplifier_web.state_storage import resource as read_resource

    s1 = await create(app, 'Deleted chat')
    s2 = await create(app, 'Surviving chat')
    payload = {'kind': 're-adopted-after-confirm', 'body': 'survives-restart-' + ('x' * 512)}
    ref = put_res(app.db, payload)
    rid = ref['$resource']
    app._state['canvasArtifacts'].append({'id': 'art-s1', 'sessionId': s1['id'], 'body': ref})
    app._save_full(reason='seed s1 artifact before delete')

    # Fail background purge so the confirmed tombstone stays pending until restart.
    monkeypatch.setattr(managed_deletion, '_purge', lambda *_args, **_kwargs: (_ for _ in ()).throw(OSError('simulated crash before purge')))
    res = await command(app, 'web', 'session.delete', {'id': s1['id']})
    assert res['result']['deleted'] is True
    await managed_deletion.wait_pending_purges(app)
    assert app.db.execute("SELECT phase FROM managed_deletions WHERE id=?", (s1['id'],)).fetchone()[0] == 'confirmed'

    # Surviving chat s2 re-adopts the exact same content-addressed hash before restart.
    same_ref = put_res(app.db, payload)
    assert same_ref['$resource'] == rid
    app._state['canvasArtifacts'].append({'id': 'art-s2', 'sessionId': s2['id'], 'body': same_ref})
    app._save_full(reason='s2 re-adopted hash after s1 confirmation')
    assert app.db.execute('SELECT 1 FROM state_resources WHERE id=?', (rid,)).fetchone() is not None

    await app.close()
    # Restore without monkeypatch: recover() must preserve s2's re-adopted resource & file.
    monkeypatch.undo()
    restored = AppService(app.data_dir, Runtime(), workspace=tmp_path)
    try:
        assert restored.db.execute("SELECT phase FROM managed_deletions WHERE id=?", (s1['id'],)).fetchone()[0] == 'done'
        assert restored.db.execute('SELECT 1 FROM state_resources WHERE id=?', (rid,)).fetchone() is not None
        assert read_resource(restored.db, rid) == payload
        assert (restored.data_dir / 'artifacts' / f'{rid}.json').is_file()
        assert marked_references(restored.db, restored._state) is not None
    finally:
        await restored.close()


async def test_cancellation_during_reconcile_and_purge_drains_worker_threads_on_close(app, monkeypatch):
    """Cancellation during either reconcile or purge must keep locks held and drain worker threads on close()."""
    from amplifier_web import managed_deletion
    import threading

    s1 = await create(app, 'Cancel reconcile')
    entered = threading.Event()
    release = threading.Event()
    finished = threading.Event()
    orig_worker = managed_deletion._reconcile_resources_worker

    def slow_reconcile(*args, **kwargs):
        entered.set()
        release.wait(timeout=5.0)
        try:
            return orig_worker(*args, **kwargs)
        finally:
            finished.set()

    monkeypatch.setattr(managed_deletion, '_reconcile_resources_worker', slow_reconcile)
    res = await command(app, 'web', 'session.delete', {'id': s1['id']})
    assert res['result']['deleted'] is True
    assert await asyncio.to_thread(entered.wait, 5.0)

    # Cancel the outer purge task while the reconcile thread is blocked.
    task = app.deletion_purge_tasks[s1['id']]
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)
    assert not finished.is_set()
    assert managed_deletion.has_pending_purges(app) is True

    # wait_pending_purges / close must wait until the underlying worker thread finishes!
    wait_task = asyncio.create_task(managed_deletion.wait_pending_purges(app))
    await asyncio.sleep(0.05)
    assert not wait_task.done()
    release.set()
    await wait_task
    assert finished.is_set()
    assert managed_deletion.has_pending_purges(app) is False


async def test_reconcile_resources_waits_for_concurrent_app_lock_holder(app):
    """_reconcile_resources must never infer lock ownership from app.lock.locked()."""
    from amplifier_web import managed_deletion

    entered_after_unlock = False

    async with app.lock:
        task = asyncio.create_task(managed_deletion._reconcile_resources(app))
        await asyncio.sleep(0.05)
        assert not task.done(), '_reconcile_resources must wait for app.lock instead of running concurrently'
        entered_after_unlock = True

    await task
    assert entered_after_unlock is True


async def test_delete_with_unshared_attachment_succeeds_and_completes_purge_under_concurrent_committer(app, monkeypatch):
    """Liveness + safety regression (Fable B1/B2/R3 + Astra R6):
    1) Deterministically hitting attempt 2 with a real app._publish_changes(sessions=(other,))
       (including a newly inserted state_resources row in the final gap) still succeeds without
       409 and completes background purge cleanly on disk.
    2) Deterministically adopting a durable output_records root referencing an existing
       attachment-bearing resource in the final gap preserves BOTH resource and attachment.
    3) An unreadable newly inserted state_resources body in the final gap fails closed (409)."""
    from amplifier_web import managed_deletion
    from amplifier_web.attachments import save as save_att
    from amplifier_web.resource_files import put as put_res
    import base64

    victim = await create(app, 'Chat with upload')
    other = await create(app, 'Active streaming chat')
    att = save_att(app.data_dir, 'report.txt', base64.b64encode(b'unshared upload content').decode())
    victim['messages'].append({'id': 'm-att-1', 'role': 'user', 'text': 'attached', 'attachments': [att]})
    app._save_full(reason='seed victim attachment')
    att_file = app.data_dir / 'attachments' / att['id'] / 'content'
    assert att_file.is_file()

    # Part 1: Real app._publish_changes(sessions=(other,)) + new state_resources row in EVERY gap,
    # including the final gap right before attempt 2.
    reverify_calls = {'count': 0}
    orig_reviewed = managed_deletion.reviewed_plan
    orig_reverify = managed_deletion._reverify_adoption_off_lock
    orig_to_thread = managed_deletion.asyncio.to_thread

    async def reviewed_with_other_publish(*args, **kwargs):
        result = await orig_reviewed(*args, **kwargs)
        async with app.lock:
            other['title'] = 'Active streaming chat tick-0'
            other['messages'].append({'id': 'm-stream-0', 'role': 'assistant', 'text': 'chunk ' * 120})
            app._publish_changes(sessions=(other['id'],))
        return result

    async def to_thread_with_other_publish(fn, *args, **kwargs):
        res = await orig_to_thread(fn, *args, **kwargs)
        if fn is orig_reverify or fn is managed_deletion._reverify_adoption_off_lock:
            reverify_calls['count'] += 1
            async with app.lock:
                other['title'] = f"Active streaming chat tick-{reverify_calls['count']}"
                new_ref = put_res(app.db, {'streamChunk': reverify_calls['count'], 'pad': 'y' * 256})
                other['messages'].append({'id': f"m-stream-{reverify_calls['count']}", 'role': 'assistant', 'body': new_ref, 'text': 'streaming'})
                app._publish_changes(sessions=(other['id'],))
        return res

    monkeypatch.setattr(managed_deletion, 'reviewed_plan', reviewed_with_other_publish)
    monkeypatch.setattr(managed_deletion.asyncio, 'to_thread', to_thread_with_other_publish)

    res = await command(app, 'web', 'session.delete', {'id': victim['id']})
    assert res['accepted'] is True
    assert res['result'] == {'id': victim['id'], 'deleted': True, 'cleanupPending': False}
    assert reverify_calls['count'] == 2, 'must deterministically reach attempt-2 incremental check'
    await managed_deletion.wait_pending_purges(app)
    assert app.db.execute("SELECT phase FROM managed_deletions WHERE id=?", (victim['id'],)).fetchone()[0] == 'done'
    assert not att_file.exists(), 'unshared attachment must be purged on disk even with real concurrent publish in final gap'
    assert not app.pending_deletion_cleanups()

    # Part 2: Durable root adoption in output_records referencing an EXISTING resource containing
    # an attachment in the final gap must preserve BOTH the container resource and the attachment.
    victim2 = await create(app, 'Chat with shared durable attachment')
    att2 = save_att(app.data_dir, 'shared.txt', base64.b64encode(b'shared durable upload').decode())
    container_ref = put_res(app.db, {'attachments': [att2]})
    victim2['messages'].append({'id': 'm-att-2', 'role': 'user', 'text': 'container', 'body': container_ref, 'attachments': [att2]})
    app._save_full(reason='seed victim2 attachment and container resource')
    att2_file = app.data_dir / 'attachments' / att2['id'] / 'content'
    assert att2_file.is_file()

    part2_calls = {'count': 0}

    async def to_thread_with_durable_adoption(fn, *args, **kwargs):
        res = await orig_to_thread(fn, *args, **kwargs)
        if fn is orig_reverify or fn is managed_deletion._reverify_adoption_off_lock:
            part2_calls['count'] += 1
            async with app.lock:
                if part2_calls['count'] == 1:
                    other['title'] = 'part2 tick-1'
                    app._publish_changes(sessions=(other['id'],))
                else:
                    app.db.execute(
                        "INSERT OR REPLACE INTO output_records (id, value) VALUES (?, ?)",
                        ('out-adopted-existing-res', json.dumps({'id': 'out-adopted-existing-res', 'sessionId': other['id'], 'body': container_ref})),
                    )
                    app.db.commit()
        return res

    monkeypatch.setattr(managed_deletion.asyncio, 'to_thread', to_thread_with_durable_adoption)
    res2 = await command(app, 'web', 'session.delete', {'id': victim2['id']})
    assert res2['accepted'] is True
    assert part2_calls['count'] == 2
    await managed_deletion.wait_pending_purges(app)
    assert att2_file.is_file(), 'durable-root adoption in final gap must preserve the shared attachment on disk'
    assert (app.data_dir / 'artifacts' / f"{container_ref['$resource']}.json").is_file()

    # Part 3: Unreadable newly inserted state_resources row in the final gap must fail closed (409).
    victim3 = await create(app, 'Chat with unreadable concurrent resource')
    att3 = save_att(app.data_dir, 'unreadable-guard.txt', base64.b64encode(b'keep safe').decode())
    victim3['messages'].append({'id': 'm-att-3', 'role': 'user', 'text': 'safe', 'attachments': [att3]})
    app._save_full(reason='seed victim3 attachment')
    att3_file = app.data_dir / 'attachments' / att3['id'] / 'content'
    part3_calls = {'count': 0}

    async def to_thread_with_unreadable_res(fn, *args, **kwargs):
        res = await orig_to_thread(fn, *args, **kwargs)
        if fn is orig_reverify or fn is managed_deletion._reverify_adoption_off_lock:
            part3_calls['count'] += 1
            async with app.lock:
                if part3_calls['count'] == 1:
                    other['title'] = 'part3 tick-1'
                    app._publish_changes(sessions=(other['id'],))
                else:
                    bad_ref = put_res(app.db, {'corrupt': 'will-be-missing'})
                    app.db.commit()
                    # Remove its backing file so _scan_resource_body_for_ids cannot read it.
                    (app.data_dir / 'artifacts' / f"{bad_ref['$resource']}.json").unlink(missing_ok=True)
        return res

    monkeypatch.setattr(managed_deletion.asyncio, 'to_thread', to_thread_with_unreadable_res)
    from amplifier_web.errors import AppError
    with pytest.raises(AppError, match='Concurrent activity changed referenced attachments'):
        await command(app, 'web', 'session.delete', {'id': victim3['id']})
    assert part3_calls['count'] == 2
    assert att3_file.is_file(), 'unreadable new resource body in final gap must fail closed and preserve attachment'

    # Part 4: Transitive durable adoption (output_records -> outer_ref -> inner_ref -> att4)
    # in the final gap must traverse the full closure and preserve att4.
    victim4 = await create(app, 'Chat with nested durable adoption')
    att4 = save_att(app.data_dir, 'nested-durable.txt', base64.b64encode(b'nested durable upload').decode())
    inner_ref = put_res(app.db, {'attachments': [att4]})
    outer_ref = put_res(app.db, {'nestedContainer': inner_ref})
    victim4['messages'].append({'id': 'm-att-4', 'role': 'user', 'text': 'nested', 'body': outer_ref, 'attachments': [att4]})
    app._save_full(reason='seed victim4 nested container')
    att4_file = app.data_dir / 'attachments' / att4['id'] / 'content'
    part4_calls = {'count': 0}

    async def to_thread_with_nested_durable_adoption(fn, *args, **kwargs):
        res = await orig_to_thread(fn, *args, **kwargs)
        if fn is orig_reverify or fn is managed_deletion._reverify_adoption_off_lock:
            part4_calls['count'] += 1
            async with app.lock:
                if part4_calls['count'] == 1:
                    other['title'] = 'part4 tick-1'
                    app._publish_changes(sessions=(other['id'],))
                else:
                    app.db.execute(
                        "INSERT OR REPLACE INTO output_records (id, value) VALUES (?, ?)",
                        ('out-nested-chain', json.dumps({'id': 'out-nested-chain', 'sessionId': other['id'], 'body': outer_ref})),
                    )
                    app.db.commit()
        return res

    monkeypatch.setattr(managed_deletion.asyncio, 'to_thread', to_thread_with_nested_durable_adoption)
    res4 = await command(app, 'web', 'session.delete', {'id': victim4['id']})
    assert res4['accepted'] is True
    assert part4_calls['count'] == 2
    await managed_deletion.wait_pending_purges(app)
    assert att4_file.is_file(), 'transitive outer->inner->attachment adoption in final gap must preserve attachment'

    # Part 5: New resource body referencing victim's existing attachment-bearing container in final gap
    # must traverse from the new resource into the victim container and preserve att5.
    victim5 = await create(app, 'Chat with new-res-to-container adoption')
    att5 = save_att(app.data_dir, 'new-res-container.txt', base64.b64encode(b'new res container upload').decode())
    c5_ref = put_res(app.db, {'attachments': [att5]})
    victim5['messages'].append({'id': 'm-att-5', 'role': 'user', 'text': 'c5', 'body': c5_ref, 'attachments': [att5]})
    app._save_full(reason='seed victim5 container')
    att5_file = app.data_dir / 'attachments' / att5['id'] / 'content'
    part5_calls = {'count': 0}

    async def to_thread_with_new_res_to_container(fn, *args, **kwargs):
        res = await orig_to_thread(fn, *args, **kwargs)
        if fn is orig_reverify or fn is managed_deletion._reverify_adoption_off_lock:
            part5_calls['count'] += 1
            async with app.lock:
                if part5_calls['count'] == 1:
                    other['title'] = 'part5 tick-1'
                    app._publish_changes(sessions=(other['id'],))
                else:
                    wrapper_ref = put_res(app.db, {'adoptedFromOther': c5_ref})
                    other['messages'].append({'id': 'm-adopted-c5', 'role': 'assistant', 'body': wrapper_ref, 'text': 'wrapped'})
                    app._publish_changes(sessions=(other['id'],))
        return res

    monkeypatch.setattr(managed_deletion.asyncio, 'to_thread', to_thread_with_new_res_to_container)
    res5 = await command(app, 'web', 'session.delete', {'id': victim5['id']})
    assert res5['accepted'] is True
    assert part5_calls['count'] == 2
    await managed_deletion.wait_pending_purges(app)
    assert att5_file.is_file(), 'new resource -> victim container -> attachment in final gap must preserve attachment'





