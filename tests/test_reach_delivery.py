import hashlib
import io
import json
from pathlib import Path
import tarfile
from types import SimpleNamespace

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


def packaged_runtime(tmp_path, monkeypatch):
    from amplifier_web import consumer_composition as composition, consumer_updates
    package, release, _, path = selection(tmp_path, monkeypatch)
    folder = tmp_path / 'qualified-payload'
    archive = folder / composition.REACH_ARCHIVE
    archive.parent.mkdir(parents=True)
    archive.write_bytes(package.read_bytes())
    row = release['platforms'][reach_bootstrap.platform_key()]
    target = next(target for target, platform in composition.REACH_PLATFORMS.items()
                  if platform == reach_bootstrap.platform_key())
    record = {'selectionSha256': hashlib.sha256(path.read_bytes()).hexdigest(),
              'version': release['version'], 'sourceRevision': release['source_revision'],
              'platform': reach_bootstrap.platform_key(),
              'archive': {'path': composition.REACH_ARCHIVE, 'sha256': row['sha256'], 'size': row['bytes']}}
    runtime = SimpleNamespace(folder=folder, manifest={'target': target, 'build_inputs': {'reach': record},
                              'files': [{**record['archive'], 'mode': 0o644}]})
    monkeypatch.setattr(consumer_updates, 'running_runtime', lambda: runtime)
    monkeypatch.setattr(reach_bootstrap, 'cache_directory', lambda: tmp_path / 'callers')
    monkeypatch.setattr(reach_bootstrap, 'urlopen', lambda *a, **k: pytest.fail('packaged caller must stay offline'))
    return archive, runtime


async def test_first_packaged_caller_extracts_exact_local_archive_without_network_or_helper(tmp_path, monkeypatch):
    archive, runtime = packaged_runtime(tmp_path, monkeypatch)
    before = archive.read_bytes()
    executable = Path(await reach_delivery.ensure_caller())
    assert executable.read_bytes() == b'#!/bin/sh\nprintf "fixture"\n'
    assert await reach_delivery.ensure_caller() == str(executable)
    assert archive.read_bytes() == before
    assert not list(tmp_path.rglob('.amplifier-reach-stage-*'))


@pytest.mark.parametrize('change', ['missing', 'bytes', 'size', 'selection', 'source', 'platform', 'inventory', 'link'])
async def test_invalid_packaged_input_preserves_original_and_never_downloads(tmp_path, monkeypatch, change):
    archive, runtime = packaged_runtime(tmp_path, monkeypatch)
    record = runtime.manifest['build_inputs']['reach']
    if change == 'missing':
        archive.unlink()
    elif change == 'bytes':
        archive.write_bytes(b'x' * archive.stat().st_size)
    elif change == 'size':
        archive.write_bytes(b'x')
    elif change == 'selection':
        record['selectionSha256'] = 'b' * 64
    elif change == 'source':
        record['sourceRevision'] = 'b' * 40
    elif change == 'platform':
        record['platform'] = 'other'
    elif change == 'inventory':
        runtime.manifest['files'] = []
    elif change == 'link':
        moved = archive.with_name('kept-original')
        archive.rename(moved)
        archive.symlink_to(moved)
    before = {str(p): p.read_bytes() for p in tmp_path.rglob('*') if p.is_file()}
    with pytest.raises(AppError) as failed:
        await reach_delivery.ensure_caller()
    assert failed.value.code == 'computer_package_invalid'
    assert 'connection' not in str(failed.value).lower()
    assert 'Repair this Amplifier installation' in str(failed.value)
    assert before == {str(p): p.read_bytes() for p in tmp_path.rglob('*') if p.is_file()}
    assert not list((tmp_path / 'callers').glob('*/installation.json'))


async def test_invalid_installation_qualification_never_becomes_developer_download(tmp_path, monkeypatch):
    from amplifier_web import consumer_updates
    packaged_runtime(tmp_path, monkeypatch)
    def invalid():
        raise ValueError('serving interpreter differs')
    monkeypatch.setattr(consumer_updates, 'running_runtime', invalid)
    with pytest.raises(AppError, match='Repair this Amplifier installation'):
        await reach_delivery.ensure_caller()
