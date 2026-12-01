"""Task-owned native migration keeps original data and fences newer intent."""
from contextlib import closing, nullcontext
from copy import deepcopy
from dataclasses import replace
import hashlib
import json
import os
import sqlite3
import subprocess
from types import SimpleNamespace
from pathlib import Path
from xml.etree import ElementTree as ET

import pytest

from amplifier_web import windows_consumer_adoption as adoption
from amplifier_web import windows_consumer_paths as locations, windows_consumer_payload as payload
from amplifier_web import windows_service as service, application_generations as generations
from amplifier_web import app_worker_qualification, consumer_updates, reset, deployment, tls
from tests.test_windows_consumer_upgrade import old_installation, unchanged
from tests.test_windows_packaged_host import payload as make_payload


@pytest.fixture
def retained_session(tmp_path, monkeypatch):
    from amplifier_foundation.session import SharedSessionStore
    if os.name == 'nt':
        from tests.fixtures.manual_app_handoff_native import token_user_default_owner
        owner = token_user_default_owner()
    else:
        owner = nullcontext()
    with owner:
        base = tmp_path.resolve() / 'retained-session'
        base.mkdir(mode=0o700)
        paths = {name: base / name for name in ('shared', 'ownership', 'workspace')}
        for path in paths.values():
            path.mkdir(mode=0o700)
        monkeypatch.setenv('AMPLIFIER_HOME', str(paths['shared']))
        original = SharedSessionStore(paths['workspace'], 'original-native-session', root=paths['ownership'])
        row = {'id': 'unified-session', 'workspace': str(paths['workspace']),
               'runtimeSessionId': original.session_id, 'nativeIdentity': 'different-display-id'}
        paths['workspace'].rmdir()
        monkeypatch.setenv('AMPLIFIER_HOME', str(base / 'setup-shared'))
        yield SimpleNamespace(paths=paths, row=row, original=original, ambient=os.environ['AMPLIFIER_HOME'])


@pytest.mark.parametrize('ambient_present', [True, False])
def test_retired_workspace_keeps_original_lease_and_native_home(retained_session, monkeypatch, ambient_present):
    from amplifier_web.consumer_adoption import _retained_store
    t = retained_session
    if not ambient_present:
        monkeypatch.delenv('AMPLIFIER_HOME')
    store = _retained_store(t.row, t.paths)
    assert store.identity() == t.original.identity()
    assert store.checkpoint_path == t.original.checkpoint_path
    assert store.transfer_fence_path == t.original.transfer_fence_path
    assert store.transfer_fence_path.is_relative_to(t.paths['shared'])
    assert os.environ.get('AMPLIFIER_HOME') == (t.ambient if ambient_present else None)
    held = store.acquire(app='test-retained-migration')
    try:
        held.check()
        assert not t.paths['workspace'].exists()
        assert not Path(t.ambient).exists()
    finally:
        held.release()


def test_retired_workspace_still_refuses_the_original_live_lease(retained_session):
    from amplifier_foundation.session import SessionBusyError
    from amplifier_web.consumer_adoption import _retained_store
    t = retained_session
    original = t.original.acquire(app='test-original-owner')
    try:
        with pytest.raises(SessionBusyError):
            _retained_store(t.row, t.paths).acquire(app='test-retained-migration')
    finally:
        original.release()
    assert os.environ['AMPLIFIER_HOME'] == t.ambient
    assert not t.paths['workspace'].exists()


def test_retired_workspace_still_refuses_original_native_transfer_fence(retained_session):
    from amplifier_foundation.session import SessionTransferFencedError
    from amplifier_web.consumer_adoption import _retained_store
    t = retained_session
    marker = t.original.transfer_fence_path
    value = {'version': 1, 'session_id': t.original.session_id, 'transfer_id': 'original-transfer',
             'destination_host': 'other-host', 'role': 'source', 'phase': 'staged'}
    raw = json.dumps(value).encode()
    # This is an owned fixture representing an already-retained marker, not a
    # request for the Windows runtime to author a cross-host transfer.
    if os.name == 'nt':
        from amplifier_web.windows_files import directory
        with directory(marker.parent, owned_root=t.paths['shared'], create=True) as folder:
            folder.publish_private(marker.name, raw)
    else:
        marker.parent.mkdir(parents=True, mode=0o700)
        marker.write_bytes(raw)
        marker.chmod(0o600)
    with pytest.raises(SessionTransferFencedError):
        _retained_store(t.row, t.paths).acquire(app='test-retained-migration')
    assert marker.read_bytes() == raw
    assert os.environ['AMPLIFIER_HOME'] == t.ambient
    assert not Path(t.ambient).exists() and not t.paths['workspace'].exists()


@pytest.mark.parametrize('invalid', ['relative', 'traversal', 'file'])
def test_retained_address_refusal_restores_setup_environment(retained_session, invalid):
    from amplifier_web.consumer_adoption import _retained_store
    t = retained_session
    if invalid == 'file':
        t.paths['workspace'].write_text('not a workspace')
        workspace = str(t.paths['workspace'])
    else:
        workspace = 'relative-workspace' if invalid == 'relative' else str(t.paths['workspace'] / '..' / 'other')
    with pytest.raises(ValueError):
        _retained_store({**t.row, 'workspace': workspace}, t.paths)
    assert os.environ['AMPLIFIER_HOME'] == t.ambient
    assert not Path(t.ambient).exists()


@pytest.fixture
def native_database_home(tmp_path):
    if os.name != 'nt':
        pytest.skip('Real Windows SQLite sharing and private-file authority')
    from amplifier_web.windows_files import directory
    from tests.fixtures.manual_app_handoff_native import token_user_default_owner
    # Hosted administrators otherwise create SQLite files owned by the group.
    # Use the person's ordinary TokenUser ownership for these new fixtures only.
    with token_user_default_owner():
        home = tmp_path.resolve() / 'owned-data'
        with directory(home, owned_root=home, create=True):
            pass
        yield home


def test_native_live_database_snapshot_reads_without_stopping_writer(native_database_home):
    """Actual writable WAL handles must coexist with the migration read.

    SQLite owns transaction consistency; file pins own identity, not a promise
    that a running host has stopped writing. The old private byte reader fails
    at _Database construction with WinError 32 while this writer is still open.
    """
    home = native_database_home
    database = home / 'app.sqlite3'
    with closing(sqlite3.connect(database, isolation_level=None)) as writer:
        assert writer.execute('PRAGMA journal_mode=WAL').fetchone() == ('wal',)
        writer.execute('CREATE TABLE saved_intent (id INTEGER PRIMARY KEY, revision INTEGER)')
        writer.execute('INSERT INTO saved_intent VALUES (1, 7)')
        assert all((home / name).is_file() for name in ('app.sqlite3', 'app.sqlite3-wal', 'app.sqlite3-shm'))
        with closing(adoption._Database(home)) as reader:
            assert reader.execute('SELECT revision FROM saved_intent').fetchone() == (7,)
            writer.execute('UPDATE saved_intent SET revision=8 WHERE id=1')
            assert writer.execute('SELECT revision FROM saved_intent').fetchone() == (8,)
            assert reader.execute('SELECT revision FROM saved_intent').fetchone() == (7,)
            with pytest.raises(sqlite3.OperationalError, match='readonly'):
                reader.execute('UPDATE saved_intent SET revision=9 WHERE id=1')
        with closing(adoption._Database(home)) as later:
            assert later.execute('SELECT revision FROM saved_intent').fetchone() == (8,)


def test_native_database_pins_prevent_replacement_and_release_after_close(native_database_home):
    home = native_database_home
    database = home / 'app.sqlite3'
    writer = sqlite3.connect(database, isolation_level=None)
    try:
        writer.execute('PRAGMA journal_mode=WAL')
        writer.execute('CREATE TABLE saved_intent (revision INTEGER)')
        writer.execute('INSERT INTO saved_intent VALUES (7)')
        reader = adoption._Database(home)
        try:
            assert reader.execute('SELECT revision FROM saved_intent').fetchone() == (7,)
            writer.close()  # Only the migration reader remains open below.
            writer = None
            for name in ('app.sqlite3', 'app.sqlite3-wal', 'app.sqlite3-shm'):
                path = home / name
                assert path.is_file(), name
                replacement = home / (name + '.replacement')
                replacement.write_bytes(b'not this database')
                for mutate in (lambda: path.rename(home / (name + '.moved')),
                               path.unlink, lambda: os.replace(replacement, path)):
                    with pytest.raises(OSError) as refused:
                        mutate()
                    assert refused.value.winerror in {5, 32}
                assert path.is_file() and not (home / (name + '.moved')).exists()
                assert replacement.read_bytes() == b'not this database'
                replacement.unlink()
            assert reader.execute('SELECT revision FROM saved_intent').fetchone() == (7,)
        finally:
            reader.close()
        for name in ('app.sqlite3', 'app.sqlite3-wal', 'app.sqlite3-shm'):
            path = home / name
            if path.exists():
                moved = home / (name + '.moved')
                path.rename(moved)
                moved.rename(path)
        with closing(sqlite3.connect(database)) as after:
            assert after.execute('SELECT revision FROM saved_intent').fetchone() == (7,)
    finally:
        if writer is not None:
            writer.close()


@pytest.mark.parametrize('unsafe', ['missing', 'directory', 'hardlink', 'public-read'])
def test_native_database_refuses_unsafe_named_file_without_mutation(native_database_home, unsafe):
    home = native_database_home
    path = home / 'app.sqlite3'
    if unsafe == 'missing':
        with pytest.raises(FileNotFoundError):
            adoption._Database(home)
        assert not path.exists()
        return
    if unsafe == 'directory':
        path.mkdir()
        with pytest.raises((OSError, ValueError)):
            adoption._Database(home)
        assert path.is_dir() and list(path.iterdir()) == []
        return
    with closing(sqlite3.connect(path)) as writer:
        writer.execute('CREATE TABLE saved_intent (revision INTEGER)')
        writer.execute('INSERT INTO saved_intent VALUES (7)')
        writer.commit()
    before = path.read_bytes()
    if unsafe == 'hardlink':
        os.link(path, home / 'alias.sqlite3')
    else:
        result = subprocess.run(['icacls', str(path), '/grant', '*S-1-1-0:R'],
                                capture_output=True, timeout=10)
        assert result.returncode == 0, result.stderr.decode(errors='replace')
    with pytest.raises(PermissionError):
        adoption._Database(home)
    assert path.read_bytes() == before
    assert not (home / 'app.sqlite3-wal').exists() and not (home / 'app.sqlite3-shm').exists()


def test_native_database_refuses_junction_home(native_database_home):
    home = native_database_home
    path = home / 'app.sqlite3'
    with closing(sqlite3.connect(path)) as writer:
        writer.execute('CREATE TABLE saved_intent (revision INTEGER)')
    before = path.read_bytes()
    alias = home.parent / 'redirected-data'
    result = subprocess.run(['cmd', '/d', '/c', 'mklink', '/J', str(alias), str(home)],
                            capture_output=True, timeout=10)
    assert result.returncode == 0, result.stderr.decode(errors='replace')
    try:
        with pytest.raises((OSError, ValueError)):
            adoption._Database(alias)
        assert path.read_bytes() == before
    finally:
        alias.rmdir()  # Remove this test's junction only, never its target.


def test_native_database_connection_failure_releases_named_file_pins(native_database_home, monkeypatch):
    home = native_database_home
    path = home / 'app.sqlite3'
    with closing(sqlite3.connect(path)) as writer:
        writer.execute('CREATE TABLE saved_intent (revision INTEGER)')
    before = path.read_bytes()
    def fail(*args, **kwargs):
        raise sqlite3.OperationalError('injected read-only connection failure')
    monkeypatch.setattr(adoption.sqlite3, 'connect', fail)
    with pytest.raises(sqlite3.OperationalError, match='injected'):
        adoption._Database(home)
    moved = home / 'released.sqlite3'
    path.rename(moved)
    assert moved.read_bytes() == before
    assert not path.exists()


@pytest.fixture
async def staged(old_installation, monkeypatch):
    t = old_installation
    root = t.root.parent / 'new-program'
    delivery = make_payload(root / 'host', '2.0.0', 'b' * 40)
    for name in ('uv/uv.exe', 'git/cmd/git.exe', 'bin/amplifier-unified.exe'):
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b'MZ immutable helper')
    (root / 'temp').mkdir()
    receipt = {'schema': 2, 'kind': payload.KIND, 'version': '2.0.0', 'revision': 'b' * 40,
               'delivery': delivery, 'launcherSha256': hashlib.sha256((root / 'bin/amplifier-unified.exe').read_bytes()).hexdigest(),
               'uv': str(root / 'uv/uv.exe'), 'git': str(root / 'git/cmd/git.exe')}
    (root / payload.RECEIPT).write_text(json.dumps(receipt))
    monkeypatch.setattr(payload, 'installation', lambda root, receipt=None: (root, payload.read(root, receipt)))
    checked = await consumer_updates.qualify_runtime(payload.runtime(root))
    proof = {'schema': 2, 'receiptDigest': payload._digest(receipt),
             'installation': generations.bootstrap_identity(root / 'host/python'),
             'qualification': {**checked, 'consumerBundle': delivery, 'version': '2.0.0', 'revision': 'b' * 40}}
    (root / payload.QUALIFICATION).write_text(json.dumps(proof))
    state = {'sessions': [], 'stop': 'held', 'queueRevision': 7, 'configurationRevision': 2}
    monkeypatch.setattr(adoption, '_snapshot', lambda home, paths, **kwargs: deepcopy(state))
    monkeypatch.setattr(reset, 'repair_lock', lambda home: nullcontext())
    monkeypatch.setattr(deployment, 'load_server_config', lambda home, **kwargs: {
        'port': 8942, 'public_origins': ['https://localhost:8942'],
        'tls': {'method': 'ca', 'cert': 'config/tls/leaf.crt', 'key': 'config/tls/leaf.key'}})
    monkeypatch.setattr(tls, 'ca_fingerprint', lambda home: 'c' * 64)
    monkeypatch.setattr(tls, 'tls_ready', lambda home, config: True)
    monkeypatch.setattr(app_worker_qualification, 'prepared', lambda home: {'readiness': 'prepared', 'generation': 'old'})
    probes = []
    async def qualify(home, python, folder, selected):
        probes.append((home, python, folder, selected))
        return {'status': 'ready'}
    monkeypatch.setattr(app_worker_qualification, 'qualify', qualify)
    async def observe(root):
        value = payload.record(t.home)
        assert value['root'] == str(root)
        return {'ok': False, 'service': {'registered': True, 'ready': False}, 'network': {'origin': 'https://localhost:8942'}}
    monkeypatch.setattr(payload, 'observe_installed', observe)
    return SimpleNamespace(old=t, root=root, receipt=receipt, state=state, probes=probes)


async def prepare(t):
    discovery = adoption.discover(t.root)
    assert discovery['kind'] == 'script', discovery
    return await adoption.prepare(t.root, discovery['selection'], delivery=t.receipt['delivery'],
        revision=t.receipt['revision'], version=t.receipt['version'], target='windows-x86_64', startup=False)


async def test_external_data_activation_and_rollback_preserve_original(staged):
    t = staged
    result = await prepare(t)
    assert result['status'] == 'prepared' and len(t.probes) == 1
    assert t.old.task == t.old.original_task
    assert not (t.old.home / locations.BINDING).exists()
    active = await adoption.activate(result['operation'])
    assert active['status'] == 'installed' and active['canStart'] is True
    selected = payload.record(t.old.home)
    assert selected['root'] == str(t.root) and selected['home'] == str(t.old.home)
    _, task = service._read(t.old.home)
    assert task.data_dir == t.old.spec.data_dir
    assert task.workspace == t.old.spec.workspace and task.state_home == t.old.spec.state_home
    assert task.launch_roots == t.old.spec.launch_roots and task.registration_id == t.old.spec.registration_id
    assert task.python == str(t.root / 'host/python/pythonw.exe')
    assert payload.bootstrap(task.python, t.old.home) == t.root / 'host/python'
    assert payload.bootstrap_python(t.root / 'host/python', t.old.home) == t.root / 'host/python/python.exe'
    unchanged(t.old)
    await adoption.rollback(result['operation'])
    assert t.old.task == t.old.original_task and not (t.old.home / locations.BINDING).exists()
    unchanged(t.old)


@pytest.mark.parametrize('key,value', [('stop', 'resumed'), ('queueRevision', 8), ('configurationRevision', 3)])
async def test_newer_intent_after_preparation_prevents_cutover(staged, key, value):
    t = staged
    result = await prepare(t)
    t.state[key] = value
    with pytest.raises(ValueError, match='changed'):
        await adoption.activate(result['operation'])
    assert t.old.task == t.old.original_task and not (t.old.home / locations.BINDING).exists()
    unchanged(t.old)


async def test_newer_intent_during_probe_publishes_no_operation(staged, monkeypatch):
    t = staged
    async def changed(*args):
        t.state['queueRevision'] += 1
        return {'status': 'ready'}
    monkeypatch.setattr(app_worker_qualification, 'qualify', changed)
    with pytest.raises(ValueError, match='changed'):
        await prepare(t)
    assert not (t.root / adoption.OPERATION).exists() and t.old.task == t.old.original_task
    unchanged(t.old)


@pytest.mark.parametrize('operation', ['remove', 'create'])
async def test_registration_failure_waits_for_explicit_rollback(staged, operation):
    t = staged
    result = await prepare(t)
    t.old.fault[operation] = True
    with pytest.raises(RuntimeError, match='injected'):
        await adoption.activate(result['operation'])
    calls = list(t.old.calls)
    assert (await adoption.observe(result['operation']))['status'] == 'unknown'
    assert (await adoption.activate(result['operation']))['status'] == 'unknown'
    assert (await adoption.start(result['operation']))['status'] == 'unknown'
    assert t.old.calls == calls
    await adoption.rollback(result['operation'])
    assert t.old.task == t.old.original_task
    assert json.loads((t.root / payload.RECEIPT).read_bytes()) == t.receipt
    assert (await adoption.observe(result['operation']))['status'] == 'waiting'
    unchanged(t.old)


async def test_interrupted_removal_has_explicit_recovery(staged, monkeypatch):
    t = staged
    result = await prepare(t)
    original = adoption._set
    def interrupted(root, name, expected, content):
        if name == locations.BINDING:
            raise KeyboardInterrupt()
        return original(root, name, expected, content)
    monkeypatch.setattr(adoption, '_set', interrupted)
    with pytest.raises(KeyboardInterrupt):
        await adoption.activate(result['operation'])
    assert t.old.task == {'exists': False}
    assert (await adoption.observe(result['operation']))['status'] == 'unknown'
    monkeypatch.setattr(adoption, '_set', original)
    await adoption.rollback(result['operation'])
    assert t.old.task == t.old.original_task
    unchanged(t.old)


async def test_running_task_is_not_adopted(staged):
    t = staged
    t.old.task.update(instances=1, state=4)
    assert adoption.discover(t.root)['kind'] == 'blocked'
    assert not (t.root / adoption.OPERATION).exists() and set(t.old.calls) == {'query'}


def running_original(t, monkeypatch, *, stopped=True, error=None, changed=None):
    from amplifier_web import windows_task_runtime
    t.old.task.update(instances=1, state=4)
    run = {'phase': 'listening', 'pid': 127, 'birth': 123456, 'image': t.old.spec.python}
    monkeypatch.setattr(windows_task_runtime, 'observe', lambda spec: deepcopy(run))
    monkeypatch.setattr(windows_task_runtime, 'read', lambda spec: None)
    calls = []
    def stop(value, spec, *, expected):
        journal = json.loads((t.root / adoption.OPERATION).read_bytes())
        assert journal['phase'] == 'stop-requested' and journal['run'] == run
        assert value['xml'] == t.old.original_task['xml']
        assert spec == t.old.spec and expected == run
        calls.append(journal['id'])
        if stopped:
            t.old.task.update(instances=0, state=3)
        if changed:
            t.state.update(changed)
        if error:
            raise RuntimeError(error)
    monkeypatch.setattr(service, '_stop', stop)
    return calls


async def test_native_install_pauses_exact_run_then_adopts_without_start(staged, monkeypatch):
    t = staged
    calls = running_original(t, monkeypatch)
    flags = []
    def snapshot(home, paths, *, allow_idle_workers=False):
        flags.append((t.old.task['instances'], allow_idle_workers))
        return deepcopy(t.state)
    monkeypatch.setattr(adoption, '_snapshot', snapshot)
    result = await adoption._native_setup(t.root)
    assert result['committed'] and result['status'] == 'installed' and result['canStart']
    assert calls == [result['operation']['id']]
    assert (1, True) in flags and (0, False) in flags and (0, True) not in flags
    assert payload.record(t.old.home)['root'] == str(t.root)
    assert t.old.task['instances'] == 0 and t.old.task['state'] == 3
    unchanged(t.old)


async def test_native_install_keeps_already_stopped_original_stopped(staged, monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail('Already stopped installation must not receive stop or start')
    monkeypatch.setattr(service, '_stop', forbidden)
    monkeypatch.setattr(service, 'command', forbidden)
    result = await adoption._native_setup(staged.root)
    assert result['committed'] and result['status'] == 'installed'
    unchanged(staged.old)


@pytest.mark.parametrize('stopped', [False, True])
async def test_lost_pause_reopens_same_operation_without_replay(staged, monkeypatch, stopped):
    t = staged
    calls = running_original(t, monkeypatch, stopped=stopped, error='lost stop result')
    with pytest.raises(RuntimeError, match='lost stop result'):
        await adoption._native_setup(t.root)
    before = (t.root / adoption.OPERATION).read_bytes()
    journal = json.loads(before)
    assert journal['phase'] == 'stop-unknown'
    discovered = adoption.discover(t.root)
    assert discovered['operation'] == {'id': calls[0], 'root': str(t.root)}
    observed = await adoption._native_setup(t.root, observe_only=True)
    assert observed['status'] == 'unknown' and observed['operation'] == discovered['operation']
    with pytest.raises(ValueError, match='earlier setup operation'):
        await adoption._native_setup(t.root)
    assert len(calls) == 1 and (t.root / adoption.OPERATION).read_bytes() == before
    assert not (t.old.home / locations.BINDING).exists()
    if not stopped:
        with pytest.raises(ValueError, match='Stop Amplifier'):
            await adoption._native_setup(t.root, rollback_only=True)
        assert (t.root / adoption.OPERATION).read_bytes() == before
        t.old.task.update(instances=0, state=3)  # Original normal stop subsequently settles.
    result = await adoption._native_setup(t.root, rollback_only=True)
    assert result['status'] == 'waiting' and result['operation'] == discovered['operation']
    assert not (t.root / adoption.OPERATION).exists()
    assert t.old.task == t.old.original_task and len(calls) == 1
    assert (await adoption._native_setup(t.root))['committed']
    assert len(calls) == 1
    unchanged(t.old)


@pytest.mark.parametrize('changed', [{'stop': 'resumed'}, {'queueRevision': 8}, {'configurationRevision': 3}])
async def test_work_changed_during_normal_stop_refuses_replacement_and_recovery(staged, monkeypatch, changed):
    t = staged
    calls = running_original(t, monkeypatch, changed=changed)
    with pytest.raises(ValueError, match='changed while stopping'):
        await adoption._native_setup(t.root)
    assert json.loads((t.root / adoption.OPERATION).read_bytes())['phase'] == 'stop-unknown'
    with pytest.raises(ValueError, match='changed'):
        await adoption._native_setup(t.root, rollback_only=True)
    assert t.old.task == t.old.original_task and len(calls) == 1
    assert not (t.old.home / locations.BINDING).exists()
    unchanged(t.old)


async def test_busy_original_is_not_stopped_and_has_no_pause_journal(staged, monkeypatch):
    calls = running_original(staged, monkeypatch)
    def busy(*args, **kwargs):
        raise ValueError('Existing work needs to finish')
    monkeypatch.setattr(adoption, '_snapshot', busy)
    with pytest.raises(ValueError, match='work needs to finish'):
        await adoption._native_setup(staged.root)
    assert calls == [] and not (staged.root / adoption.OPERATION).exists()
    assert staged.old.task['instances'] == 1


async def test_pause_journal_must_be_durable_before_normal_stop(staged, monkeypatch):
    calls = running_original(staged, monkeypatch)
    original = adoption._set
    def fail(root, name, expected, content):
        if name == adoption.OPERATION:
            raise OSError('pause record unavailable')
        return original(root, name, expected, content)
    monkeypatch.setattr(adoption, '_set', fail)
    with pytest.raises(OSError, match='pause record unavailable'):
        await adoption._native_setup(staged.root)
    assert calls == [] and not (staged.root / adoption.OPERATION).exists()
    assert staged.old.task['instances'] == 1


async def test_pause_record_changed_after_stop_prevents_preparation(staged, monkeypatch):
    t = staged
    calls = running_original(t, monkeypatch)
    selected, paused = await adoption._pause_for_setup(t.root)
    journal = json.loads(paused)
    journal['phase'] = 'stop-unknown'
    (t.root / adoption.OPERATION).write_text(json.dumps(journal))
    with pytest.raises(ValueError, match='existing operation'):
        await adoption.prepare(t.root, selected, delivery=t.receipt['delivery'],
            revision=t.receipt['revision'], version=t.receipt['version'], target='windows-x86_64', _paused=paused)
    assert len(calls) == 1 and t.old.task == t.old.original_task
    assert not (t.root / locations.IDENTITY).exists()


async def test_native_recovery_cannot_follow_a_different_saved_operation(staged, monkeypatch):
    calls = running_original(staged, monkeypatch, error='lost stop result')
    with pytest.raises(RuntimeError):
        await adoption._native_setup(staged.root)
    result = await adoption._native_setup(staged.root, observe_only=True)
    path = staged.root / adoption.OPERATION
    journal = json.loads(path.read_bytes())
    journal['id'] = 'a' * 32
    path.write_text(json.dumps(journal))
    before = path.read_bytes()
    with pytest.raises(ValueError, match='operation changed'):
        await adoption._native_setup(staged.root, rollback_only=True, operation_id=result['operation']['id'])
    assert path.read_bytes() == before and len(calls) == 1


@pytest.mark.parametrize('origin', ['https://127.0.0.1:8942', 'https://arcade:8942'])
async def test_saved_secure_address_is_preserved(staged, monkeypatch, origin):
    monkeypatch.setattr(deployment, 'load_server_config', lambda home, **kwargs: {
        'port': 8942, 'public_origins': [origin],
        'tls': {'method': 'ca', 'cert': 'config/tls/leaf.crt', 'key': 'config/tls/leaf.key'}})
    discovery = adoption.discover(staged.root)
    assert discovery['kind'] == 'script'
    assert discovery['selection']['network']['origin'] == origin
    assert discovery['selection']['network']['port'] == 8942


async def test_private_binding_cannot_be_redirected(staged):
    t = staged
    result = await prepare(t)
    await adoption.activate(result['operation'])
    path = t.old.home / locations.BINDING
    value = json.loads(path.read_bytes())
    value['identitySha256'] = '0' * 64
    path.write_text(json.dumps(value))
    with pytest.raises(ValueError, match='another'):
        payload.record(t.old.home)
    unchanged(t.old)


async def test_passive_observation_keeps_service_stopped_and_start_is_not_replayed(staged, monkeypatch):
    t = staged
    selected = adoption.discover(t.root)['selection']
    prepared = await adoption.prepare(t.root, selected, delivery=t.receipt['delivery'],
        revision=t.receipt['revision'], version=t.receipt['version'], target='windows-x86_64')
    calls = []
    def uncertain(name, home):
        calls.append((name, home))
        raise RuntimeError('lost start result')
    monkeypatch.setattr(service, 'command', uncertain)
    active = await adoption.activate(prepared['operation'])
    assert active['status'] == 'installed' and active['canStart']
    assert (await adoption.observe(prepared['operation']))['operation'] == prepared['operation']
    assert calls == []
    result = await adoption.request({'schemaVersion': 1, 'action': 'start', 'operation': prepared['operation']})
    assert result['status'] == 'unknown' and result['operation'] == prepared['operation']
    assert len(calls) == 1
    assert (await adoption.start(prepared['operation']))['status'] == 'unknown'
    assert (await adoption.activate(prepared['operation']))['status'] == 'unknown'
    assert len(calls) == 1
    unchanged(t.old)


def serialized_scheduler(t, monkeypatch, mode='format', transform=None):
    """Use the real ownership reader with Scheduler's documented XML changes."""
    original = service._scheduler
    returned = []
    if mode == 'defaults':
        monkeypatch.setattr(service, '_lookup', lambda name: (t.old.spec.sid, 1))
    def scheduler(operation, sid, **kwargs):
        value = original(operation, sid, **kwargs)
        if operation == 'create':
            tree = ET.fromstring(value['xml'])
            ET.SubElement(tree.find(service._q('RegistrationInfo')), service._q('Date')).text = '2026-11-30T22:00:00'
            if mode == 'defaults':
                tree.find(f"{service._q('Triggers')}/{service._q('LogonTrigger')}/{service._q('UserId')}").text = 'SYNTHETIC\\Owner'
                omitted = {'Enabled', 'RunLevel', 'StartWhenAvailable', 'WakeToRun', 'RunOnlyIfIdle',
                           'RunOnlyIfNetworkAvailable', 'AllowStartOnDemand', 'Priority', 'Hidden', 'AllowHardTerminate'}
                for parent in tree.iter():
                    for node in list(parent):
                        if node.tag.split('}')[-1] in omitted:
                            parent.remove(node)
            ET.indent(tree)
            xml = ET.tostring(tree, encoding='unicode')
            if transform:
                xml = transform(xml)
            t.old.task['xml'] = xml
            value = dict(t.old.task)
            returned.append(value)
        return value
    monkeypatch.setattr(service, '_scheduler', scheduler)
    return returned


@pytest.mark.parametrize('mode', ['format', 'defaults'])
async def test_registered_and_restored_scheduler_xml_are_validated_and_bound_exactly(staged, monkeypatch, mode):
    t = staged
    returned = serialized_scheduler(t, monkeypatch, mode)
    prepared = await prepare(t)
    active = await adoption.activate(prepared['operation'])
    assert active['status'] == 'installed' and active['canStart']
    _, row, identity, _ = adoption._operation(prepared['operation'])
    assert row['registeredTask'] == returned[0]['xml'] == t.old.task['xml']
    assert row['registeredTask'] != row['newTask']
    assert service.owned_spec(row['registeredTask'], t.old.spec.sid, t.old.home) == service.owned_spec(row['newTask'], t.old.spec.sid, t.old.home)
    await adoption.rollback(prepared['operation'])
    _, row, _, _ = adoption._operation(prepared['operation'])
    assert row['restoredTask'] == returned[1]['xml'] == t.old.task['xml']
    assert row['restoredTask'] != identity['task']
    assert service.owned_spec(row['restoredTask'], t.old.spec.sid, t.old.home) == t.old.spec
    assert row['phase'] == 'rolled-back' and not (t.old.home / locations.BINDING).exists()
    unchanged(t.old)


@pytest.mark.parametrize('change', ['action', 'principal', 'home', 'python', 'registration'])
async def test_registration_of_a_different_definition_is_never_bound_or_rolled_back(staged, monkeypatch, change):
    t = staged
    def changed(xml):
        if change in {'home', 'python', 'registration'}:
            spec = service.owned_spec(xml, t.old.spec.sid, t.old.home)
            field, value = {'home': ('data_dir', str(t.old.root / 'other-home')),
                            'python': ('python', str(t.old.root / 'other-program/pythonw.exe')),
                            'registration': ('registration_id', '2' * 32)}[change]
            return service.task_xml(replace(spec, **{field: value}))
        tree = ET.fromstring(xml)
        path = ('Actions/Exec/Command' if change == 'action' else 'Principals/Principal/UserId')
        tree.find('/'.join(service._q(part) for part in path.split('/'))).text = 'different authority'
        return ET.tostring(tree, encoding='unicode')
    serialized_scheduler(t, monkeypatch, transform=changed)
    prepared = await prepare(t)
    with pytest.raises((ValueError, service.TaskNotConfirmed)):
        await adoption.activate(prepared['operation'])
    row = json.loads((t.root / adoption.OPERATION).read_bytes())
    assert row['registeredTask'] is None and row['phase'] == 'activating'
    effects = [call for call in t.old.calls if call != 'query']
    assert effects == ['remove', 'create']
    assert (await adoption.observe(prepared['operation']))['status'] == 'unknown'
    with pytest.raises((ValueError, service.TaskNotConfirmed)):
        await adoption.rollback(prepared['operation'])
    assert [call for call in t.old.calls if call != 'query'] == effects
    unchanged(t.old)


async def test_later_equivalent_serialization_is_still_a_changed_exact_witness(staged, monkeypatch):
    t = staged
    serialized_scheduler(t, monkeypatch)
    prepared = await prepare(t)
    await adoption.activate(prepared['operation'])
    before = t.old.task['xml']
    t.old.task['xml'] = before.replace('2026-11-30T22:00:00', '2026-11-30T22:01:00')
    assert service.owned_spec(before, t.old.spec.sid, t.old.home) == service.owned_spec(t.old.task['xml'], t.old.spec.sid, t.old.home)
    async def healthy(root):
        return {'ok': True, 'service': {'registered': True}, 'network': {}}
    monkeypatch.setattr(payload, 'observe_installed', healthy)
    calls = []
    monkeypatch.setattr(service, 'command', lambda *args: calls.append(args))
    effects = [call for call in t.old.calls if call != 'query']
    observed = await adoption.observe(prepared['operation'])
    assert observed['status'] == 'unknown' and not observed['canStart'] and not observed['serviceStarted']
    with pytest.raises(ValueError, match='changed'):
        await adoption.start(prepared['operation'])
    with pytest.raises(ValueError, match='Another service'):
        await adoption.rollback(prepared['operation'])
    assert not calls and [call for call in t.old.calls if call != 'query'] == effects
    unchanged(t.old)


@pytest.mark.parametrize('loss', ['exception', 'receipt', 'journal'])
async def test_unconfirmed_registration_never_captures_a_later_task_or_replays(staged, monkeypatch, loss):
    t = staged
    serialized_scheduler(t, monkeypatch)
    scheduler = service._scheduler
    def uncertain(operation, sid, **kwargs):
        value = scheduler(operation, sid, **kwargs)
        if operation == 'create':
            if loss == 'exception':
                raise RuntimeError('lost registration result')
            if loss == 'receipt':
                return {'exists': True}
        return value
    monkeypatch.setattr(service, '_scheduler', uncertain)
    save = adoption._save
    def interrupted(root, row, before, phase, **changes):
        if loss == 'journal' and 'registeredTask' in changes:
            raise KeyboardInterrupt()
        return save(root, row, before, phase, **changes)
    monkeypatch.setattr(adoption, '_save', interrupted)
    prepared = await prepare(t)
    with pytest.raises((RuntimeError, ValueError, KeyboardInterrupt)):
        await adoption.activate(prepared['operation'])
    assert service._read(t.old.home)[1] is not None
    row = json.loads((t.root / adoption.OPERATION).read_bytes())
    assert row['registeredTask'] is None and row['phase'] == 'activating'
    effects = [call for call in t.old.calls if call != 'query']
    assert (await adoption.observe(prepared['operation']))['status'] == 'unknown'
    assert (await adoption.activate(prepared['operation']))['status'] == 'unknown'
    assert (await adoption.start(prepared['operation']))['status'] == 'unknown'
    with pytest.raises(ValueError, match='Another service'):
        await adoption.rollback(prepared['operation'])
    assert [call for call in t.old.calls if call != 'query'] == effects == ['remove', 'create']
    unchanged(t.old)


async def test_interruption_after_durable_registration_allows_exact_explicit_rollback(staged, monkeypatch):
    t = staged
    serialized_scheduler(t, monkeypatch)
    save = adoption._save
    def interrupted(root, row, before, phase, **changes):
        if phase == 'active':
            raise KeyboardInterrupt()
        return save(root, row, before, phase, **changes)
    monkeypatch.setattr(adoption, '_save', interrupted)
    prepared = await prepare(t)
    with pytest.raises(KeyboardInterrupt):
        await adoption.activate(prepared['operation'])
    assert (await adoption.observe(prepared['operation']))['status'] == 'unknown'
    assert json.loads((t.root / adoption.OPERATION).read_bytes())['registeredTask'] == t.old.task['xml']
    await adoption.rollback(prepared['operation'])
    assert service._read(t.old.home)[1] == t.old.spec
    assert (await adoption.observe(prepared['operation']))['status'] == 'waiting'
    unchanged(t.old)


async def test_lost_rollback_registration_keeps_unknown_state_and_original_data(staged, monkeypatch):
    t = staged
    serialized_scheduler(t, monkeypatch)
    prepared = await prepare(t)
    await adoption.activate(prepared['operation'])
    scheduler = service._scheduler
    def uncertain(operation, sid, **kwargs):
        value = scheduler(operation, sid, **kwargs)
        if operation == 'create':
            raise RuntimeError('lost rollback registration result')
        return value
    monkeypatch.setattr(service, '_scheduler', uncertain)
    with pytest.raises(RuntimeError, match='lost rollback'):
        await adoption.rollback(prepared['operation'])
    assert service._read(t.old.home)[1] == t.old.spec
    assert not (t.old.home / locations.BINDING).exists()
    effects = [call for call in t.old.calls if call != 'query']
    assert (await adoption.observe(prepared['operation']))['status'] == 'unknown'
    with pytest.raises(ValueError, match='Another service'):
        await adoption.rollback(prepared['operation'])
    assert [call for call in t.old.calls if call != 'query'] == effects
    unchanged(t.old)
