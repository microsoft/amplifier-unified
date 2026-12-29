"""Application copies are housekeeping; chats and component runtimes are not."""
import asyncio
import hashlib
import json
import os
from pathlib import Path
from types import SimpleNamespace

import pytest
from amplifier_web import application_generations as generations
from amplifier_web import application_retention as applications
from amplifier_web import update_retention as retention
from tests.test_application_generations import qualified


def test_windows_process_observer_keeps_complete_private_observation():
    values = [r'C:\\Program Files\\App\\python.exe', 'python.exe --owned-work']
    assert applications._windows_process_text(json.dumps({'values': values, 'missing': [], 'seen': [42]}),
                                               pids=[42]) == '\n'.join(values)
    assert applications._windows_process_text('{"values":[],"missing":[],"seen":[]}', pids=[]) == ''


@pytest.mark.parametrize('missing', ['missingImage', 'missingCommand'])
def test_windows_process_observer_keeps_incomplete_visibility_closed_with_safe_reason(missing, monkeypatch):
    from contextlib import contextmanager
    from amplifier_web import windows_task_runtime
    @contextmanager
    def denied(pid, **options):
        assert pid == 42 and options == {'query_only': True, 'command_line': True}
        error = PermissionError('private arguments must not surface')
        error.native_operation, error.winerror = 'OpenProcess', 5
        raise error
        yield
    monkeypatch.setattr(windows_task_runtime, 'process', denied)
    value = {'pid': 42, 'name': 'owned.exe',
             'missingImage': False, 'missingCommand': False, missing: True,
             'commandLine': 'private arguments must not surface'}
    with pytest.raises(ValueError, match=f'pid=42 name=owned.exe .*{missing}=True') as error:
        applications._windows_process_text(json.dumps({'values': [], 'missing': [value], 'seen': [42]}), pids=[42])
    assert 'private arguments' not in str(error.value)
    assert 'nativeOperation=OpenProcess winerror=5' in str(error.value)


@pytest.mark.parametrize('value', [
    {'error': 'incomplete', 'pid': 42, 'name': 'bad\nprivate arguments', 'missingImage': True, 'missingCommand': True},
    {'error': 'incomplete', 'pid': True, 'name': 'owned.exe', 'missingImage': True, 'missingCommand': True},
    {'error': 'incomplete', 'pid': 42, 'name': 'owned.exe', 'missingImage': 'true', 'missingCommand': True},
    {'error': 'cim', 'code': 'private arguments'},
    [None],
])
def test_windows_process_observer_does_not_surface_unrecognized_private_errors(value):
    with pytest.raises(ValueError, match='^Process inspection is incomplete$'):
        applications._windows_process_text(json.dumps(value), pids=[42])


@pytest.mark.parametrize('exited', [False, True])
@pytest.mark.parametrize('omitted', [False, True])
def test_windows_process_observer_resolves_cim_gap_with_exact_native_handle(monkeypatch, exited, omitted):
    from contextlib import contextmanager
    from amplifier_web import windows_task_runtime
    calls = []
    @contextmanager
    def observed(pid, **options):
        calls.append((pid, options))
        yield None if exited else {'pid': pid, 'image': 'native-image', 'commandLine': 'native-arguments'}
        calls.append('closed')
    monkeypatch.setattr(windows_task_runtime, 'process', observed)
    value = {'values': ['complete-cim-image', 'complete-cim-arguments'], 'missing': [] if omitted else [
        {'pid': 42, 'name': 'owned.exe', 'missingImage': True, 'missingCommand': True}],
        'seen': [41] if omitted else [41, 42]}
    result = applications._windows_process_text(json.dumps(value), pids=[41, 42])
    assert result.splitlines() == value['values'] + ([] if exited else ['native-image', 'native-arguments'])
    assert calls == [(42, {'query_only': True, 'command_line': True}), 'closed']


@pytest.mark.parametrize('change', [
    {'pid': True}, {'pid': 0}, {'name': 'private\ncontents'}, {'missingImage': 'true'},
    {'missingImage': False, 'missingCommand': False},
])
def test_windows_process_observer_rejects_malformed_gap_before_native_read(monkeypatch, change):
    from amplifier_web import windows_task_runtime
    monkeypatch.setattr(windows_task_runtime, 'process', lambda *a, **k: pytest.fail('Invalid query'))
    row = {'pid': 42, 'name': 'owned.exe', 'missingImage': True, 'missingCommand': True, **change}
    with pytest.raises(ValueError, match='^Process inspection is incomplete$'):
        applications._windows_process_text(json.dumps({'values': [], 'missing': [row], 'seen': [42]}), pids=[42])


def test_windows_process_observer_reports_only_numeric_cim_failure():
    with pytest.raises(ValueError, match='^Windows CIM process inspection failed: code=-2146233087$'):
        applications._windows_process_text('{"error":"cim","code":-2146233087,"message":"private"}', pids=[42])


def test_windows_process_observer_preserves_tokens_after_embedded_nul_in_native_command_line(monkeypatch):
    from unittest.mock import Mock
    from amplifier_web import windows_task_runtime as runtime

    class NativeString(runtime.C.Structure):
        _fields_ = [('length', runtime.C.c_uint16), ('maximum', runtime.C.c_uint16),
                    ('buffer', runtime.C.c_void_p)]

    commands = {
        91: '"C:\\Windows\\System32\\rdpinput.EXE" \x00pid:4784 \x00handle:652',
        92: 'python.exe\x00C:\\Users\\Owner\\AppData\\Local\\Amplifier\\gen-1\\python.exe',
    }
    images = {91: r'C:\Windows\System32\rdpinput.exe', 92: r'C:\Windows\System32\helper.exe'}
    handles = {5568: 91, 5569: 92}

    def open_process(access, inherit, pid):
        assert access == 0x1000 and inherit is False
        return handles[pid]

    def get_times(handle, created, *_rest):
        created._obj.dwLowDateTime, created._obj.dwHighDateTime = 10, 20
        return 1

    def query_image(handle, flags, buf, size):
        text = images[handle]
        buf.value = text
        size._obj.value = len(text)
        return 1

    def query_info(handle, kind, buffer, capacity, returned):
        assert kind == 60
        encoded = commands[handle].encode('utf-16-le')
        needed = runtime.C.sizeof(NativeString) + len(encoded) + 2
        if not capacity:
            returned._obj.value = needed
            return 0xc0000004
        val = NativeString.from_buffer(buffer)
        val.length, val.maximum = len(encoded), len(encoded) + 2
        val.buffer = runtime.C.addressof(buffer) + runtime.C.sizeof(NativeString)
        runtime.C.memmove(val.buffer, encoded, len(encoded))
        returned._obj.value = needed
        return 0

    kernel = SimpleNamespace(
        OpenProcess=Mock(side_effect=open_process),
        CloseHandle=Mock(return_value=1),
        GetProcessTimes=Mock(side_effect=get_times),
        QueryFullProcessImageNameW=Mock(side_effect=query_image),
        WaitForSingleObject=Mock(),
    )
    ntdll = SimpleNamespace(NtQueryInformationProcess=Mock(side_effect=query_info))
    monkeypatch.setattr(runtime.os, 'name', 'nt')
    monkeypatch.setattr(runtime.C, 'WinDLL', lambda name, **k: kernel if name == 'kernel32' else ntdll, raising=False)

    payload = {
        'values': [],
        'seen': [5568, 5569],
        'missing': [
            {'pid': 5568, 'name': 'rdpinput.exe', 'missingImage': True, 'missingCommand': True},
            {'pid': 5569, 'name': 'helper.exe', 'missingImage': True, 'missingCommand': True},
        ],
    }
    observed = applications._windows_process_text(json.dumps(payload), pids=[5568, 5569])
    assert r'C:\Windows\System32\rdpinput.exe' in observed
    assert 'pid:4784' in observed and 'handle:652' in observed
    assert r'C:\Users\Owner\AppData\Local\Amplifier\gen-1\python.exe' in observed
    assert '\x00' not in observed


@pytest.mark.parametrize('op,err_attr,err_val', [
    ('QueryFullProcessImageNameW', 'winerror', 31),
    ('GetProcessTimes', 'winerror', 31),
    ('NtQueryInformationProcess', 'native_status', 0xC000010A),
    ('NtQueryInformationProcess', 'native_status', -1073741558),
])
@pytest.mark.parametrize('outcome', ['exited', 'recycled-live', 'still-denied'])
def test_windows_process_observer_escalates_to_synchronized_exit_proof_on_terminating_race(
        monkeypatch, op, err_attr, err_val, outcome):
    from contextlib import contextmanager
    from amplifier_web import windows_task_runtime

    calls = []

    @contextmanager
    def observed(pid, **options):
        calls.append((pid, options))
        if options['query_only']:
            error = OSError('transient terminating process')
            error.native_operation = op
            setattr(error, err_attr, err_val)
            raise error
        if outcome == 'exited':
            yield None
        elif outcome == 'recycled-live':
            yield {'pid': pid, 'image': r'C:\App\new.exe', 'commandLine': 'new.exe --active'}
        else:
            denied = PermissionError('still live or synchronize denied')
            denied.native_operation, denied.winerror = 'OpenProcess', 5
            raise denied

    monkeypatch.setattr(windows_task_runtime, 'process', observed)
    payload = {'values': ['kept-img', 'kept-cmd'], 'seen': [41], 'missing': []}
    if outcome == 'still-denied':
        with pytest.raises(ValueError, match=f'pid=14576 name=unreported .*nativeOperation={op} {err_attr}={err_val}'):
            applications._windows_process_text(json.dumps(payload), pids=[41, 14576])
    else:
        result = applications._windows_process_text(json.dumps(payload), pids=[41, 14576])
        expected = ['kept-img', 'kept-cmd'] + ([] if outcome == 'exited' else [r'C:\App\new.exe', 'new.exe --active'])
        assert result.splitlines() == expected
    assert calls == [
        (14576, {'query_only': True, 'command_line': True}),
        (14576, {'query_only': False, 'command_line': True}),
    ]


def test_windows_process_observer_does_not_escalate_on_access_denied(monkeypatch):
    from contextlib import contextmanager
    from amplifier_web import windows_task_runtime

    calls = []

    @contextmanager
    def denied(pid, **options):
        calls.append((pid, options))
        error = PermissionError('access denied')
        error.native_operation, error.winerror = 'QueryFullProcessImageNameW', 5
        raise error
        yield

    monkeypatch.setattr(windows_task_runtime, 'process', denied)
    with pytest.raises(ValueError, match='nativeOperation=QueryFullProcessImageNameW winerror=5'):
        applications._windows_process_text(json.dumps({'values': [], 'seen': [], 'missing': []}), pids=[42])
    assert calls == [(42, {'query_only': True, 'command_line': True})]


def test_binding_raw_compare_replace_never_interprets_corrupt_original(tmp_path):
    home = tmp_path / 'home'
    original = b'not JSON\xff\x00'
    assert generations.binding_bytes(home) is None
    assert generations.replace_binding(home, None, original)
    assert generations.binding_bytes(home) == original
    assert not generations.replace_binding(home, original, original)
    with pytest.raises(generations.BindingChanged):
        generations.replace_binding(home, b'changed', None)
    assert generations.binding_bytes(home) == original
    assert generations.replace_binding(home, original, None)
    assert generations.binding_bytes(home) is None
    assert generations.replace_binding(home, None, original)
    with pytest.raises(ValueError):
        generations.active(home)


@pytest.mark.skipif(os.name == 'nt', reason='POSIX pinned-file boundary; native ACL owner tested separately')
@pytest.mark.parametrize('change', ['public', 'link', 'hardlink', 'oversize', 'directory'])
def test_binding_refuses_unowned_file_shapes(tmp_path, change):
    home = tmp_path / 'home'
    generations.replace_binding(home, None, b'original')
    path = home / 'updates/application-active.json'
    if change == 'public':
        path.chmod(0o644)
    elif change == 'link':
        path.rename(home / 'original')
        path.symlink_to(home / 'original')
    elif change == 'hardlink':
        os.link(path, home / 'another')
    elif change == 'oversize':
        path.write_bytes(b'x' * (generations._BINDING_LIMIT + 1))
    else:
        path.unlink()
        path.mkdir()
    with pytest.raises((OSError, ValueError)):
        generations.binding_bytes(home)
    with pytest.raises((OSError, ValueError)):
        generations.replace_binding(home, b'original', None)
    assert path.exists()


def test_binding_uses_the_existing_nonblocking_pointer_lock(tmp_path):
    from filelock import Timeout
    home = tmp_path / 'home'
    with generations._pointer_lock(home):
        with pytest.raises(Timeout):
            generations.binding_bytes(home)
        with pytest.raises(Timeout):
            generations.replace_binding(home, None, b'new')


def test_stable_settlement_leaves_exact_original_pointer_available_for_rollback(qualified):
    home, bootstrap, dist, original, _ = qualified
    saved = generations.binding_bytes(home)
    metadata = (dist / 'METADATA').read_bytes()
    (dist / 'METADATA').write_bytes(b'Name: amplifier-unified\nVersion: 99.0.0\n')
    replacement = generations.bootstrap_identity(bootstrap)
    generations.settle_at_bootstrap(home, original, original['bootstrap'], replacement)
    assert generations.active(home) is None
    assert (original['folder'] / 'validated.json').exists()
    (dist / 'METADATA').write_bytes(metadata)
    generations.restore_after_adoption(home, saved, original['bootstrap'])
    assert generations.active(home) == original


@pytest.mark.parametrize('change', ['later-pointer', 'different-prefix', 'wrong-current-identity'])
def test_stable_settlement_refuses_other_authority(qualified, change):
    home, bootstrap, dist, original, _ = qualified
    (dist / 'METADATA').write_bytes(b'Name: amplifier-unified\nVersion: 99.0.0\n')
    replacement = generations.bootstrap_identity(bootstrap)
    if change == 'later-pointer':
        original = {**original, 'version': 'something else'}
    elif change == 'different-prefix':
        replacement['prefix'] = str(bootstrap.parent / 'other')
    else:
        replacement = original['bootstrap']
    before = generations.binding_bytes(home)
    with pytest.raises(generations.BindingChanged):
        generations.settle_at_bootstrap(home, original, original['bootstrap'], replacement)
    assert generations.binding_bytes(home) == before


def packaged(manager, letter='a', *, archive=False):
    folder = generations.directory(manager.home, letter * 40, letter * 32)
    payload = folder / 'payload'
    python = payload / 'python/bin/python3.13'
    python.parent.mkdir(parents=True)
    python.write_bytes(b'owned fixture interpreter, never run')
    python.chmod(0o755)
    value = {'schema_version': 1, 'product': 'amplifier-unified', 'version': '99.0.0',
             'source': letter * 40, 'target': 'linux-aarch64', 'python': 'python/bin/python3.13',
             'files': [{'path': 'python/bin/python3.13', 'sha256': hashlib.sha256(python.read_bytes()).hexdigest(),
                        'size': python.stat().st_size, 'mode': 0o755}]}
    (payload / 'bundle.json').write_text(json.dumps(value))
    sha = hashlib.sha256((payload / 'bundle.json').read_bytes()).hexdigest()
    receipt = {'revision': letter * 40, 'generation': letter * 32, 'version': '99.0.0',
               'componentDigest': 'f' * 64, 'consumerBundle': {
                   'url': 'https://github.com/microsoft/amplifier-unified/releases/download/v99.0.0/amplifier-unified-99.0.0-linux-aarch64.zip',
                   'target': 'linux-aarch64', 'manifestSha256': sha, 'sha256': hashlib.sha256(b'archive').hexdigest()}}
    (folder / 'validated.json').write_text(json.dumps(receipt))
    (folder / 'probe.json').write_text('{"status":"ready"}')
    if archive:
        (folder / 'host.zip').write_bytes(b'archive')
    return folder


@pytest.fixture
def app_manager(tmp_path, monkeypatch):
    import shutil
    from amplifier_web.storage_cleanup_measure import measure
    home = tmp_path / 'app'
    (home / 'updates').mkdir(parents=True)
    lifecycle, lock = asyncio.Lock(), asyncio.Lock()
    state = {'updates': {}, 'sessions': []}
    manager = SimpleNamespace(home=home, directory=home / 'updates', lock=lock,
        service=SimpleNamespace(state=state, runtime_lifecycle=lambda: lifecycle),
        awaiting_restart=lambda: False, closed=False)
    current = {'active': None, 'runtime': str(tmp_path / 'installed'), 'bootstrap': str(tmp_path / 'installed/python')}
    async def observed(_):
        return current
    monkeypatch.setattr(applications, '_current', observed)
    monkeypatch.setattr(applications, 'process_text', lambda: '')
    monkeypatch.setattr('amplifier_web.session_files.amplifier_home', lambda: tmp_path / 'shared')
    calls = []
    async def probe(action, value, **_):
        calls.append(action)
        assert not lock.locked(), 'Full inventory and subprocess work must stay outside admission'
        if action == 'application-references':
            return applications.references(**value)
        if action == 'application-processes':
            return applications.process_references(value['paths'])
        if action == 'application-payload':
            return applications.inspect_payload(value)
        if action == 'measure':
            measured = measure(value['paths'])
            if value.get('fileSha256'):
                measured['sha256'] = hashlib.sha256(Path(value['paths'][0]).read_bytes()).hexdigest()
            return measured
        if action == 'remove':
            shutil.rmtree(value['path'])
            return None
        raise AssertionError(action)
    monkeypatch.setattr(retention, '_probe', probe)
    return manager, current, calls


async def test_settled_app_removes_obsolete_complete_copies_and_archives_keeps_small_proofs(app_manager):
    manager, current, calls = app_manager
    old = packaged(manager, 'a', archive=True)
    serving = packaged(manager, 'b', archive=True)
    current.update(runtime=str(serving / 'payload'), bootstrap=str(serving / 'payload/python'))
    original = (old / 'validated.json').read_bytes()
    result = await applications.reclaim(manager)
    assert result == {'removed': 3, 'retained': 0}
    assert not (old / 'payload').exists()
    assert not (old / 'host.zip').exists()
    assert not (serving / 'host.zip').exists()
    assert (serving / 'payload/python/bin/python3.13').exists()
    assert (old / 'validated.json').read_bytes() == original
    assert (old / 'probe.json').exists()
    assert (old / 'bundle.manifest.json').exists()
    assert not list((manager.directory / 'retired').iterdir())
    assert calls.count('application-references') == 1


@pytest.mark.parametrize('pending', ['pendingApp', 'pendingRelease', 'pendingSmartTools'])
async def test_pending_replacement_preserves_all_old_and_new_payloads(app_manager, pending):
    manager, _, calls = app_manager
    old, new = packaged(manager, 'a'), packaged(manager, 'b')
    manager.service.state['updates'][pending] = {'id': 'pending'}
    assert (await applications.reclaim(manager))['deferred'] is True
    assert (old / 'payload').exists() and (new / 'payload').exists()
    assert calls == []


async def test_legacy_pending_rollback_does_not_keep_unused_payloads(app_manager):
    manager, current, _ = app_manager
    old, serving = packaged(manager, 'a'), packaged(manager, 'b')
    current.update(runtime=str(serving / 'payload'), bootstrap=str(serving / 'payload/python'))
    legacy = {'id': 'old-rollback', 'generation': 'a' * 32}
    manager.service.state['updates']['pendingRollback'] = dict(legacy)
    receipts = {folder: (folder / 'validated.json').read_bytes() for folder in (old, serving)}

    assert await applications.reclaim(manager) == {'removed': 1, 'retained': 0}
    assert not (old / 'payload').exists()
    assert (serving / 'payload/python/bin/python3.13').exists()
    assert all((folder / 'validated.json').read_bytes() == raw for folder, raw in receipts.items())
    assert manager.service.state['updates']['pendingRollback'] == legacy


@pytest.mark.parametrize('where', ['configuration.json', 'effective-configuration.json', 'process'])
async def test_saved_sources_or_live_old_process_keep_the_referenced_copy(app_manager, monkeypatch, where):
    manager, _, _ = app_manager
    folder = packaged(manager)
    if where == 'process':
        monkeypatch.setattr(applications, 'process_text', lambda: str(folder / 'payload/python/bin/python3.13'))
    else:
        session = manager.home / 'sessions/owned'
        session.mkdir(parents=True)
        (session / where).write_text(json.dumps({'bundle': {'modules': [str(folder / 'payload/module')]}}))
    result = await applications.reclaim(manager)
    assert result == {'removed': 0, 'retained': 1}
    assert (folder / 'payload').exists()


async def test_dormant_packaged_continuation_keeps_copy_until_owner_completes(app_manager):
    from amplifier_web import execution_suspension as suspension
    manager, _, calls = app_manager
    folder = packaged(manager)
    record = {'version': 1, 'state': 'paused', 'epoch': 'maintenance',
        'sessionId': 'original', 'revision': 1, 'interruptionRevision': 0,
        'runtime': {'kind': 'packaged', 'folder': str(folder / 'payload'),
                    'manifestSha256': 'a' * 64, 'qualificationSha256': 'b' * 64},
        'children': [], 'frame': {},
        'envelope': {'session_id': 'original', 'epoch': 'maintenance', 'turn': {'continuation': {}}}}
    suspension.save(manager.home, 'original', record, lambda: None)
    assert await applications.reclaim(manager) == {'removed': 0, 'retained': 1}
    assert (folder / 'payload').exists() and 'application-payload' not in calls
    suspension.save(manager.home, 'original', {**record, 'state': 'completed', 'revision': 2}, lambda: None)
    assert (await applications.reclaim(manager))['removed'] == 1
    assert not (folder / 'payload').exists() and (folder / 'validated.json').is_file()


async def test_pause_saved_after_retention_snapshot_prevents_payload_detach(app_manager, monkeypatch):
    from amplifier_web import execution_suspension as suspension
    manager, _, calls = app_manager
    folder = packaged(manager)
    probe = retention._probe
    async def paused_after_inventory(action, value, **options):
        result = await probe(action, value, **options)
        if action == 'application-payload':
            suspension.save(manager.home, 'new-pause', {'version': 1, 'state': 'requested',
                'epoch': 'maintenance', 'sessionId': 'new-pause', 'revision': 1, 'interruptionRevision': 0,
                'runtime': {'kind': 'packaged', 'folder': str(folder / 'payload'),
                            'manifestSha256': 'a' * 64, 'qualificationSha256': 'b' * 64},
                'children': []}, lambda: None)
        return result
    monkeypatch.setattr(retention, '_probe', paused_after_inventory)
    assert await applications.reclaim(manager) == {'removed': 0, 'retained': 1}
    assert (folder / 'payload').exists() and 'remove' not in calls


async def test_late_process_or_new_saved_configuration_prevents_detach(app_manager, monkeypatch):
    manager, _, _ = app_manager
    folder = packaged(manager)
    original = retention._probe
    async def changed(action, value, **kwargs):
        result = await original(action, value, **kwargs)
        if action == 'application-payload':
            session = manager.home / 'sessions/new'
            session.mkdir(parents=True)
            (session / 'configuration.json').write_text(json.dumps({'new': str(folder / 'payload')}))
        return result
    monkeypatch.setattr(retention, '_probe', changed)
    assert (await applications.reclaim(manager)) == {'removed': 0, 'retained': 1}
    assert (folder / 'payload').exists()


@pytest.mark.parametrize('change', ['extra-file', 'changed-file', 'changed-receipt', 'symlink'])
async def test_unknown_or_modified_files_never_become_disposable(app_manager, monkeypatch, change):
    manager, _, _ = app_manager
    folder = packaged(manager)
    if change == 'extra-file':
        (folder / 'payload/user-document').write_text('keep')
    elif change == 'changed-file':
        (folder / 'payload/python/bin/python3.13').write_bytes(b'local edit')
    elif change == 'symlink':
        (folder / 'payload/python/bin/python3.13').unlink()
        (folder / 'payload/python/bin/python3.13').symlink_to(folder / 'validated.json')
    else:
        original = retention._probe
        async def changed(action, value, **kwargs):
            result = await original(action, value, **kwargs)
            if action == 'application-payload':
                (folder / 'validated.json').write_text('{"changed":true}')
            return result
        monkeypatch.setattr(retention, '_probe', changed)
    assert (await applications.reclaim(manager)) == {'removed': 0, 'retained': 1}
    assert (folder / 'payload').exists()


async def test_interrupted_detached_removal_resumes_even_without_component_cleanup(app_manager, monkeypatch):
    manager, _, _ = app_manager
    folder = packaged(manager)
    original = retention._probe
    async def interrupted(action, value, **kwargs):
        if action == 'remove':
            raise TimeoutError('owned remover interrupted')
        return await original(action, value, **kwargs)
    monkeypatch.setattr(retention, '_probe', interrupted)
    assert (await applications.reclaim(manager)) == {'removed': 0, 'retained': 1}
    assert not (folder / 'payload').exists()
    entry, = (manager.directory / 'retired').iterdir()
    assert json.loads((entry / 'retirement.json').read_text())['kind'] == 'application'
    assert (entry / 'payload/release/python/bin/python3.13').exists()
    monkeypatch.setattr(retention, '_probe', original)
    await applications.reclaim(manager)
    assert not entry.exists()
    assert (folder / 'validated.json').exists()


async def test_changed_detached_copy_is_kept_with_incomplete_receipt(app_manager, monkeypatch):
    manager, _, _ = app_manager
    folder = packaged(manager)
    original = retention._probe
    async def changed(action, value, **kwargs):
        if action == 'measure':
            (Path(value['paths'][0]) / 'new-user-file').write_text('keep')
        return await original(action, value, **kwargs)
    monkeypatch.setattr(retention, '_probe', changed)
    assert (await applications.reclaim(manager)) == {'removed': 0, 'retained': 1}
    entry, = (manager.directory / 'retired').iterdir()
    assert (entry / 'payload/release/new-user-file').read_text() == 'keep'
    assert json.loads((entry / 'retirement.json').read_text())['phase'] == 'retiring'
    assert (folder / 'validated.json').exists()


async def test_many_copies_scan_each_saved_configuration_once_per_batch(app_manager, monkeypatch):
    manager, _, calls = app_manager
    for letter in 'abcd':
        packaged(manager, letter)
    for i in range(200):
        folder = manager.home / 'sessions' / str(i)
        folder.mkdir(parents=True)
        (folder / 'configuration.json').write_text('{"provider":"unchanged"}')
    original, reads = Path.open, []
    def opened(path, mode='r', *args, **kwargs):
        if path.name == 'configuration.json' and mode == 'rb':
            reads.append(str(path))
        return original(path, mode, *args, **kwargs)
    monkeypatch.setattr(Path, 'open', opened)
    assert (await applications.reclaim(manager))['removed'] == 4
    assert len(reads) == len(set(reads)) == 200
    assert calls.count('application-references') == 1
    assert calls.count('application-processes') == 4


def test_application_reference_scan_bounds_each_body_not_saved_work_total(app_manager, monkeypatch):
    from contextlib import contextmanager
    import tracemalloc
    from amplifier_web import runtime_environment_retention as environments
    manager, _, _ = app_manager
    target = str(manager.home / 'old-bootstrap')
    limit = 128 * 1024
    monkeypatch.setattr(environments, 'REFERENCE_FILE_BYTES', limit)
    original, reads = Path.open, []
    @contextmanager
    def opened(path, mode='r', *args, **kwargs):
        with original(path, mode, *args, **kwargs) as stream:
            if path.name == 'configuration.json' and mode == 'rb':
                def read(size):
                    raw = stream.read(size)
                    reads.append((str(path), len(raw), size))
                    return raw
                yield SimpleNamespace(read=read)
            else:
                yield stream
    monkeypatch.setattr(Path, 'open', opened)
    measurements = []
    for count in (2, 32):
        for index in range(count):
            folder = manager.home / 'sessions' / str(index)
            folder.mkdir(parents=True, exist_ok=True)
            (folder / 'configuration.json').write_text(json.dumps({
                'padding': 'x' * (limit // 2),
                'bundle': {'modules': [target + '/module' if index == count - 1 else 'unrelated']}}))
        reads.clear()
        tracemalloc.start()
        try:
            snapshot = applications.references(manager.home, [], [target])
            _, peak = tracemalloc.get_traced_memory()
        finally:
            tracemalloc.stop()
        assert snapshot['protected'] == [target]
        assert environments.references_unchanged(snapshot)
        assert len(reads) == len({path for path, _, _ in reads}) == count
        assert sum(size for _, size, _ in reads) > limit
        assert max(size for _, size, _ in reads) < limit
        assert all(requested == size + 1 for _, size, requested in reads)
        measurements.append({'files': count, 'readBytes': sum(size for _, size, _ in reads), 'peakBytes': peak})
    # Growing the saved corpus must grow only witness metadata, not retained
    # bodies or repeated parsing per target. Both passes inspect every source.
    assert measurements[1]['peakBytes'] < measurements[0]['peakBytes'] + 512 * 1024
    print(json.dumps({'applicationReferenceScan': measurements}))


def test_application_reference_scan_refuses_one_oversized_source(app_manager, monkeypatch):
    from amplifier_web import runtime_environment_retention as environments
    manager, _, _ = app_manager
    monkeypatch.setattr(environments, 'REFERENCE_FILE_BYTES', 1024)
    folder = manager.home / 'sessions' / 'oversized'
    folder.mkdir(parents=True)
    (folder / 'configuration.json').write_text(json.dumps({'padding': 'x' * 1024}))
    with pytest.raises(ValueError, match='reference file exceeds'):
        applications.references(manager.home, [], [str(manager.home / 'old-bootstrap')])


def test_application_reference_scan_bounds_a_file_growing_after_stat(app_manager, monkeypatch):
    from amplifier_web import runtime_environment_retention as environments
    manager, _, _ = app_manager
    monkeypatch.setattr(environments, 'REFERENCE_FILE_BYTES', 1024)
    folder = manager.home / 'sessions' / 'growing'
    folder.mkdir(parents=True)
    source = folder / 'configuration.json'
    source.write_text('{"provider":"unchanged"}')
    original = Path.open
    def opened(path, mode='r', *args, **kwargs):
        if path == source and mode == 'rb':
            with original(path, 'ab') as stream:
                stream.write(b'x' * 2048)
        return original(path, mode, *args, **kwargs)
    monkeypatch.setattr(Path, 'open', opened)
    with pytest.raises(ValueError, match='changed during inspection'):
        applications.references(manager.home, [], [str(manager.home / 'old-bootstrap')])


@pytest.mark.parametrize('change', ['body', 'redirect'])
def test_application_reference_scan_rechecks_every_source_after_read(app_manager, monkeypatch, change):
    from contextlib import contextmanager
    manager, _, _ = app_manager
    folder = manager.home / 'sessions' / 'changing'
    folder.mkdir(parents=True)
    source = folder / 'configuration.json'
    source.write_text('{"provider":"unchanged"}')
    original = Path.open
    @contextmanager
    def opened(path, mode='r', *args, **kwargs):
        with original(path, mode, *args, **kwargs) as stream:
            yield stream
        if path == source and mode == 'rb':
            if change == 'body':
                path.write_text('{"source":"a newly required dependency"}')
            else:
                retained = path.with_suffix('.original')
                path.rename(retained)
                path.symlink_to(retained)
    monkeypatch.setattr(Path, 'open', opened)
    with pytest.raises(ValueError, match='redirected|changed during inspection'):
        applications.references(manager.home, [], [str(manager.home / 'old-bootstrap')])


async def test_five_unused_copies_take_two_batches_and_preserve_current_and_saved_sources(app_manager):
    manager, current, calls = app_manager
    unused = [packaged(manager, letter) for letter in '12345']
    serving, referenced = packaged(manager, 'e'), packaged(manager, 'f')
    current.update(runtime=str(serving / 'payload'), bootstrap=str(serving / 'payload/python'))
    session = manager.home / 'sessions/owned'
    session.mkdir(parents=True)
    (session / 'configuration.json').write_text(json.dumps({
        'bundle': {'modules': [str(referenced / 'payload/module')]}}))
    receipts = {folder: (folder / 'validated.json').read_bytes()
                for folder in [*unused, serving, referenced]}

    assert await applications.reclaim(manager) == {'removed': 4, 'retained': 0}
    assert all(not (folder / 'payload').exists() for folder in unused[:4])
    assert (unused[4] / 'payload').exists()
    assert all((folder / 'payload/python/bin/python3.13').exists() for folder in (serving, referenced))
    assert calls.count('application-payload') == 4

    assert await applications.reclaim(manager) == {'removed': 1, 'retained': 1}
    assert all(not (folder / 'payload').exists() for folder in unused)
    assert all((folder / 'payload/python/bin/python3.13').exists() for folder in (serving, referenced))
    assert all((folder / 'validated.json').read_bytes() == raw for folder, raw in receipts.items())
    assert not list((manager.directory / 'retired').iterdir())
    assert calls.count('application-references') == 2
    assert calls.count('application-payload') == 5


async def test_failed_cold_qualification_can_reclaim_only_selected_original_bytes(app_manager, tmp_path):
    from tests.test_consumer_updates import payload, fake_runner, TARGET, SOURCE, VERSION
    from amplifier_web import consumer_updates
    manager, _, _ = app_manager
    archive, delivery, rows = payload(tmp_path / 'source')
    run, _ = fake_runner(rows, bad_probe=True)
    with pytest.raises(ValueError, match='probe'):
        await consumer_updates.stage_candidate(manager.home, archive, delivery=delivery,
            revision=SOURCE, version=VERSION, target=TARGET, generation='d' * 32, run=run)
    folder = generations.directory(manager.home, SOURCE, 'd' * 32)
    assert not (folder / 'validated.json').exists()
    original = (folder / 'selection.json').read_bytes()
    assert (folder / 'payload').exists()
    assert (await applications.reclaim(manager))['removed'] == 1
    assert not (folder / 'payload').exists()
    assert (folder / 'selection.json').read_bytes() == original
    assert not (folder / 'validated.json').exists()


async def test_verified_external_download_is_disposable_but_unknown_archive_is_not(app_manager):
    manager, _, _ = app_manager
    folder = packaged(manager, 'a')
    value = json.loads((folder / 'validated.json').read_text())
    known = manager.directory / 'consumer-downloads' / ('a' * 32)
    known.mkdir(parents=True)
    (known / 'host.zip').write_bytes(b'archive')
    # Pre-metadata releases can still prove an exact archive through validated.json.
    unknown = manager.directory / 'consumer-downloads' / ('b' * 32)
    unknown.mkdir()
    (unknown / 'host.zip').write_bytes(b'unknown user bytes')
    orphan = manager.directory / 'consumer-downloads' / ('c' * 32)
    orphan.mkdir()
    (orphan / 'host.zip').write_bytes(b'archive')
    receipt = {'schema': 1, 'version': value['version'], 'delivery': value['consumerBundle']}
    (orphan / 'download.json').write_text(json.dumps(receipt))
    assert (await applications.reclaim(manager))['removed'] == 3
    assert not (known / 'host.zip').exists()
    assert not (orphan / 'host.zip').exists()
    assert (orphan / 'download.json').exists()
    assert (unknown / 'host.zip').read_bytes() == b'unknown user bytes'


def uv_environment(path):
    import base64
    path.mkdir(parents=True)
    (path / 'pyvenv.cfg').write_text('uv = fixture\n')
    site = path / 'lib/python3.13/site-packages'
    dist = site / 'amplifier_unified-99.0.0.dist-info'
    dist.mkdir(parents=True)
    metadata = dist / 'METADATA'
    metadata.write_text('Name: amplifier-unified\nVersion: 99.0.0\n')
    digest = base64.urlsafe_b64encode(hashlib.sha256(metadata.read_bytes()).digest()).decode().rstrip('=')
    (dist / 'RECORD').write_text(f'amplifier_unified-99.0.0.dist-info/METADATA,sha256={digest},{metadata.stat().st_size}\n'
                                'amplifier_unified-99.0.0.dist-info/RECORD,,\n')
    return generations.bootstrap_identity(path)


async def test_classic_uv_generation_uses_existing_installed_file_ownership(app_manager):
    from amplifier_web.app_component_graph import digest, normalized
    manager, _, _ = app_manager
    folder = generations.directory(manager.home, 'e' * 40, 'f' * 32)
    prefix = folder / 'tools/amplifier-unified'
    identity = uv_environment(prefix)
    graph = normalized([{'name': 'amplifier-unified', 'version': '99.0.0', 'direct': None}])
    value = {'revision': 'e' * 40, 'generation': 'f' * 32, 'version': '99.0.0',
             'installation': identity, 'componentGraph': graph, 'componentDigest': digest(graph)}
    (folder / 'validated.json').write_text(json.dumps(value))
    assert (await applications.reclaim(manager))['removed'] == 1
    assert not prefix.exists()
    assert json.loads((folder / 'validated.json').read_text()) == value


def test_windows_kept_classic_copy_requires_exact_receipt_path_and_identity(app_manager, monkeypatch, tmp_path):
    from amplifier_web import windows_launcher_refresh as refresh
    manager, current, _ = app_manager
    store = tmp_path / 'installation'
    old = store / 'old'
    identity = uv_environment(old)
    path = store / ('launcher-99.0.0-' + identity['digest'][:8])
    old.rename(path)
    service = SimpleNamespace(launcher=store / 'tools/amplifier-unified')
    current['bootstrap'] = str(service.launcher)
    monkeypatch.setattr(refresh, 'TaskService', lambda home: service)
    monkeypatch.setattr(refresh, '_WINDOWS', False)
    receipts = manager.home / 'config/services'
    receipts.mkdir(parents=True)
    refresh.write_json(manager.home, refresh.KEPT, {'schema': 1, 'paths': [str(path)]})
    item, = applications._windows_backups(manager.home, current)
    assert applications.inspect_payload(item)['files'] > 0
    (path / 'user-file').write_text('keep')
    with pytest.raises(ValueError, match='Untracked'):
        applications.inspect_payload(item)
    refresh.write_json(manager.home, refresh.KEPT, {'schema': 1, 'paths': [str(tmp_path / 'foreign')]})
    with pytest.raises(ValueError, match='belong'):
        list(applications._windows_backups(manager.home, current))


def test_windows_adopted_installation_skips_pre_adoption_launcher_backup_and_yields_owned_backups(app_manager, monkeypatch, tmp_path):
    from amplifier_web import windows_launcher_refresh as refresh
    manager, current, _ = app_manager
    store = tmp_path / 'installation'
    old = store / 'old'
    identity = uv_environment(old)
    owned_backup = store / ('launcher-99.0.0-' + identity['digest'][:8])
    old.rename(owned_backup)
    (store / 'consumer-adoption.json').write_text('{"schemaVersion": 1}')
    legacy_backup = tmp_path / 'candidates/old-repair/launcher-0.138.1-3fdf3a0a'
    legacy_backup.mkdir(parents=True)
    service = SimpleNamespace(launcher=store / 'tools/amplifier-unified')
    current['bootstrap'] = str(service.launcher)
    monkeypatch.setattr(refresh, 'TaskService', lambda home: service)
    monkeypatch.setattr(refresh, '_WINDOWS', False)
    receipts = manager.home / 'config/services'
    receipts.mkdir(parents=True)
    # Pre-adoption entry listed first must not block reclaiming valid store backups.
    refresh.write_json(manager.home, refresh.KEPT, {'schema': 1, 'paths': [str(legacy_backup), str(owned_backup)]})
    items = list(applications._windows_backups(manager.home, current))
    assert [item['path'] for item in items] == [str(owned_backup)]
    # Foreign/non-launcher paths outside store are still refused even on adopted installs.
    refresh.write_json(manager.home, refresh.KEPT, {'schema': 1, 'paths': [str(tmp_path / 'foreign'), str(owned_backup)]})
    with pytest.raises(ValueError, match='belong'):
        list(applications._windows_backups(manager.home, current))


def test_done_refresh_journal_recovers_missing_cleanup_list_but_unfinished_retains(app_manager, monkeypatch, tmp_path):
    from amplifier_web import windows_launcher_refresh as refresh
    manager, current, _ = app_manager
    store = tmp_path / 'installation'
    old = store / 'old'
    identity = uv_environment(old)
    path = store / ('launcher-99.0.0-' + identity['digest'][:8])
    old.rename(path)
    current['bootstrap'] = str(store / 'tools/amplifier-unified')
    monkeypatch.setattr(refresh, 'TaskService', lambda home: SimpleNamespace(launcher=Path(current['bootstrap'])))
    monkeypatch.setattr(refresh, '_WINDOWS', False)
    (manager.home / 'config/services').mkdir(parents=True)
    refresh.write_json(manager.home, refresh.JOURNAL, {'schema': 1, 'done': True, 'previous': str(path)})
    item, = applications._windows_backups(manager.home, current)
    assert item['path'] == str(path)
    refresh.write_json(manager.home, refresh.JOURNAL, {'schema': 1, 'done': False, 'previous': str(path)})
    with pytest.raises(ValueError, match='not settled'):
        list(applications._windows_backups(manager.home, current))


def test_damaged_windows_backup_uses_exact_saved_snapshot_and_removes_only_its_kept_proof(app_manager, monkeypatch, tmp_path):
    from amplifier_web import windows_launcher_refresh as refresh
    from amplifier_web.consumer_bundles import repair_snapshot
    manager, current, _ = app_manager
    store = tmp_path / 'installation'
    path = store / 'launcher-99.0.0-12345678'
    python = path / 'python/python.exe'
    python.parent.mkdir(parents=True)
    python.write_bytes(b'original')
    value = {'schema_version': 1, 'product': 'amplifier-unified', 'version': '99.0.0',
             'source': 'c' * 40, 'target': 'windows-x86_64', 'python': 'python/python.exe',
             'files': [{'path': 'python/python.exe', 'size': 8, 'mode': 0o644,
                        'sha256': hashlib.sha256(b'original').hexdigest()}]}
    (path / 'bundle.json').write_text(json.dumps(value))
    digest = hashlib.sha256((path / 'bundle.json').read_bytes()).hexdigest()
    python.write_bytes(b'known damaged bytes')
    # This portable retention fixture observes saved Windows bytes; it does not
    # select a runnable payload for this test process's native platform.
    proof = {'manifestSha256': digest, 'snapshot': repair_snapshot(
        path, expected_sha256=digest, target=value['target'])}
    current['bootstrap'] = str(store / 'host/python')
    monkeypatch.setattr(refresh, 'TaskService', lambda home: SimpleNamespace(launcher=Path(current['bootstrap'])))
    monkeypatch.setattr(refresh, '_WINDOWS', False)
    (manager.home / 'config/services').mkdir(parents=True)
    refresh.write_json(manager.home, refresh.KEPT, {'schema': 1, 'paths': [str(path)], 'proofs': {str(path): proof}})
    item, = applications._windows_backups(manager.home, current)
    assert applications.inspect_payload(item)['files'] == 2
    python.write_bytes(b'another change')
    with pytest.raises(ValueError, match='changed'):
        applications.inspect_payload(item)
    applications._settled_backup(manager.home, item)
    assert refresh.read_json(manager.home, refresh.KEPT) == {'schema': 1, 'paths': [], 'proofs': {}}


@pytest.mark.parametrize('phase,name', [('ready', 'previous'), ('rolled-back', 'payload')])
@pytest.mark.parametrize('large_journal', [False, True])
async def test_posix_repair_reclaims_only_obsolete_owned_payload_keeps_undo_receipts(app_manager, monkeypatch, tmp_path, phase, name, large_journal):
    from amplifier_web import consumer_installation as installation, consumer_setup_operations as operations
    manager, current, _ = app_manager
    generation = packaged(manager, 'c')
    value = json.loads((generation / 'validated.json').read_text())
    root = tmp_path / 'installation'
    operation = 'e' * 32
    folder = root / ('repair-' + operation)
    folder.mkdir(parents=True)
    previous = folder / name
    (generation / 'payload').rename(previous)
    selected = {'root': str(root), 'revision': value['revision'], 'version': value['version'], 'delivery': value['consumerBundle']}
    info = previous.stat()
    saved = {'id': operation, 'root': str(root), 'phase': phase, 'repair': {'original': selected,
             'replacement': selected, 'previousPayload': [info.st_dev, info.st_ino], 'newPayload': [info.st_dev, info.st_ino]}}
    if large_journal:
        saved['repair']['snapshot'] = {'sessions': [{'nextMessage': {'text': 'kept' * (1280 * 1024)}}]}
    operations._save(root, saved)
    monkeypatch.setattr(installation, 'record', lambda home: {'root': str(root)})
    items = list(applications._repair_backups(manager.home, current))
    assert len(items) == 1
    monkeypatch.setattr(applications, 'candidates', lambda *args: items)
    assert (await applications.reclaim(manager))['removed'] == 1
    assert not previous.exists()
    assert operations.read(root / operations.RECORD) == saved
    assert (generation / 'validated.json').exists()


def test_posix_unknown_repair_keeps_every_payload(app_manager, monkeypatch, tmp_path):
    from amplifier_web import consumer_installation as installation
    manager, current, _ = app_manager
    root = tmp_path / 'installation'
    root.mkdir()
    installation._write(root / 'consumer-setup-operation.json', {'phase': 'unknown'})
    monkeypatch.setattr(installation, 'record', lambda home: {'root': str(root)})
    with pytest.raises(ValueError, match='not settled'):
        list(applications._repair_backups(manager.home, current))


def test_old_repair_receipts_use_rotating_batches_instead_of_disabling_cleanup(app_manager, monkeypatch, tmp_path):
    from amplifier_web import consumer_installation as installation
    manager, current, _ = app_manager
    root = tmp_path / 'installation'
    root.mkdir()
    installation._write(root / 'consumer-setup-operation.json', {'phase': 'ready'})
    for number in range(140):
        folder = root / ('repair-' + format(number, '032x'))
        folder.mkdir()
        installation._write(folder / 'previous-operation.json', {'phase': 'ready'})
    monkeypatch.setattr(installation, 'record', lambda home: {'root': str(root)})
    original, read = installation._read, []
    def observe(path, **kwargs):
        if path.name == 'previous-operation.json':
            read.append(path.parent.name)
        return original(path, **kwargs)
    monkeypatch.setattr(installation, '_read', observe)
    for _ in range(2):
        assert list(applications._repair_backups(manager.home, current, manager=manager)) == []
    assert len(read) == 2 * retention.MAX_CANDIDATES
    assert len(set(read)) == len(read)


async def test_declared_symlink_source_in_shared_settings_protects_physical_app(app_manager, tmp_path):
    manager, _, _ = app_manager
    folder = packaged(manager)
    shared = tmp_path / 'shared'
    shared.mkdir()
    link = tmp_path / 'source-link'
    link.symlink_to(folder / 'payload', target_is_directory=True)
    (shared / 'settings.yaml').write_text('tools:\n  - module: owned-tool\n    source: ' + str(link) + '\n')
    assert (await applications.reclaim(manager)) == {'removed': 0, 'retained': 1}
    assert (folder / 'payload').exists()


async def test_application_housekeeping_runs_when_optional_storage_policy_is_disabled(app_manager, monkeypatch):
    from amplifier_web import updates, storage_cleanup, update_storage
    manager, _, _ = app_manager
    called = []
    async def no_sleep(_):
        pass
    async def keys(_):
        raise OSError('unrelated key cleanup deferred')
    async def application(_):
        called.append('application')
    async def optional(*args, **kwargs):
        called.append('disabled-component-policy')
        return {'enabled': False}
    async def publish(**kwargs):
        called.append('published')
    monkeypatch.setattr(updates.asyncio, 'sleep', no_sleep)
    monkeypatch.setattr(update_storage, 'scrub_stage_keys', keys)
    monkeypatch.setattr(applications, 'reclaim', application)
    monkeypatch.setattr(storage_cleanup, 'run', optional)
    manager.publish = publish
    await updates.UpdateManager.retire_storage(manager)
    assert called == ['application', 'disabled-component-policy', 'published']


async def test_archive_changed_during_detach_is_kept_even_if_size_and_mtime_are_restored(app_manager, monkeypatch):
    manager, current, _ = app_manager
    folder = packaged(manager, archive=True)
    current['runtime'] = str(folder / 'payload')  # Only its download is eligible.
    original = retention._probe
    async def changed(action, value, **kwargs):
        if action == 'measure' and value.get('fileSha256'):
            path = Path(value['paths'][0])
            info = path.stat()
            path.write_bytes(b'changed')  # same size as "archive"
            os.utime(path, ns=(info.st_atime_ns, info.st_mtime_ns))
        return await original(action, value, **kwargs)
    monkeypatch.setattr(retention, '_probe', changed)
    assert (await applications.reclaim(manager)) == {'removed': 0, 'retained': 1}
    entry, = (manager.directory / 'retired').iterdir()
    assert (entry / 'payload/release').read_bytes() == b'changed'
    assert json.loads((entry / 'retirement.json').read_text())['phase'] == 'retiring'


def test_same_version_qualified_replacement_can_settle_unchanged_app_metadata_identity(qualified):
    home, _, _, original, _ = qualified
    saved = generations.binding_bytes(home)
    generations.settle_at_bootstrap(home, original, original['bootstrap'], original['bootstrap'])
    assert generations.active(home) is None
    generations.restore_after_adoption(home, saved, original['bootstrap'])
    assert generations.active(home) == original


def test_failed_replacement_copy_needs_exact_explicit_unused_proof(app_manager, monkeypatch, tmp_path):
    from amplifier_web import windows_launcher_refresh as refresh
    manager, current, _ = app_manager
    store = tmp_path / 'installation'
    path = store / 'launcher-not-used-10'
    identity = uv_environment(path)
    current['bootstrap'] = str(store / 'tools/amplifier-unified')
    monkeypatch.setattr(refresh, 'TaskService', lambda home: SimpleNamespace(launcher=Path(current['bootstrap'])))
    monkeypatch.setattr(refresh, '_WINDOWS', False)
    (manager.home / 'config/services').mkdir(parents=True)
    refresh.write_json(manager.home, refresh.KEPT, {'schema': 1, 'paths': [str(path)]})
    with pytest.raises(ValueError, match='belong'):
        list(applications._windows_backups(manager.home, current))
    proof = {'kind': 'unused-launcher', 'installation': identity}
    refresh.write_json(manager.home, refresh.KEPT, {'schema': 1, 'paths': [str(path)], 'proofs': {str(path): proof}})
    item, = applications._windows_backups(manager.home, current)
    assert applications.inspect_payload(item)['files'] == 3
    proof['installation']['digest'] = '0' * 64
    refresh.write_json(manager.home, refresh.KEPT, {'schema': 1, 'paths': [str(path)], 'proofs': {str(path): proof}})
    with pytest.raises(ValueError, match='identity changed'):
        list(applications._windows_backups(manager.home, current))


def test_partial_unused_copy_remains_owned_without_blocking_other_retention(app_manager, monkeypatch, tmp_path):
    from amplifier_web import windows_launcher_refresh as refresh
    manager, current, _ = app_manager
    store = tmp_path / 'installation'
    path = store / 'launcher-not-used'
    path.mkdir(parents=True)
    (path / 'partial').write_text('incomplete copy')
    current['bootstrap'] = str(store / 'tools/amplifier-unified')
    monkeypatch.setattr(refresh, 'TaskService', lambda home: SimpleNamespace(launcher=Path(current['bootstrap'])))
    monkeypatch.setattr(refresh, '_WINDOWS', False)
    (manager.home / 'config/services').mkdir(parents=True)
    value = {'schema': 1, 'paths': [str(path)], 'proofs': {
        str(path): {'kind': 'unused-launcher', 'unverified': True}}}
    refresh.write_json(manager.home, refresh.KEPT, value)
    assert list(applications._windows_backups(manager.home, current)) == []
    assert path.exists() and refresh.read_json(manager.home, refresh.KEPT) == value


def test_uv_tool_receipt_is_known_metadata_but_never_authorizes_external_deletion(tmp_path):
    from amplifier_web.runtime_environment_retention import inspect_environment
    path = tmp_path / 'uv-environment'
    uv_environment(path)
    external = tmp_path / 'user-work'
    external.write_text('retained')
    receipt = path / 'uv-receipt.toml'
    receipt.write_text('[tool]\nentrypoints = [{name="app", install-path=' + json.dumps(str(external)) + '}]\n')
    inspect_environment(path)
    assert external.read_text() == 'retained'
    receipt.write_text('[personal]\nnotes="do not delete"\n')
    with pytest.raises(ValueError, match='receipt'):
        inspect_environment(path)


async def test_previous_app_version_has_no_dedicated_retention_after_new_selection(app_manager, monkeypatch):
    manager, current, _ = app_manager
    old, new = packaged(manager, 'a'), packaged(manager, 'b')
    selected = {'folder': new, 'prefix': new / 'payload/python', 'generation': 'b' * 32,
                'previous': {'generation': 'a' * 32}}
    current.update(runtime=str(new / 'payload'), active=selected)
    monkeypatch.setattr(generations, 'active', lambda home: selected)
    result = await applications.reclaim(manager)
    assert result == {'removed': 1, 'retained': 0}
    assert not (old / 'payload').exists() and (new / 'payload').is_dir()


@pytest.mark.parametrize('keep_runtime', [True, False])
async def test_composed_downloads_keep_only_current_exact_runtime_archive(app_manager, monkeypatch, keep_runtime):
    from test_release_channels import recipe
    manager, current, _ = app_manager
    selected_recipe = recipe()
    generation = 'c' * 32
    folder = manager.directory / 'consumer-downloads' / generation
    folder.mkdir(parents=True)
    raw = b'package'
    for name in ('application.zip', 'runtime.zip', 'manifest.json'):
        (folder / name).write_bytes(raw)
    (folder / 'selection.json').write_text(json.dumps({
        'schemaVersion': 1, 'kind': 'amplifier-release-download', 'recipe': selected_recipe}))
    selected = {'folder': manager.home / 'selected', 'prefix': manager.home / 'selected/python',
                'generation': generation if keep_runtime else 'd' * 32,
                'consumerBundle': {'recipe': selected_recipe}}
    current.update(active=selected)
    monkeypatch.setattr(generations, 'active', lambda home: selected)
    result = await applications.reclaim(manager)
    assert result == {'removed': 2 if keep_runtime else 3, 'retained': 0}
    assert (folder / 'runtime.zip').exists() is keep_runtime
    assert not (folder / 'application.zip').exists() and not (folder / 'manifest.json').exists()
    assert (folder / 'selection.json').exists()


async def test_retire_storage_logs_actionable_probe_failure_reason(app_manager, monkeypatch, caplog):
    import logging
    from amplifier_web import updates, storage_cleanup, update_storage

    manager, _, _ = app_manager

    async def no_sleep(_):
        pass

    async def no_keys(_):
        pass

    async def failing_reclaim(_):
        raise retention.ProbeFailure(
            'process-failed',
            operation='application-references',
            returncode=1,
            detail={'stage': 'process-text', 'errorType': 'ValueError', 'cimCode': -2146233087},
        )

    async def no_cleanup(*args, **kwargs):
        return {'status': 'disabled', 'removedFileBytes': 0}

    async def publish(**kwargs):
        pass

    monkeypatch.setattr(updates.asyncio, 'sleep', no_sleep)
    monkeypatch.setattr(update_storage, 'scrub_stage_keys', no_keys)
    monkeypatch.setattr(applications, 'reclaim', failing_reclaim)
    monkeypatch.setattr(storage_cleanup, 'run', no_cleanup)
    manager.publish = publish

    with caplog.at_level(logging.WARNING, logger='amplifier_web.updates'):
        await updates.UpdateManager.retire_storage(manager)
    messages = [record.getMessage() for record in caplog.records if 'Application retention deferred' in record.getMessage()]
    assert len(messages) == 1
    assert 'Storage inspection could not be verified' in messages[0]
    assert 'operation=application-references' in messages[0]
    assert 'reason=process-failed' in messages[0]
    assert 'stage=process-text' in messages[0]
    assert 'cimCode=-2146233087' in messages[0]


def test_windows_process_observer_uses_utf8_binary_capture_and_partial_copy_exit_race(monkeypatch):
    from contextlib import contextmanager
    import subprocess
    from amplifier_web import windows_service, windows_task_runtime

    assert 'UTF8Encoding' in applications._WINDOWS_PROCESSES
    assert 'PSModulePath' in applications._WINDOWS_PROCESSES
    assert 'CimCmdlets.psd1' in applications._WINDOWS_PROCESSES
    assert 'OperationTimeoutSec' in applications._WINDOWS_PROCESSES

    captured = {}

    def fake_run(command, **kwargs):
        captured.update(kwargs)
        payload = json.dumps({
            'values': [r'C:\Users\Owner\AppData\Local\App\python.exe', 'python.exe --label cafe\u0301 \u2014 ok'],
            'missing': [],
            'seen': [101],
        }).encode('utf-8-sig')
        return SimpleNamespace(stdout=payload, stderr=b'', returncode=0)

    monkeypatch.setattr(applications, 'os', SimpleNamespace(name='nt', path=os.path))
    monkeypatch.setattr(applications, '_own_windows_pids', lambda: [101])
    monkeypatch.setattr(windows_service, '_powershell', lambda: r'C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe')
    monkeypatch.setattr(subprocess, 'run', fake_run)
    monkeypatch.setattr(subprocess, 'CREATE_NO_WINDOW', 0x08000000, raising=False)

    observed = applications.process_text()
    assert 'text' not in captured
    assert 'cafe\u0301' in observed

    calls = []

    @contextmanager
    def partial_copy_exited(pid, **options):
        calls.append((pid, options))
        if options['query_only']:
            err = OSError('partial copy while terminating')
            err.native_operation = 'NtQueryInformationProcess'
            err.native_status = 0x8000000D
            raise err
        yield None

    monkeypatch.setattr(windows_task_runtime, 'process', partial_copy_exited)
    result = applications._windows_process_text(
        json.dumps({'values': [], 'seen': [202], 'missing': [
            {'pid': 202, 'name': 'helper (1).exe', 'missingImage': False, 'missingCommand': True},
        ]}),
        pids=[202],
    )
    assert result == ''
    assert calls == [
        (202, {'query_only': True, 'command_line': True}),
        (202, {'query_only': False, 'command_line': True}),
    ]


async def test_application_reference_scan_tolerates_null_yaml_sections_bom_and_non_plan_config(app_manager, tmp_path):
    manager, _, _ = app_manager
    folder = packaged(manager, 'a')
    config_dir = manager.home / 'config'
    config_dir.mkdir(parents=True)
    # Non-plan server config + null sections must never abort reference inspection.
    (config_dir / 'server.yaml').write_text('host: 127.0.0.1\nport: 8765\nsession:\nagents:\n')
    shared = tmp_path / 'shared'
    shared.mkdir()
    link = tmp_path / 'linked-tool'
    link.symlink_to(folder / 'payload', target_is_directory=True)
    bom_yaml = (
        '\ufeffproviders:\n'
        'tools:\n'
        'hooks:\n'
        'agents:\n'
        'config:\n'
        '  tools:\n'
        f'    - module: local-tool\n      source: {link}\n'
    )
    (shared / 'settings.yaml').write_bytes(bom_yaml.encode('utf-8'))

    snapshot = applications.references(manager.home, [], [str(folder / 'payload')])
    assert snapshot['protected'] == [str(folder / 'payload')]


def test_windows_unrecorded_stale_launchers_discovered_safely_and_unsafe_entries_protected(app_manager, monkeypatch, tmp_path):
    from amplifier_web import windows_launcher_refresh as refresh
    manager, current, _ = app_manager
    store = tmp_path / 'installation'
    active_host = store / 'host'
    active_python = active_host / 'python'
    uv_environment(active_python)
    current['bootstrap'] = str(active_python)
    current['runtime'] = str(active_host)

    # 1. Unrecorded valid packaged stale launcher backup in store -> discovered.
    stale_pkg = store / 'staging-pkg'
    pkg_python = stale_pkg / 'python'
    pkg_identity = uv_environment(pkg_python)
    (pkg_python / 'lib/python3.13/site-packages/amplifier_web').mkdir(parents=True)
    (pkg_python / 'lib/python3.13/site-packages/amplifier_web/release-source.json').write_text(
        json.dumps({'revision': 'c' * 40})
    )
    bundle_doc = {
        'schema_version': 1, 'product': 'amplifier-unified', 'version': '99.0.0',
        'source': 'c' * 40, 'target': 'windows-x86_64', 'python': 'python/python.exe', 'files': [],
    }
    (stale_pkg / 'bundle.json').write_text(json.dumps(bundle_doc))
    stale_pkg_final = store / ('launcher-99.0.0-' + pkg_identity['digest'][:8])
    stale_pkg.rename(stale_pkg_final)

    # 2. Unrecorded valid classic stale launcher backup in store -> discovered.
    stale_classic = store / 'staging-classic'
    uv_environment(stale_classic)
    classic_dist = stale_classic / 'lib/python3.13/site-packages/amplifier_unified-99.0.0.dist-info'
    (classic_dist / 'METADATA').write_text('Name: amplifier-unified\nVersion: 98.0.0\n')
    classic_identity = generations.bootstrap_identity(stale_classic)
    stale_classic_final = store / ('launcher-98.0.0-' + classic_identity['digest'][:8])
    stale_classic.rename(stale_classic_final)

    # 3. Unsafe / protected siblings that must NEVER be yielded:
    # - launcher-not-used (no explicit proof in KEPT)
    (store / 'launcher-not-used').mkdir()
    # - symlink mimicking launcher-<ver>-<hash>
    outside = tmp_path / 'outside-target'
    outside.mkdir()
    (store / 'launcher-99.0.0-abcdef01').symlink_to(outside, target_is_directory=True)
    # - tampered / mismatched identity hash
    tampered = store / 'launcher-99.0.0-00000000'
    uv_environment(tampered)
    # - unrelated directory
    (store / 'user-notes').mkdir()

    service = SimpleNamespace(launcher=active_python)
    monkeypatch.setattr(refresh, 'TaskService', lambda home: service)
    monkeypatch.setattr(refresh, '_WINDOWS', False)
    (manager.home / 'config/services').mkdir(parents=True)

    items = list(applications._windows_backups(manager.home, current))
    assert sorted(item['path'] for item in items) == sorted([str(stale_pkg_final), str(stale_classic_final)])

    # _settled_backup must be a no-op when KEPT does not exist / does not list the unrecorded item.
    applications._settled_backup(manager.home, items[0])
    assert refresh.read_json(manager.home, refresh.KEPT) is None

    # Unsettled journal must still refuse and protect all backups.
    refresh.write_json(manager.home, refresh.JOURNAL, {'schema': 1, 'done': False, 'previous': str(stale_pkg_final)})
    with pytest.raises(ValueError, match='not settled'):
        list(applications._windows_backups(manager.home, current))


def _packaged_launcher_backup(store, version, revision, *, target='windows-x86_64', extra_file=None, mutate_after=False):
    stage = store / f'staging-{version}-{revision[:8]}'
    py_rel = 'python/python.exe' if target.startswith('windows-') else 'python/bin/python3.13'
    py_path = stage / py_rel
    py_path.parent.mkdir(parents=True)
    py_path.write_bytes(b'owned launcher interpreter fixture')
    py_path.chmod(0o755)
    site_rel = 'python/Lib/site-packages' if target.startswith('windows-') else 'python/lib/python3.13/site-packages'
    dist_rel = f'{site_rel}/amplifier_unified-{version}.dist-info'
    meta_path = stage / dist_rel / 'METADATA'
    meta_path.parent.mkdir(parents=True)
    meta_path.write_text(f'Name: amplifier-unified\nVersion: {version}\n')
    rev_path = stage / site_rel / 'amplifier_web/release-source.json'
    rev_path.parent.mkdir(parents=True)
    rev_path.write_text(json.dumps({'revision': revision}))
    files = []
    for rel in (py_rel, f'{dist_rel}/METADATA', f'{site_rel}/amplifier_web/release-source.json'):
        p = stage / rel
        raw = p.read_bytes()
        mode = 0o755 if rel == py_rel else 0o644
        p.chmod(mode)
        files.append({'path': rel, 'size': len(raw), 'mode': mode, 'sha256': hashlib.sha256(raw).hexdigest()})
    bundle_doc = {
        'schema_version': 1, 'product': 'amplifier-unified', 'version': version,
        'source': revision, 'target': target, 'python': py_rel, 'files': files,
    }
    (stage / 'bundle.json').write_text(json.dumps(bundle_doc))
    identity = generations.bootstrap_identity(stage / 'python')
    final = store / f"launcher-{version}-{identity['digest'][:8]}"
    stage.rename(final)
    if extra_file:
        (final / extra_file).write_text('untracked user file')
    if mutate_after:
        (final / py_rel).write_bytes(b'tampered launcher bytes!')
    return final


async def test_unrecorded_stale_launcher_full_reclaim_lifecycle_and_safety_boundaries(app_manager, monkeypatch, tmp_path):
    from amplifier_web import windows_launcher_refresh as refresh

    manager, current, _ = app_manager
    store = tmp_path / 'installation'
    active_host = store / 'host'
    active_python = active_host / 'python'
    uv_environment(active_python)
    current['bootstrap'] = str(active_python)
    current['runtime'] = str(active_host)
    target = 'linux-aarch64' if os.name != 'nt' else 'windows-x86_64'

    # 1. Valid unrecorded stale launcher -> discovered, qualified, retired, removed.
    valid_orphan = _packaged_launcher_backup(store, '0.145.23', 'a' * 40, target=target)
    # 2. Modified file inside unrecorded launcher -> retained by validate_bundle.
    modified_orphan = _packaged_launcher_backup(store, '0.145.24', 'b' * 40, target=target, mutate_after=True)
    # 3. Extra untracked file inside unrecorded launcher -> retained by validate_bundle.
    untracked_orphan = _packaged_launcher_backup(store, '0.145.25', 'c' * 40, target=target, extra_file='notes.txt')
    # 4. Process-referenced unrecorded launcher -> retained by application-references.
    proc_ref_orphan = _packaged_launcher_backup(store, '0.145.26', 'd' * 40, target=target)
    # 5. Settings-referenced unrecorded launcher -> retained by application-references.
    cfg_ref_orphan = _packaged_launcher_backup(store, '0.145.27', 'e' * 40, target=target)
    # 6. Unrelated directory in store -> never discovered or touched.
    unrelated = store / 'user-notes'
    unrelated.mkdir()
    (unrelated / 'keep.txt').write_text('keep')

    (manager.home / 'config/services').mkdir(parents=True)
    shared = tmp_path / 'shared'
    shared.mkdir(exist_ok=True)
    (shared / 'settings.yaml').write_text(f'tools:\n  - module: pinned\n    source: {cfg_ref_orphan}\n')

    service = SimpleNamespace(launcher=active_python)
    monkeypatch.setattr(refresh, 'TaskService', lambda home: service)
    monkeypatch.setattr(refresh, '_WINDOWS', False)
    monkeypatch.setattr(applications, 'process_text', lambda: str(proc_ref_orphan / 'python/bin/python3.13'))
    monkeypatch.setattr(
        applications, 'candidates',
        lambda mgr, cur: sorted(
            {row['path']: row for row in applications._windows_backups(Path(mgr.home), cur) if Path(row['path']).exists()}.values(),
            key=lambda row: row['path'],
        ),
    )

    # Drain across two batches (5 launcher candidates > MAX_CANDIDATES=4).
    first = await applications.reclaim(manager)
    second = await applications.reclaim(manager)
    assert first['removed'] + second['removed'] == 1
    assert not valid_orphan.exists()
    assert modified_orphan.exists()
    assert untracked_orphan.exists()
    assert proc_ref_orphan.exists()
    assert cfg_ref_orphan.exists()
    assert (unrelated / 'keep.txt').read_text() == 'keep'
    assert active_python.exists()
    assert not list((manager.directory / 'retired').iterdir())


async def test_reclaim_logs_warning_when_reference_snapshot_remains_stale(app_manager, monkeypatch, caplog):
    import logging

    manager, _, _ = app_manager
    folder = packaged(manager, 'a')
    unrelated = manager.home / 'sessions/busy'
    unrelated.mkdir(parents=True)
    state_file = unrelated / 'control-state.json'
    state_file.write_text(json.dumps({'version': 1}))

    original = retention._probe
    counter = 0

    async def always_mutate(action, value, **kwargs):
        nonlocal counter
        res = await original(action, value, **kwargs)
        if action == 'application-processes':
            counter += 1
            state_file.write_text(json.dumps({'version': 1, 'tick': counter}))
        return res

    monkeypatch.setattr(retention, '_probe', always_mutate)
    with caplog.at_level(logging.WARNING, logger='amplifier_web.application_retention'):
        result = await applications.reclaim(manager)
    assert result == {'removed': 0, 'retained': 1}
    assert (folder / 'payload').exists()
    assert any('reference snapshot changed during admission' in rec.getMessage() for rec in caplog.records)


async def test_active_classic_generation_protects_its_release_wheel_until_settled(app_manager, monkeypatch):
    from amplifier_web.app_component_graph import digest, normalized

    manager, current, _ = app_manager
    folder = generations.directory(manager.home, 'e' * 40, 'f' * 32)
    prefix = folder / 'tools/amplifier-unified'
    identity = uv_environment(prefix)
    wheel = folder / 'amplifier_unified-99.0.0-py3-none-any.whl'
    wheel.write_bytes(b'release wheel bytes')
    artifact = {
        'url': 'https://github.com/microsoft/amplifier-unified/releases/download/v99.0.0/' + wheel.name,
        'sha256': hashlib.sha256(wheel.read_bytes()).hexdigest(),
        'path': str(wheel),
    }
    graph = normalized([{'name': 'amplifier-unified', 'version': '99.0.0', 'direct': None}])
    value = {
        'revision': 'e' * 40, 'generation': 'f' * 32, 'version': '99.0.0',
        'installation': identity, 'componentGraph': graph, 'componentDigest': digest(graph),
        'artifact': artifact,
    }
    (folder / 'validated.json').write_text(json.dumps(value))

    # While this generation is active (awaiting launcher refresh), BOTH its prefix AND its release wheel stay protected.
    selected = {'folder': folder, 'prefix': prefix, 'generation': 'f' * 32}
    current.update(runtime=str(prefix), active=selected)
    monkeypatch.setattr(generations, 'active', lambda home: selected)
    result = await applications.reclaim(manager)
    assert result == {'removed': 0, 'retained': 0}
    assert prefix.is_dir() and wheel.is_file()

    # Once launcher refresh settles (active pointer cleared and runtime moved back to stable bootstrap), both are reclaimed.
    current.update(runtime=current['bootstrap'], active=None)
    monkeypatch.setattr(generations, 'active', lambda home: None)
    settled = await applications.reclaim(manager)
    assert settled == {'removed': 2, 'retained': 0}
    assert not prefix.exists() and not wheel.exists()
    assert (folder / 'validated.json').is_file()


async def test_final_process_recheck_protects_json_escaped_windows_path(app_manager, monkeypatch):
    import ntpath
    from amplifier_web import update_retention as retention
    from amplifier_web.app_component_graph import digest, normalized

    manager, current, _ = app_manager
    # 1. Direct unit check with Windows ntpath semantics: JSON-escaped \\ matches candidate path.
    candidate_win = r'C:\Users\Owner\AppData\Local\Amplifier\launcher-0.145.27-12345678'
    escaped_cmdline = '{"python":"c:\\\\users\\\\owner\\\\appdata\\\\local\\\\amplifier\\\\launcher-0.145.27-12345678\\\\python\\\\pythonw.exe"}'
    with monkeypatch.context() as ctx:
        ctx.setattr(retention.os, 'name', 'nt')
        ctx.setattr(retention.os, 'path', ntpath)
        ctx.setattr(applications, 'process_text', lambda: escaped_cmdline)
        assert applications.process_references([candidate_win]) == [candidate_win]

    # 2. End-to-end reclaim(): candidate is unreferenced on initial scan, then a JSON-escaped
    #    command line appears during the final application-processes recheck -> candidate retained.
    folder = generations.directory(manager.home, 'a' * 40, 'e' * 32)
    prefix = folder / 'tools/amplifier-unified'
    identity = uv_environment(prefix)
    graph = normalized([{'name': 'amplifier-unified', 'version': '0.145.27', 'direct': None}])
    (folder / 'validated.json').write_text(json.dumps({
        'revision': 'a' * 40, 'generation': 'e' * 32, 'version': '0.145.27',
        'installation': identity, 'componentGraph': graph, 'componentDigest': digest(graph),
    }))
    current.update(runtime=current['bootstrap'], active=None)
    monkeypatch.setattr(generations, 'active', lambda _home: None)

    escaped_prefix = json.dumps({'python': str(prefix).replace('/', '\\\\') + '\\\\python.exe'})
    real_probe = retention._probe
    async def probe_with_late_escaped_process(operation, values, *, timeout):
        if operation == 'application-processes':
            with monkeypatch.context() as ctx:
                ctx.setattr(retention.os, 'name', 'nt')
                ctx.setattr(retention.os, 'path', ntpath)
                ctx.setattr(applications, 'process_text', lambda: escaped_prefix)
                return applications.process_references(values['paths'])
        return await real_probe(operation, values, timeout=timeout)

    monkeypatch.setattr(retention, '_probe', probe_with_late_escaped_process)
    result = await applications.reclaim(manager)
    assert result == {'removed': 0, 'retained': 1}
    assert prefix.is_dir()
