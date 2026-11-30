import hashlib
import io
import json
from pathlib import Path
import tarfile

import pytest

from amplifier_web import reach_bootstrap, reach_delivery
from amplifier_web.errors import AppError


def selection(tmp_path, monkeypatch):
    root = tmp_path / 'installed' / 'amplifier_web'
    (root / 'component_delivery').mkdir(parents=True)
    monkeypatch.setattr(reach_delivery, '__file__', str(root / 'reach_delivery.py'))
    package = tmp_path / 'frozen.tar.gz'
    with tarfile.open(package, 'w:gz') as archive:
        member = tarfile.TarInfo('amplifier-reach/amplifier-reach')
        body = b'#!/bin/sh\nprintf "fixture"\n'
        member.mode, member.size = 0o755, len(body)
        archive.addfile(member, io.BytesIO(body))
    release = {'schema': 1, 'version': '0.3.0', 'source_revision': 'a' * 40, 'platforms': {
        reach_bootstrap.platform_key(): {'url': 'https://example.test/frozen.tar.gz',
            'sha256': hashlib.sha256(package.read_bytes()).hexdigest(), 'bytes': package.stat().st_size,
            'executable': 'amplifier-reach/amplifier-reach'}}}
    manifest = {'schema': 1, 'kind': 'amplifier-reach-caller', 'source': {'revision': 'a' * 40},
        'bootstrap': {'sha256': hashlib.sha256(Path(reach_bootstrap.__file__).read_bytes()).hexdigest()},
        'release': release}
    path = root / 'component_delivery' / 'reach.json'
    path.write_text(json.dumps(manifest))
    return package, release, manifest, path


def test_packaged_selection_verifies_bootstrap_and_source(tmp_path, monkeypatch):
    _, release, manifest, path = selection(tmp_path, monkeypatch)
    assert reach_delivery.selected_release() == release
    manifest['bootstrap']['sha256'] = '0' * 64
    path.write_text(json.dumps(manifest))
    with pytest.raises(AppError, match='could not be verified'):
        reach_delivery.selected_release()


def test_release_source_cannot_drift_from_selected_component(tmp_path, monkeypatch):
    _, _, manifest, path = selection(tmp_path, monkeypatch)
    manifest['source']['revision'] = 'b' * 40
    path.write_text(json.dumps(manifest))
    with pytest.raises(AppError, match='could not be verified'):
        reach_delivery.selected_release()


def test_offline_native_preassembly_is_reused_without_startup(tmp_path, monkeypatch):
    package, release, _, _ = selection(tmp_path, monkeypatch)
    cache = tmp_path / 'callers'
    monkeypatch.setattr(reach_bootstrap, 'cache_directory', lambda: cache)
    monkeypatch.setattr(reach_bootstrap, 'urlopen', lambda *a, **k: pytest.fail('unexpected network'))
    assert reach_delivery.prepared_caller() is None
    result = reach_bootstrap.install(release, asset=package)
    assert reach_delivery.prepared_caller() == result['executable']
    Path(result['executable']).write_text('modified by another owner')
    assert reach_delivery.prepared_caller() is None
    assert Path(result['executable']).read_text() == 'modified by another owner'


async def test_changed_cached_caller_reports_repair_without_download_retry(tmp_path, monkeypatch):
    package, release, _, _ = selection(tmp_path, monkeypatch)
    cache = tmp_path / 'callers'
    monkeypatch.setattr(reach_bootstrap, 'cache_directory', lambda: cache)
    installed = reach_bootstrap.install(release, asset=package)
    executable = Path(installed['executable'])
    executable.write_text('preserve this changed caller')
    monkeypatch.setattr(reach_bootstrap, 'urlopen', lambda *a, **k: pytest.fail('cache failure must precede download'))

    with pytest.raises(AppError, match='cached caller is incomplete or changed; preserve it before repair') as failed:
        await reach_delivery.ensure_caller()

    assert failed.value.code == 'computer_package_invalid'
    assert 'download connection' not in str(failed.value)
    assert executable.read_text() == 'preserve this changed caller'


async def test_download_failure_keeps_connection_recovery_direction(tmp_path, monkeypatch):
    selection(tmp_path, monkeypatch)

    def offline(*args, **kwargs):
        raise OSError('offline')

    monkeypatch.setattr(reach_bootstrap, 'install', offline)
    with pytest.raises(AppError, match='Check the download connection and try again') as failed:
        await reach_delivery.ensure_caller()
    assert failed.value.code == 'computer_install_failed'
