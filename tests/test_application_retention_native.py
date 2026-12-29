"""Real native observations; no task registration or installed app changes."""
import os
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import uuid

import pytest

pytestmark = pytest.mark.skipif(os.name != 'nt', reason='Requires native Windows process and private-file APIs')


def test_current_account_observer_sees_real_child_before_removal():
    from amplifier_web.application_retention import _own_windows_pids, process_references
    marker = 'amplifier-retention-' + uuid.uuid4().hex
    process = subprocess.Popen([sys.executable, '-I', '-S', '-B', '-c', 'import time;time.sleep(90)', marker],
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        creationflags=subprocess.CREATE_NO_WINDOW)
    try:
        assert os.getpid() in _own_windows_pids()
        assert process.pid in _own_windows_pids()
        assert process_references([marker]) == [marker]
        assert process.poll() is None  # The observer never uses os.kill(pid, 0).
    finally:
        process.terminate()
        process.wait(timeout=10)


def test_query_only_native_reader_resolves_missing_cim_fields_for_real_child():
    from amplifier_web.application_retention import _windows_process_text
    marker = 'amplifier-native-arguments-' + uuid.uuid4().hex
    process = subprocess.Popen([sys.executable, '-I', '-S', '-B', '-c', 'import time;time.sleep(90)', marker],
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        creationflags=subprocess.CREATE_NO_WINDOW)
    try:
        # Only the CIM omission is supplied. Native identity and command line
        # come from the actual child handle with no privileged access or mocks.
        observed = _windows_process_text(json.dumps({'values': [], 'seen': [process.pid], 'missing': [{
            'pid': process.pid, 'name': 'python.exe', 'missingImage': True, 'missingCommand': True}]}), pids=[process.pid])
        assert marker in observed
        assert Path(sys._base_executable).name.lower() in observed.lower()
        assert process.poll() is None
    finally:
        process.terminate()
        process.wait(timeout=10)


def test_private_pointer_repair_keeps_exact_corrupt_bytes_as_data():
    from amplifier_web import application_generations as generations
    from tests.fixtures.manual_app_handoff_native import canonical_temp, token_user_default_owner
    with token_user_default_owner():
        root = Path(tempfile.mkdtemp(prefix='amplifier-binding-', dir=canonical_temp()))
        try:
            assert generations.binding_bytes(root) is None
            original = b'incomplete historical pointer\xff'
            generations.replace_binding(root, None, original)
            assert generations.binding_bytes(root) == original
            with pytest.raises(generations.BindingChanged):
                generations.replace_binding(root, b'changed', None)
            generations.replace_binding(root, original, None)
            assert generations.binding_bytes(root) is None
            generations.replace_binding(root, None, original)
            assert generations.binding_bytes(root) == original
        finally:
            shutil.rmtree(root)


def _make_native_packaged_launcher(store, version, revision, *, target, readonly=False, extra_file=None):
    import hashlib
    import stat
    from amplifier_web import application_generations as generations

    stage = store / f'staging-{version}'
    py_rel = 'python/python.exe'
    py_path = stage / py_rel
    py_path.parent.mkdir(parents=True)
    py_path.write_bytes(b'owned native windows interpreter fixture')
    site_rel = 'python/Lib/site-packages'
    dist_rel = f'{site_rel}/amplifier_unified-{version}.dist-info'
    meta_path = stage / dist_rel / 'METADATA'
    meta_path.parent.mkdir(parents=True)
    meta_path.write_text(f'Name: amplifier-unified\nVersion: {version}\n', encoding='utf-8')
    rev_path = stage / site_rel / 'amplifier_web/release-source.json'
    rev_path.parent.mkdir(parents=True)
    rev_path.write_text(json.dumps({'revision': revision}), encoding='utf-8')
    rel_list = [py_rel, f'{dist_rel}/METADATA', f'{site_rel}/amplifier_web/release-source.json']
    if readonly:
        ro_rel = 'python/readonly.dat'
        (stage / ro_rel).write_bytes(b'readonly bundle member')
        rel_list.append(ro_rel)
    files = []
    for rel in rel_list:
        raw = (stage / rel).read_bytes()
        files.append({'path': rel, 'size': len(raw), 'mode': 0o644, 'sha256': hashlib.sha256(raw).hexdigest()})
    (stage / 'bundle.json').write_text(json.dumps({
        'schema_version': 1, 'product': 'amplifier-unified', 'version': version,
        'source': revision, 'target': target, 'python': py_rel, 'files': files,
    }), encoding='utf-8')
    if readonly:
        os.chmod(stage / 'python/readonly.dat', stat.S_IREAD)
    identity = generations.bootstrap_identity(stage / 'python')
    final = store / f"launcher-{version}-{identity['digest'][:8]}"
    stage.rename(final)
    if extra_file:
        (final / extra_file).write_text('keep user file', encoding='utf-8')
    return final


def test_native_windows_reclaim_retires_and_removes_stale_launchers_with_private_receipts_and_preserved_lock(monkeypatch):
    """End-to-end native Windows reclaim: real write_private, real FileLock preserve_lock_file,
    real NTFS directory witnesses, real WindowsOwnedProcess probes, and read-only cleanup."""
    import asyncio
    import stat
    from types import SimpleNamespace
    from amplifier_web import (
        application_retention as applications,
        windows_consumer_payload as payload,
        windows_files,
        windows_launcher_refresh as refresh,
    )
    from tests.fixtures.manual_app_handoff_native import canonical_temp, token_user_default_owner

    with token_user_default_owner():
        root = Path(tempfile.mkdtemp(prefix='amplifier-retention-native-', dir=canonical_temp()))
        try:
            store = root / 'store'
            store.mkdir()
            home = store / 'app'
            shared = root / 'shared'
            shared.mkdir()
            with windows_files.directory(home / 'config/services', owned_root=home, create=True):
                pass
            with windows_files.directory(home / 'updates', owned_root=home, create=True):
                pass

            active_host = store / 'host'
            active_python = active_host / 'python'
            (active_python / 'Lib/site-packages/amplifier_unified-99.9.0.dist-info').mkdir(parents=True)
            (active_python / 'Lib/site-packages/amplifier_unified-99.9.0.dist-info/METADATA').write_text(
                'Name: amplifier-unified\nVersion: 99.9.0\n', encoding='utf-8',
            )

            target = payload.target()
            recorded_stale = _make_native_packaged_launcher(store, '99.0.0', 'a' * 40, target=target, readonly=True)
            unrecorded_stale = _make_native_packaged_launcher(store, '98.0.0', 'b' * 40, target=target)
            tampered_stale = _make_native_packaged_launcher(store, '97.0.0', 'c' * 40, target=target, extra_file='notes.txt')

            refresh.write_json(home, refresh.KEPT, {'schema': 1, 'paths': [str(recorded_stale)]})
            monkeypatch.setenv('AMPLIFIER_HOME', str(shared))
            monkeypatch.setattr(refresh, 'TaskService', lambda h: SimpleNamespace(launcher=active_python))

            async def observed(_):
                return {'active': None, 'runtime': str(active_host), 'bootstrap': str(active_python.resolve())}

            monkeypatch.setattr(applications, '_current', observed)

            async def run_reclaim():
                lifecycle, lock = asyncio.Lock(), asyncio.Lock()
                manager = SimpleNamespace(
                    home=home,
                    directory=home / 'updates',
                    lock=lock,
                    service=SimpleNamespace(state={'updates': {}, 'sessions': []}, runtime_lifecycle=lambda: lifecycle),
                    awaiting_restart=lambda: False,
                    closed=False,
                )
                return await applications.reclaim(manager)

            result = asyncio.run(run_reclaim())
            assert result == {'removed': 2, 'retained': 1}
            assert not recorded_stale.exists()
            assert not unrecorded_stale.exists()
            assert tampered_stale.exists()
            assert active_python.exists()
            assert (home / 'config/services' / refresh.LOCK).is_file()
            assert refresh.read_json(home, refresh.KEPT) == {'schema': 1, 'paths': []}
            retired = home / 'updates/retired'
            assert not retired.exists() or list(retired.iterdir()) == []
        finally:
            def _unseal_cleanup(func, path, exc):
                if isinstance(exc, PermissionError):
                    os.chmod(path, stat.S_IWRITE)
                    func(path)
                else:
                    raise exc
            shutil.rmtree(root, onexc=_unseal_cleanup)
