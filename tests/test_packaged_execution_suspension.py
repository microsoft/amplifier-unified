"""Installed package lifetime through the existing pause and replacement owners."""
import json
import os
from pathlib import Path
from types import SimpleNamespace

import pytest

from amplifier_web import execution_suspension as saved
from amplifier_web import application_retention, consumer_updates
from test_consumer_updates import stage
from test_consumer_installation import delivery


def keep(home, binding, *, state='requested'):
    value = {'version': 1, 'state': state, 'epoch': 'maintenance',
             'sessionId': 'original', 'revision': 1, 'interruptionRevision': 0,
             'runtime': binding, 'children': []}
    if state in {'checkpointed', 'paused', 'claimed'}:
        value.update(frame={}, envelope={'session_id': 'original', 'epoch': 'maintenance',
                                        'turn': {'continuation': {}}})
    saved.save(home, 'original', value, lambda: None)
    return value


async def test_binding_reuses_verified_inventory_and_receipt_owner(tmp_path, monkeypatch):
    home, candidate, _, _ = await stage(tmp_path)
    runtime = consumer_updates.selected_runtime(candidate['folder'], candidate)
    monkeypatch.setattr(consumer_updates, 'load_runtime', lambda *a, **k: pytest.fail('Repeated payload scan'))
    binding = saved.packaged_binding(home, runtime)
    assert binding == saved.packaged_binding(home, runtime)
    assert binding['folder'] == str(runtime.folder)
    assert binding['manifestSha256'] == runtime.sha256
    with pytest.raises(ValueError, match='another installation'):
        saved.packaged_binding(tmp_path / 'different-home', runtime)
    # Environment alone is never a package owner.
    with pytest.raises((ValueError, OSError)):
        saved.packaged_binding(home, SimpleNamespace(folder=tmp_path / 'unowned', sha256=runtime.sha256))


@pytest.mark.skipif(os.name == 'nt', reason='Actual POSIX installer baseline; Windows uses native private receipts')
async def test_installer_baseline_keeps_original_identity_without_a_component_generation(tmp_path, delivery):
    from test_consumer_installation import install
    from amplifier_web.consumer_installation import baseline_runtime, RECORD
    root, _ = await install(tmp_path, delivery)
    home = root / 'app'
    runtime = baseline_runtime(home)
    binding = saved.packaged_binding(home, runtime)
    keep(home, binding, state='paused')
    assert not (home / 'updates/releases').exists()
    assert saved.verify_packaged_runtime(home, binding).folder == root / 'bootstrap'
    record = json.loads((root / RECORD).read_bytes())
    record['componentDigest'] = 'f' * 64
    (root / RECORD).write_text(json.dumps(record))
    with pytest.raises(ValueError):
        saved.verify_packaged_runtime(home, binding)
    with pytest.raises(ValueError, match='Paused work'):
        saved.require_package_unused(home, root / 'bootstrap')


@pytest.mark.parametrize('phase', ['requested', 'checkpointed', 'paused', 'claimed', 'completed', 'cancelled'])
async def test_existing_retention_scan_keeps_only_live_continuation_and_tracks_changes(tmp_path, monkeypatch, phase):
    from amplifier_web.runtime_environment_retention import references_unchanged
    home, candidate, _, _ = await stage(tmp_path)
    runtime = consumer_updates.selected_runtime(candidate['folder'], candidate)
    binding = saved.packaged_binding(home, runtime)
    record = keep(home, binding, state=phase)
    monkeypatch.setattr(application_retention, 'process_text', lambda: '')
    calls = []
    original = saved.stable_bytes
    def read(path, **options):
        calls.append(path)
        return original(path, **options)
    monkeypatch.setattr(saved, 'stable_bytes', read)
    snapshot = application_retention.references(home, [], [str(runtime.folder)])
    assert calls == [saved.path(home, 'original')]  # One bounded read, not one per package.
    retained = phase in saved.RETAINED
    assert snapshot['protected'] == ([str(runtime.folder)] if retained else [])
    assert references_unchanged(snapshot)
    assert saved.generation_references(home) == set()
    assert saved.packaged_references(home) == ({runtime.folder} if retained else set())
    if retained:
        with pytest.raises(ValueError, match='Paused work'):
            saved.require_package_unused(home, runtime.folder)
    else:
        saved.require_package_unused(home, runtime.folder)
    saved.save(home, 'original', {**record, 'revision': 2, 'state': 'completed'}, lambda: None)
    assert not references_unchanged(snapshot)
    assert not application_retention.references(home, [], [str(runtime.folder)])['protected']
    saved.require_package_unused(home, runtime.folder)


@pytest.mark.parametrize('tamper', ['unknown-kind', 'relative-folder', 'traversal-folder', 'duplicate-field'])
async def test_malformed_saved_package_never_authorizes_cleanup(tmp_path, monkeypatch, tamper):
    home, candidate, _, _ = await stage(tmp_path)
    runtime = consumer_updates.selected_runtime(candidate['folder'], candidate)
    binding = saved.packaged_binding(home, runtime)
    record = keep(home, binding)
    if tamper == 'unknown-kind':
        record['runtime']['kind'] = 'future-owner'
    elif tamper == 'relative-folder':
        record['runtime']['folder'] = 'payload'
    elif tamper == 'traversal-folder':
        record['runtime']['folder'] = str(runtime.folder) + '/../other'
    raw = json.dumps({saved.FIELD: record})
    if tamper == 'duplicate-field':
        raw = raw[:-1] + ',"executionSuspension":null}'
    saved.path(home, 'original').write_text(raw)
    monkeypatch.setattr(application_retention, 'process_text', lambda: '')
    with pytest.raises(ValueError):
        application_retention.references(home, [], [str(runtime.folder)])
    with pytest.raises(ValueError):
        saved.require_package_unused(home, runtime.folder)


async def test_exact_package_survives_pointer_advance_and_rejects_changed_original(tmp_path):
    home, candidate, _, _ = await stage(tmp_path)
    runtime = consumer_updates.selected_runtime(candidate['folder'], candidate)
    binding = saved.packaged_binding(home, runtime)
    keep(home, binding, state='paused')
    (home / 'updates/application-active.json').write_text('{"newer":"selection"}')
    assert saved.verify_packaged_runtime(home, binding).folder == runtime.folder
    # Retention still keeps a damaged original; it does not silently choose new bytes.
    runtime.python.write_text('different')
    with pytest.raises(ValueError):
        saved.verify_packaged_runtime(home, binding)
    assert saved.packaged_references(home) == {runtime.folder}


@pytest.mark.parametrize('platform', ['posix', 'windows', 'windows-late-pause'])
async def test_shared_payload_swap_refuses_dormant_continuation_before_any_replacement(tmp_path, platform):
    root, home = tmp_path / 'installation', tmp_path / 'home'
    folder = root / ('bootstrap' if platform == 'posix' else 'host')
    folder.mkdir(parents=True)
    binding = {'kind': 'packaged', 'folder': str(folder),
               'manifestSha256': 'a' * 64, 'qualificationSha256': 'b' * 64}
    if platform != 'windows-late-pause':
        keep(home, binding, state='paused')
    marker = folder / 'original'
    marker.write_bytes(b'unchanged')
    if platform == 'posix':
        from amplifier_web.consumer_installation import _replace_payload
        with pytest.raises(ValueError, match='Paused work'):
            _replace_payload(root, 'operation', {}, home)
    else:
        from amplifier_web.windows_launcher_refresh import _refresh_payload
        async def stopped():
            if platform == 'windows-late-pause':
                keep(home, binding, state='paused')
        with pytest.raises(ValueError, match='Paused work'):
            await _refresh_payload(SimpleNamespace(launcher=folder / 'python'), home,
                {'validated': {'consumerBundle': {}}, 'setup': True}, root / 'old', root,
                {}, None, stopped, {})
    assert marker.read_bytes() == b'unchanged' and not (root / 'old').exists()


def test_windows_idle_refresh_waits_for_paused_owner_without_disk_scan(tmp_path, monkeypatch):
    from amplifier_web.windows_launcher_follow import _idle
    import asyncio
    manager = SimpleNamespace(closed=False, app_busy=lambda: False, lock=asyncio.Lock(),
        check_task=None, readiness_task=None, independent_tool_results=lambda state: False,
        service=SimpleNamespace(state={'sessions': [{'status': 'paused'}], 'updates': {}}))
    monkeypatch.setattr(saved, 'read', lambda *a: pytest.fail('Idle observation scanned saved state'))
    assert not _idle(manager)
    manager.service.state['sessions'][0]['status'] = 'idle'
    assert _idle(manager)
