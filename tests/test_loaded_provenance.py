"""Optional file provenance cannot become a worker readiness dependency."""
import asyncio
import json
import os
import sys
import threading
import time
from contextlib import contextmanager
import hashlib
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from amplifier_web import loaded_provenance, runtime_worker
from amplifier_foundation.session.activation import ActivationGate


def hashes_with_diagnostics(rows):
    """Observe the original refusal without another read or a product change."""
    failures = []
    code = loaded_provenance.hashes.__code__
    fields = ('st_dev', 'st_ino', 'st_size', 'st_mtime_ns', 'st_ctime_ns', 'st_birthtime_ns')

    def trace(frame, event, argument):
        if frame.f_code is not code:
            return None
        if event == 'exception' and len(failures) < 4:
            error = argument[1]
            if isinstance(error, (OSError, ValueError)):
                # These synthetic-file witnesses exclude paths, exception text,
                # source bytes and arbitrary locals. The original hashes call
                # still catches the error and returns its ordinary unknown row.
                values = frame.f_locals
                failure = {'line': frame.f_lineno, 'type': type(error).__name__}
                for name in ('errno', 'winerror'):
                    value = getattr(error, name, None)
                    if type(value) is int:
                        failure[name] = value
                for name in ('before', 'after', 'current'):
                    if name in values:
                        failure[name] = {key: getattr(values[name], key) for key in fields
                                         if hasattr(values[name], key)}
                if isinstance(values.get('data'), bytes):
                    failure['readBytes'] = len(values['data'])
                if type(values.get('total')) is int:
                    failure['totalBytes'] = values['total']
                failures.append(failure)
        return trace

    previous = sys.gettrace()
    try:
        sys.settrace(trace)
        result = loaded_provenance.hashes(rows)
    finally:
        sys.settrace(previous)
    if failures:
        # Pytest abbreviates a list used as an assertion message. Captured
        # stdout retains the complete finite witness from this original call.
        print('SOURCE_HASH_WITNESS ' + json.dumps(failures, sort_keys=True))
    return result, failures


def test_source_hash_uses_real_platform_reader(tmp_path):
    path = tmp_path / 'source.py'
    data = b'VALUE = 1\n'
    path.write_bytes(data)
    rows, failures = hashes_with_diagnostics([{'module': 'source', 'loaded': True, 'origin': str(path)}])
    row = rows[0]
    assert row['fileStatus'] == 'observed', failures
    assert row['currentFileSha256'] == hashlib.sha256(data).hexdigest()
    assert row['importedBytesVerified'] is False


def test_source_hash_observes_unchanged_file_after_metadata_update(tmp_path):
    path = tmp_path / 'updated-source.py'
    data = b'VALUE = 1\n'
    path.write_bytes(data)
    before = path.stat()
    # On NTFS creation and change times need not match. Change the timestamp
    # before inspection; there is no edit during the observed read.
    if os.name == 'nt':
        time.sleep(0.03)
    os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns - 2_000_000_000))
    if os.name == 'nt':
        from amplifier_web.windows_read_files import open_file
        # Independent native metadata control: the old cross-API ctime
        # comparison would refuse this file although neither read mutates it.
        with open_file(path) as stream:
            descriptor = os.fstat(stream.fileno())
        named = path.stat(follow_symlinks=False)
        assert descriptor.st_ctime_ns != named.st_ctime_ns
        assert descriptor.st_birthtime_ns == named.st_birthtime_ns == named.st_ctime_ns
    rows, failures = hashes_with_diagnostics([{'module': 'source', 'loaded': True, 'origin': str(path)}])
    assert rows[0]['fileStatus'] == 'observed', failures
    assert rows[0]['currentFileSha256'] == hashlib.sha256(data).hexdigest()


@pytest.mark.parametrize('changed', [None, 'descriptor:st_ctime_ns', 'descriptor:st_birthtime_ns',
                                     'path:st_birthtime_ns', 'path:st_ino', 'path:st_size', 'path:st_mtime_ns'])
def test_windows_change_time_and_creation_time_are_distinct_witnesses(tmp_path, monkeypatch, changed):
    path = tmp_path / 'source.py'
    data = b'VALUE = 1\n'
    path.write_bytes(data)
    original = os.stat(path)
    fields = {name: getattr(original, name) for name in ('st_mode', 'st_dev', 'st_ino', 'st_size')}
    # CPython 3.13 Windows fstat exposes ChangeTime as ctime; path stat keeps
    # its historical creation-time alias. Both expose creation as birthtime.
    before = SimpleNamespace(**fields, st_mtime_ns=300, st_ctime_ns=200, st_birthtime_ns=100)
    after = SimpleNamespace(**vars(before))
    current = SimpleNamespace(**vars(before))
    current.st_ctime_ns = current.st_birthtime_ns
    if changed:
        location, name = changed.split(':')
        target = after if location == 'descriptor' else current
        setattr(target, name, getattr(target, name) + 1)
    observations = iter([before, after])
    opened = []

    class NamedFile:
        def stat(self, *, follow_symlinks):
            assert follow_symlinks is False
            return current

        def __str__(self):
            return str(path)

    @contextmanager
    def source(origin):
        opened.append(origin)
        with path.open('rb') as stream:
            yield NamedFile(), stream

    monkeypatch.setattr(loaded_provenance, 'source_file', source)
    monkeypatch.setattr(loaded_provenance, 'os', SimpleNamespace(name='nt', fstat=lambda fd: next(observations)))
    rows, failures = hashes_with_diagnostics([{'module': 'source', 'loaded': True, 'origin': str(path)}])
    assert opened == [str(path)]
    if changed:
        assert rows[0]['fileStatus'] == 'unknown' and 'currentFileSha256' not in rows[0]
        assert len(failures) == 1
    else:
        assert rows[0]['fileStatus'] == 'observed', failures
        assert rows[0]['currentFileSha256'] == hashlib.sha256(data).hexdigest()


def test_windows_hashes_use_existing_native_reader_without_posix_flags(tmp_path, monkeypatch):
    from amplifier_web import windows_read_files

    path = tmp_path / 'loaded.py'
    data = b'VALUE = 1\r\n'
    path.write_bytes(data)
    observed = []
    # Keep the real native handle contract on Windows. An ordinary CRT open is
    # only the portable stand-in when this adapter test runs on POSIX.
    selected_reader = windows_read_files.open_file if os.name == 'nt' else lambda path: path.open('rb')
    selected_address = windows_read_files.address if os.name == 'nt' else Path

    @contextmanager
    def native_reader(selected):
        observed.append(('open', selected))
        with selected_reader(selected) as stream:
            yield stream
        observed.append(('closed', selected))

    def address(origin):
        observed.append(('address', origin))
        return selected_address(origin)

    def descriptor_stat(fd):
        result = os.fstat(fd)
        if os.name == 'nt':
            return result
        # The portable stand-in also supplies the Windows creation-time field.
        fields = {key: getattr(result, key) for key in
                  ('st_mode', 'st_dev', 'st_ino', 'st_size', 'st_mtime_ns', 'st_ctime_ns')}
        return SimpleNamespace(**fields, st_birthtime_ns=result.st_ctime_ns)

    if os.name != 'nt':
        # Match path-stat's Windows birthtime without changing real POSIX I/O.
        class NamedPath(type(path)):
            def stat(self, *, follow_symlinks=True):
                result = super().stat(follow_symlinks=follow_symlinks)
                fields = {key: getattr(result, key) for key in
                          ('st_dev', 'st_ino', 'st_size', 'st_mtime_ns', 'st_ctime_ns')}
                return SimpleNamespace(**fields, st_birthtime_ns=result.st_ctime_ns)
        monkeypatch.setattr(loaded_provenance, 'Path', NamedPath)

    # Match Windows: these flags do not merely have value zero; they are absent.
    monkeypatch.setattr(loaded_provenance, 'os', SimpleNamespace(name='nt', fstat=descriptor_stat))
    monkeypatch.setattr(windows_read_files, 'address', address)
    monkeypatch.setattr(windows_read_files, 'open_file', native_reader)
    rows, failures = hashes_with_diagnostics([{'module': 'loaded', 'loaded': True, 'origin': str(path)}])
    row = rows[0]
    assert observed[:2] == [('address', str(path)), ('open', path)]
    assert observed[-1] == ('closed', path)
    assert all(operation == 'address' for operation, _ in observed[2:-1])
    assert row['fileStatus'] == 'observed', failures
    assert row['currentFileSha256'] == hashlib.sha256(data).hexdigest()
    assert row['bytes'] == len(data) and row['importedBytesVerified'] is False


def test_hash_diagnostics_keep_original_refusal_and_do_not_retry(tmp_path, monkeypatch, capsys):
    path = tmp_path / 'private-source.py'
    data = b'private source bytes must stay out of failure evidence'
    path.write_bytes(data)
    opened = []

    @contextmanager
    def refused(selected):
        opened.append(selected)
        with path.open('rb') as stream:
            yield path, stream
        error = PermissionError(13, 'private native error text', str(path))
        error.winerror = 32
        raise error

    monkeypatch.setattr(loaded_provenance, 'source_file', refused)
    previous = sys.gettrace()
    rows, failures = hashes_with_diagnostics([{'module': 'source', 'loaded': True, 'origin': str(path)}])
    assert sys.gettrace() is previous
    assert opened == [str(path)]
    assert rows[0]['fileStatus'] == 'unknown' and 'currentFileSha256' not in rows[0]
    assert len(failures) == 1
    assert failures[0]['type'] == 'PermissionError'
    assert failures[0]['errno'] == 13 and failures[0]['winerror'] == 32
    assert failures[0]['before'] == failures[0]['after']
    assert failures[0]['readBytes'] == failures[0]['totalBytes'] == len(data)
    assert 'current' not in failures[0]
    encoded = json.dumps(failures)
    assert str(path) not in encoded and data.decode() not in encoded
    assert 'private native error text' not in encoded
    output = capsys.readouterr().out
    assert output == 'SOURCE_HASH_WITNESS ' + json.dumps(failures, sort_keys=True) + '\n'
    assert len(output) < 4096


def test_hash_diagnostics_capture_different_path_identity_without_second_open(tmp_path, monkeypatch):
    path, different = tmp_path / 'source.py', tmp_path / 'different.py'
    path.write_bytes(b'original')
    different.write_bytes(b'different bytes')
    opened = []

    @contextmanager
    def changed(selected):
        opened.append(selected)
        with path.open('rb') as stream:
            yield different, stream

    monkeypatch.setattr(loaded_provenance, 'source_file', changed)
    rows, failures = hashes_with_diagnostics([{'module': 'source', 'loaded': True, 'origin': str(path)}])
    assert opened == [str(path)]
    assert rows[0]['fileStatus'] == 'unknown' and 'currentFileSha256' not in rows[0]
    assert len(failures) == 1 and failures[0]['type'] == 'ValueError'
    assert failures[0]['before'] == failures[0]['after']
    assert failures[0]['current']['st_size'] != failures[0]['after']['st_size']


async def test_windows_native_reader_refusal_preserves_loaded_identity(tmp_path, monkeypatch):
    from amplifier_web import windows_read_files

    path = tmp_path / 'refused.py'
    module = ModuleType('refused_windows_source')
    module.__file__ = str(path)
    monkeypatch.setitem(sys.modules, module.__name__, module)
    monkeypatch.setattr(loaded_provenance, 'os', SimpleNamespace(name='nt', fstat=os.fstat))
    monkeypatch.setattr(windows_read_files, 'address', lambda value: Path(value))
    refused = Mock(side_effect=PermissionError('reparse or changed file'))
    monkeypatch.setattr(windows_read_files, 'open_file', refused)
    result = await loaded_provenance.observe(None, [module.__name__])
    row = next(row for row in result['modules'] if row['module'] == module.__name__)
    assert result['status'] == 'observed' and result['identityStable'] is True
    assert row['loaded'] is True and row['origin'] == str(path)
    assert row['fileStatus'] == 'unknown' and 'currentFileSha256' not in row
    assert row['importedBytesVerified'] is False
    assert refused.called


def test_windows_path_refusal_does_not_open_or_resolve(tmp_path, monkeypatch):
    from amplifier_web import windows_read_files

    monkeypatch.setattr(loaded_provenance, 'os', SimpleNamespace(name='nt', fstat=os.fstat))
    monkeypatch.setattr(windows_read_files, 'address', Mock(side_effect=ValueError('namespace alias')))
    opened = Mock(side_effect=AssertionError('Rejected address must not be opened'))
    monkeypatch.setattr(windows_read_files, 'open_file', opened)
    monkeypatch.setattr(Path, 'resolve', Mock(side_effect=AssertionError('Do not resolve before validation')))
    row = loaded_provenance.hashes([{'module': 'loaded', 'loaded': True, 'origin': 'unsafe-source'}])[0]
    assert row['fileStatus'] == 'unknown' and 'currentFileSha256' not in row
    opened.assert_not_called()


def test_windows_post_read_refusal_still_consumes_byte_budget(tmp_path, monkeypatch):
    from amplifier_web import windows_read_files

    path = tmp_path / 'changed.py'
    path.write_bytes(b'VALUE = 1\n')
    opened = []

    @contextmanager
    def changed_file(selected):
        opened.append(selected)
        with selected.open('rb') as stream:
            yield stream
        raise PermissionError('Native identity changed after reading')

    monkeypatch.setattr(loaded_provenance, 'os', SimpleNamespace(name='nt', fstat=os.fstat))
    monkeypatch.setattr(loaded_provenance, 'MAX_TOTAL', path.stat().st_size)
    monkeypatch.setattr(windows_read_files, 'address', lambda value: Path(value))
    monkeypatch.setattr(windows_read_files, 'open_file', changed_file)
    rows = loaded_provenance.hashes([{'module': name, 'loaded': True, 'origin': str(path)}
                                     for name in ('first', 'second')])
    assert opened == [path]
    assert all(row['fileStatus'] == 'unknown' and 'currentFileSha256' not in row for row in rows)


def test_mount_snapshot_only_reads_bounded_in_memory_identities(tmp_path, monkeypatch):
    module = ModuleType('mount_identity_fixture')
    module.__file__ = str(tmp_path / 'unread.py')
    monkeypatch.setitem(sys.modules, module.__name__, module)
    tool = type('MountedTool', (), {'__module__': module.__name__})()
    seen = []

    class ManyEmptyMounts(dict):
        def items(self):
            for index in range(10_000):
                seen.append(index)
                yield str(index), None

    coordinator = SimpleNamespace(get=lambda name: {'fixture': tool} if name == 'tools'
                                 else ManyEmptyMounts() if name == 'providers' else None)
    session = SimpleNamespace(session_id='mounted-chat', coordinator=coordinator)
    monkeypatch.setattr(loaded_provenance, 'hashes', Mock(side_effect=AssertionError('No mount hashing')))
    monkeypatch.setattr(loaded_provenance.os, 'open', Mock(side_effect=AssertionError('No mount file reads')))
    value = loaded_provenance.capture_mount(session)
    row = next(row for row in value['modules'] if row['module'] == module.__name__)
    assert row == {'module': module.__name__, 'loaded': True, 'origin': module.__file__,
                   'fileStatus': 'unknown', 'importedBytesVerified': False}
    assert len(seen) <= loaded_provenance.MAX_MODULES + 1
    assert value['mounted'] and value['identityStable'] and value['runtimeSessionId'] == 'mounted-chat'
    assert len(value['modules']) <= loaded_provenance.MAX_MODULES
    assert len(value['mounts']) <= loaded_provenance.MAX_MODULES
    assert 'not inspected' in ' '.join(value['limitations'])
    json.dumps(value)  # private module/mount objects must not escape


async def test_worker_ready_does_not_wait_for_slow_provenance_hashing(tmp_path, monkeypatch):
    events, entered, release = [], threading.Event(), threading.Event()
    runtime = SimpleNamespace(session_id='ready-before-hashing')
    coordinator = SimpleNamespace(session_state={}, get=lambda name: {} if name in {'providers', 'tools'} else None,
                                  register_capability=Mock(), get_capability=lambda name: None)

    async def execute(_):
        await asyncio.Future()

    session = SimpleNamespace(session_id=runtime.session_id, coordinator=coordinator, execute=execute)
    controls = SimpleNamespace(capacity=SimpleNamespace(guard=AsyncMock()), restore=AsyncMock(), persist=Mock())
    monkeypatch.setattr('amplifier_web.runtime_bootstrap.bootstrap_app_package', lambda: None)
    monkeypatch.setattr('amplifier_web.host.config.app_home', lambda: tmp_path / 'home')
    monkeypatch.setattr('amplifier_web.worker_diagnostics.StartupCapture', Mock)
    monkeypatch.setattr('amplifier_web.host.session.prepare_manager', AsyncMock(return_value=(session, runtime, {})))
    monkeypatch.setattr('amplifier_web.runtime_qualification.active_install_overrides', lambda *args, **kwargs: None)
    monkeypatch.setattr('amplifier_web.history_revision.recover_pending', lambda *args: None)
    def make_controls(session_arg, runtime_arg, telemetry, *, preserve_configuration, tool_invocation):
        assert session_arg is session
        assert runtime_arg is runtime
        assert preserve_configuration is False
        assert tool_invocation == worker.tool_invocation
        return controls
    monkeypatch.setattr('amplifier_web.runtime_controls.RuntimeControls', make_controls)
    install_access = AsyncMock()
    monkeypatch.setattr('amplifier_web.app_guidance.install_app_access', install_access)
    monkeypatch.setattr('amplifier_web.host.naming.LiveSessionNaming', lambda *args: None)
    monkeypatch.setattr('amplifier_web.shared_state.configuration_stamp', lambda *args, **kwargs: ())
    monkeypatch.setattr('amplifier_web.support_diagnostics.runtime_versions', lambda: {})
    monkeypatch.setitem(sys.modules, 'amplifier_module_loop_live.runtime', SimpleNamespace(Runtime=lambda **kwargs: runtime))
    monkeypatch.setattr(runtime_worker, 'publish', events.append)

    def slow_hashes(rows):
        entered.set()
        assert release.wait(5), 'test must release the synthetic blocked file read'
        return [{**row, 'fileStatus': 'unknown', 'importedBytesVerified': False} for row in rows]

    monkeypatch.setattr(loaded_provenance, 'hashes', slow_hashes)
    # Exercise the production timeout path without spending six seconds in a test.
    monkeypatch.setattr(loaded_provenance, 'MAX_SECONDS', .05)
    worker = runtime_worker.Worker()
    worker.shared_store = worker.shared_handle = SimpleNamespace(owner={
        'hostname': 'fixture-host', 'app': 'amplifier-unified', 'pid': os.getpid(),
        'acquisition_id': 'fixture-acquisition'})
    worker.shared_store_stamp = lambda *args: ()
    worker.activation_gate = ActivationGate()
    worker.preparation_progress = AsyncMock()
    worker.install_collaboration_checkpoint = Mock()
    worker.history_stamp = lambda: ()
    worker.ownership.register = AsyncMock()
    # The lightweight provenance coordinator has no native tool mounts.
    # Desktop sponsorship is outside this readiness/explicit-role probe.
    monkeypatch.setattr(worker.computer_episodes, 'install', Mock())
    try:
        await asyncio.wait_for(worker.start({'id': runtime.session_id, 'workspace': str(tmp_path)},
                                           raise_errors=True, recover_bundle=False), 1)
        assert any(event.get('type') == 'runtime.ready' for event in events)
        worker.ownership.register.assert_awaited_once()
        assert install_access.await_args.args[0] is coordinator
        assert install_access.await_args.kwargs == {'execution_role': 'root'}
        assert not entered.is_set(), 'readiness must not even schedule provenance file hashing'
        assert all(row['fileStatus'] == 'unknown' for row in worker.provenance_mount['modules'])
        assert not any('currentFileSha256' in row for row in worker.provenance_mount['modules'])
        await asyncio.wait_for(worker.command({'op': 'dependencies', 'id': 'explicit-provenance',
                                              'provenance': True, 'modules': ['json']}), 1)
        assert entered.is_set(), 'an explicit inspection must attempt current file evidence'
        reply = next(row for row in events if row.get('id') == 'explicit-provenance')
        assert 'error' not in reply
        assert all(row['fileStatus'] == 'unknown' for row in reply['result']['modules'])
        assert not any('fileObservedAtMount' in row or 'changedSinceMount' in row
                       for row in reply['result']['modules'])
    finally:
        release.set()
        if worker.execution:
            worker.execution.cancel()
            await asyncio.gather(worker.execution, return_exceptions=True)
