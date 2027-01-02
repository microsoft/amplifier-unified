"""Cross-application configuration contract, without a CLI runtime dependency."""
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace

from filelock import FileLock
import pytest
import yaml

from amplifier_web.bundles import BundleManager
from amplifier_web.builtin_behaviors import APPENDED_DEFAULTS
from amplifier_web.host.config import load_config
from amplifier_web.host.session import _apply_settings
from amplifier_web.preferences import SettingsStore
from amplifier_web.service import AppService
from amplifier_web.shared_settings import read_settings, settings_paths
from amplifier_web.shared_state import configuration_stamp


def test_cli_scope_contract_and_live_edits(tmp_path):
    store = SettingsStore(tmp_path / 'app')
    workspace = tmp_path / 'work'; workspace.mkdir()
    store.update(workspace, 'global', lambda s: s.update(
        bundle={'active': 'global', 'app': ['global-behavior']},
        config={'providers': [
            {'id': 'one', 'module': 'provider-test', 'config': {'model': 'global', 'api_key': '${KEY}'}},
            {'id': 'two', 'module': 'provider-test', 'config': {'model': 'second'}}]},
        modules={'tools': [{'module': 'tool-global'}]}, voice={'preferred_model': 'global-voice'},
        unrelated={'future_tui': True}))
    store.update(workspace, 'project', lambda s: s.update(
        bundle={'active': 'project', 'app': ['project-behavior']},
        config={'providers': [{'id': 'one', 'module': 'provider-test', 'config': {'model': 'project'}}]},
        modules={'tools': [{'module': 'tool-project'}]}))
    store.update(workspace, 'local', lambda s: s.update(bundle={'active': 'local'}))
    store.update(workspace, 'session', lambda s: s.update(
        bundle={'active': 'session'}, voice={'preferred_model': 'session-voice'}), session_id='existing')
    config = load_config(workspace, home=store.home, session_id='existing')
    assert config.active_bundle == 'session'
    assert config.app_bundles == ['project-behavior', *APPENDED_DEFAULTS]
    assert config.providers[0]['config'] == {'model': 'project', 'api_key': '${KEY}'}
    assert len(config.providers) == 2
    assert config.settings['modules']['tools'] == [{'module': 'tool-project'}]
    assert config.settings['voice']['preferred_model'] == 'session-voice'
    assert config.settings['unrelated']['future_tui']
    assert config.settings_file == store.shared_home / 'settings.yaml'
    assert not (store.home / 'config/settings.yaml').exists()
    store.path(workspace, 'local').write_text('bundle: {active: edited-in-cli}\n')
    assert load_config(workspace, home=store.home).active_bundle == 'edited-in-cli'
    store.path(workspace, 'local').unlink()
    assert load_config(workspace, home=store.home).active_bundle == 'project'


def test_shared_writer_uses_cli_lock_and_preserves_other_fields_and_permissions(tmp_path):
    store = SettingsStore(tmp_path / 'app')
    path = store.path(tmp_path, 'project')
    path.parent.mkdir(); path.parent.chmod(0o755)
    path.write_text('future_app: {enabled: true}\n'); path.chmod(0o644)
    with ThreadPoolExecutor(max_workers=1) as pool:
        with FileLock(str(path) + '.lock'):
            future = pool.submit(store.update, tmp_path, 'project', lambda s: s.update(voice={'preferred_model': 'model'}))
            # Simulate a CLI transaction holding the same lock.
            path.write_text('future_app: {enabled: true, edited: true}\n')
        future.result(timeout=5)
    assert yaml.safe_load(path.read_text()) == {'future_app': {'enabled': True, 'edited': True}, 'voice': {'preferred_model': 'model'}}
    assert path.stat().st_mode & 0o777 == 0o644
    assert path.parent.stat().st_mode & 0o777 == 0o755


def test_shared_routing_and_session_changes_invalidate_mount(tmp_path):
    paths = settings_paths(tmp_path, session_id='chat')
    def stamp(path):
        return path.read_bytes() if path.is_file() else path.exists()
    def snapshot():
        return configuration_stamp(tmp_path, 'chat', tmp_path / 'app', stamp)
    before = snapshot()
    paths['session'].parent.mkdir(parents=True)
    paths['session'].write_text('routing: {matrix: custom}\n')
    after = snapshot(); assert before != after
    routing = paths['global'].parent / 'routing'; routing.mkdir()
    matrix = routing / 'custom.yaml'; matrix.write_text('roles: {}\n')
    newer = snapshot(); assert after != newer
    matrix.write_text('roles: {general: {}}\n')
    assert newer != snapshot()


def test_shared_module_overrides_and_routing_apply_without_app_paths(tmp_path):
    from amplifier_foundation import Bundle
    bundle = Bundle(name='shared-settings', hooks=[{'module': 'hooks-routing'}],
        session={'context': {'module': 'context-simple', 'config': {'other': True}},
                 'orchestrator': {'module': 'loop-streaming'}})
    config = SimpleNamespace(settings={'overrides': {
        'context-simple': {'config': {'token_meter': 'actual'}},
        'loop-streaming': {'config': {'max_turns': 25}}}},
        providers=[], workspace=tmp_path)
    _apply_settings(bundle, config)
    assert bundle.session['context']['config'] == {'other': True, 'token_meter': 'actual'}
    assert bundle.session['orchestrator']['config']['max_turns'] == 25
    assert bundle.hooks[0]['config']['custom_routing_dirs'][-1] == str(settings_paths(tmp_path)['global'].parent / 'routing')
    assert all('.amplifier-unified' not in p for p in bundle.hooks[0]['config']['custom_routing_dirs'])


def test_cli_bundle_edits_override_stale_ui_metadata():
    settings = {'bundle': {'app': ['new', 'old'], 'added': {'custom': 'new-source'}},
        'web_bundles': {'entries': [
            {'id': 'old-id', 'uri': 'old', 'name': 'Old', 'role': 'behavior', 'enabled': False},
            {'id': 'removed', 'uri': 'removed', 'name': 'Removed', 'role': 'behavior', 'enabled': True}],
            'excluded': ['old']}}
    rows = BundleManager.entries(settings)
    assert [r['uri'] for r in rows] == ['new', 'old', *APPENDED_DEFAULTS, 'new-source']
    assert rows[1]['id'] == 'old-id' and rows[1]['enabled']


@pytest.mark.asyncio
async def test_voice_and_default_bundle_roundtrip_shared_files(tmp_path):
    work = tmp_path / 'work'; work.mkdir()
    other = tmp_path / 'other'; other.mkdir()
    store = SettingsStore(tmp_path / 'app')
    store.update(work, 'global', lambda s: s.update(bundle={'active': 'shared'}, voice={'preferred_model': 'gpt-realtime-2.1'}, future={'keep': True}))
    store.update(other, 'local', lambda s: s.update(bundle={'active': 'workspace-specific'}))
    service = AppService(tmp_path / 'app', workspace=str(work))
    try:
        assert service.get_state()['settings']['bundle'] == 'shared'
        assert service._new_session({'workspace': str(other)})['bundle'] == 'workspace-specific'
        await service.dispatch('settings.update', {'patch': {'preferredVoice': 'gpt-live-1', 'bundle': 'updated'}})
        settings = read_settings(work)
        assert settings['voice']['preferred_model'] == 'gpt-live-1'
        assert settings['bundle']['active'] == 'updated' and settings['future']['keep']
        store.update(work, 'global', lambda s: s.update(voice={'preferred_model': 'gpt-realtime-2.1'}))
        assert service.browser_state()['settings']['preferredVoice'] == 'gpt-realtime-2.1'
    finally:
        await service.close()


@pytest.mark.asyncio
async def test_legacy_voice_migrates_once_without_overwriting_shared_values(tmp_path):
    service = AppService(tmp_path / 'app', workspace=str(tmp_path))
    service.state.pop('sharedVoiceMigration')
    service.state['settings']['preferredVoice'] = 'gpt-realtime-2.1'
    service._save()
    await service.close()
    service = AppService(tmp_path / 'app', workspace=str(tmp_path))
    assert read_settings(tmp_path)['voice']['preferred_model'] == 'gpt-realtime-2.1'
    await service.close()
    store = SettingsStore(tmp_path / 'app')
    def remove_voice(settings):
        settings.pop("voice")
    store.update(tmp_path, "global", remove_voice)
    service = AppService(tmp_path / 'app', workspace=str(tmp_path))
    try:
        assert 'voice' not in read_settings(tmp_path)
        assert service.get_state()['settings']['preferredVoice'] == 'gpt-live-1'
    finally:
        await service.close()


def test_file_managed_keys_do_not_become_explicit_worker_environment(tmp_path, monkeypatch):
    from amplifier_web.host.config import _KEY_FILE_VALUES, _load_keys, worker_environment
    monkeypatch.setenv('SHARED_EXPLICIT_TEST', 'from-launch')
    monkeypatch.delenv('SHARED_FILE_TEST', raising=False)
    path = tmp_path / 'keys.env'
    path.write_text('SHARED_EXPLICIT_TEST=from-file\nSHARED_FILE_TEST=first\n')
    previous = dict(_KEY_FILE_VALUES)
    try:
        _load_keys(path)
        env = worker_environment()
        assert env['SHARED_EXPLICIT_TEST'] == 'from-launch'
        assert 'SHARED_FILE_TEST' not in env
        path.write_text('SHARED_FILE_TEST=changed\n')
        _load_keys(path)
        import os
        assert os.environ['SHARED_FILE_TEST'] == 'changed'
        path.unlink()
        _load_keys(path)
        assert 'SHARED_FILE_TEST' not in os.environ
    finally:
        _KEY_FILE_VALUES.clear()
        _KEY_FILE_VALUES.update(previous)


def test_migration_preserves_shared_authority_and_runs_once(tmp_path):
    from amplifier_web.settings_migration import migrate_settings
    from amplifier_web.shared_settings import atomic_write
    home, work = tmp_path / 'app', tmp_path / 'work'
    work.mkdir()
    store = SettingsStore(home)
    store.update(work, 'global', lambda s: s.update(bundle={'active': 'shared', 'added': {'same': 'shared-source'}},
        config={'providers': [{'id': 'shared', 'module': 'provider-test'}]}))
    atomic_write(home / 'config/settings.yaml', yaml.safe_dump({'bundle': {'active': 'old', 'added': {'same': 'old-source', 'extra': 'extra-source'}},
        'config': {'providers': [{'id': 'old', 'module': 'provider-old'}]}, 'routing': {'matrix': 'old'}}))
    atomic_write(store.shared_home / 'keys.env', 'SHARED_KEY=authoritative\n')
    atomic_write(home / 'config/keys.env', 'SHARED_KEY=stale\nMISSING_KEY=retained\n')
    atomic_write(work / '.amplifier-unified/settings.local.yaml', 'bundle: {added: {local: local-source}}\n')
    atomic_write(home / 'config/routing/custom.yaml', 'roles: {}\n')
    old = (home / 'config/settings.yaml').read_bytes()
    migrate_settings(home, [work])
    settings = read_settings(work)
    assert settings['bundle']['active'] == 'shared'
    assert settings['bundle']['added'] == {'same': 'shared-source', 'extra': 'extra-source', 'local': 'local-source'}
    assert [p['id'] for p in settings['config']['providers']] == ['shared']
    assert 'routing' not in settings
    assert (store.shared_home / 'keys.env').read_text() == 'SHARED_KEY=authoritative\nMISSING_KEY=retained\n'
    assert (store.shared_home / 'routing/custom.yaml').exists()
    assert (home / 'config/settings.yaml').read_bytes() == old
    assert list((home / 'backups').rglob('*-settings.yaml'))
    store.update(work, 'global', lambda s: s['bundle']['added'].pop('extra') and None)
    migrate_settings(home, [work])
    assert 'extra' not in read_settings(work)['bundle']['added']


def test_migration_bootstraps_only_absent_shared_settings(tmp_path):
    from amplifier_web.settings_migration import migrate_settings
    from amplifier_web.shared_settings import atomic_write
    home = tmp_path / 'app'
    original = {'bundle': {'active': 'custom'}, 'provider_order': ['second', 'first'],
        'config': {'providers': [{'id': name, 'module': 'provider-test'} for name in ('first', 'second')]},
        '_migration': {'version': 1}}
    atomic_write(home / 'config/settings.yaml', yaml.safe_dump(original))
    migrate_settings(home, [tmp_path])
    settings = read_settings(tmp_path)
    assert settings['bundle']['active'] == 'custom'
    assert '_migration' not in settings and 'provider_order' not in settings
    assert [p['config']['priority'] for p in settings['config']['providers']] == [2, 1]
    # An intentionally empty shared file is still an explicit shared choice.
    other = tmp_path / 'other-app'
    atomic_write(other / 'config/settings.yaml', yaml.safe_dump(original))
    store = SettingsStore(other)
    store.path(tmp_path, 'global').write_text('{}\n')
    migrate_settings(other, [tmp_path])
    assert read_settings(tmp_path) == {}


def test_update_settings_rotates_three_private_backups_with_fidelity(tmp_path):
    import os
    from amplifier_web.session_files import amplifier_home
    from amplifier_web.shared_settings import read_yaml, update_settings

    shared = amplifier_home()
    shared.mkdir(parents=True, exist_ok=True)
    target = shared / 'settings.yaml'
    bak1 = shared / 'settings.yaml.bak.1'
    bak2 = shared / 'settings.yaml.bak.2'
    bak3 = shared / 'settings.yaml.bak.3'
    bak4 = shared / 'settings.yaml.bak.4'

    # Writing when target is empty or absent creates no backup copies.
    target.write_text('', encoding='utf-8')
    update_settings(target, lambda _: {'version': 1, 'bundle': {'active': 'v1'}})
    assert not bak1.exists()

    # Subsequent updates rotate up to 3 backup copies with exact content and 0600 mode on POSIX.
    snapshots = {1: target.read_bytes()}
    for rev in (2, 3, 4, 5):
        update_settings(target, lambda _, r=rev: {'version': r, 'bundle': {'active': f'v{r}'}})
        snapshots[rev] = target.read_bytes()

        assert bak1.read_bytes() == snapshots[rev - 1]
        assert read_yaml(bak1) == {'version': rev - 1, 'bundle': {'active': f'v{rev - 1}'}}
        if os.name == 'posix':
            assert bak1.stat().st_mode & 0o777 == 0o600

        if rev >= 3:
            assert bak2.read_bytes() == snapshots[rev - 2]
            if os.name == 'posix':
                assert bak2.stat().st_mode & 0o777 == 0o600
        else:
            assert not bak2.exists()

        if rev >= 4:
            assert bak3.read_bytes() == snapshots[rev - 3]
            if os.name == 'posix':
                assert bak3.stat().st_mode & 0o777 == 0o600
        else:
            assert not bak3.exists()

        assert not bak4.exists()

    # After rev 5: live=5, bak.1=4, bak.2=3, bak.3=2 (rev 1 rotated out).
    assert read_yaml(target)['version'] == 5
    assert read_yaml(bak1)['version'] == 4
    assert read_yaml(bak2)['version'] == 3
    assert read_yaml(bak3)['version'] == 2

    # Deduplication: repeated no-op rewrites with bytes identical to .bak.1 must not
    # shift older distinct backups out of .bak.2 / .bak.3, and must still tighten a
    # pre-existing looser-mode .bak.1 to 0600 on POSIX.
    target.write_bytes(snapshots[4])
    if os.name == 'posix':
        bak1.chmod(0o644)
        assert bak1.stat().st_mode & 0o777 == 0o644
    update_settings(target, lambda _: {'version': 6, 'bundle': {'active': 'v6'}})
    assert read_yaml(target)['version'] == 6
    assert read_yaml(bak1)['version'] == 4
    assert read_yaml(bak2)['version'] == 3
    assert read_yaml(bak3)['version'] == 2
    if os.name == 'posix':
        assert bak1.stat().st_mode & 0o777 == 0o600


def test_update_settings_backup_skips_on_mutator_error_and_preserves_older_on_stage_failure(tmp_path, monkeypatch):
    from amplifier_web import shared_settings
    from amplifier_web.session_files import amplifier_home
    from amplifier_web.shared_settings import read_yaml, update_settings

    shared = amplifier_home()
    shared.mkdir(parents=True, exist_ok=True)
    target = shared / 'settings.yaml'
    bak1 = shared / 'settings.yaml.bak.1'
    bak2 = shared / 'settings.yaml.bak.2'

    update_settings(target, lambda _: {'keep': 'v1'})
    update_settings(target, lambda _: {'keep': 'v2'})
    assert read_yaml(bak1) == {'keep': 'v1'}
    v2_bytes = target.read_bytes()
    bak1_bytes = bak1.read_bytes()

    def failing_mutator(_):
        raise ValueError('rejected mutation')

    with pytest.raises(ValueError, match='rejected mutation'):
        update_settings(target, failing_mutator)
    assert target.read_bytes() == v2_bytes
    assert bak1.read_bytes() == bak1_bytes
    assert not bak2.exists()

    # If staging the new temp backup fails, older backups must remain unshifted
    # and the primary settings write must still succeed cleanly.
    real_mkstemp = shared_settings.tempfile.mkstemp

    def fail_backup_mkstemp(*args, **kwargs):
        if '.bak.' in kwargs.get('prefix', ''):
            raise PermissionError('backup blocked')
        return real_mkstemp(*args, **kwargs)

    monkeypatch.setattr(shared_settings.tempfile, 'mkstemp', fail_backup_mkstemp)
    update_settings(target, lambda _: {'keep': 'v3-despite-backup-error'})
    assert read_yaml(target) == {'keep': 'v3-despite-backup-error'}
    assert bak1.read_bytes() == bak1_bytes
    assert not bak2.exists()


def test_non_global_settings_scopes_do_not_create_backups(tmp_path):
    store = SettingsStore(tmp_path / 'app')
    workspace = tmp_path / 'repo'
    workspace.mkdir()
    for scope, kwargs in (
        ('project', {}),
        ('local', {}),
        ('session', {'session_id': 'sess-1'}),
    ):
        store.update(workspace, scope, lambda s: s.update(step=1), **kwargs)
        store.update(workspace, scope, lambda s: s.update(step=2), **kwargs)
        path = store.path(workspace, scope, **kwargs)
        assert not list(path.parent.glob('settings*.bak.*')), f'unexpected backup for {scope}'


def test_global_settings_backup_refuses_symlinks_and_non_regular_files(tmp_path):
    import os
    from amplifier_web.session_files import amplifier_home
    from amplifier_web.shared_settings import _rotate_settings_backups

    if os.name == 'nt':
        pytest.skip('POSIX symlink check')

    shared = amplifier_home()
    shared.mkdir(parents=True, exist_ok=True)
    outside = tmp_path / 'outside.yaml'
    outside.write_text('secret: do-not-copy\n', encoding='utf-8')
    target = shared / 'settings.yaml'

    # 1. Symlink source must be skipped.
    target.symlink_to(outside)
    _rotate_settings_backups(target)
    assert not (shared / 'settings.yaml.bak.1').exists()
    target.unlink()

    # 2. Symlink backup slot must refuse rotation and never overwrite its target.
    target.write_text('live: v1\n', encoding='utf-8')
    bak1 = shared / 'settings.yaml.bak.1'
    bak1.symlink_to(outside)
    _rotate_settings_backups(target)
    assert bak1.is_symlink()
    assert outside.read_text(encoding='utf-8') == 'secret: do-not-copy\n'
    bak1.unlink()

    # 3. Non-regular backup slot (directory) must refuse rotation.
    bak2 = shared / 'settings.yaml.bak.2'
    bak2.mkdir()
    _rotate_settings_backups(target)
    assert bak2.is_dir() and not bak1.exists()


def test_settings_store_refuses_global_write_to_live_home_from_temp_app_home(tmp_path, monkeypatch):
    fake_home = tmp_path / 'fake-home'
    live_shared = fake_home / '.amplifier'
    live_shared.mkdir(parents=True)
    live_settings = live_shared / 'settings.yaml'
    sentinel = 'config:\n  providers:\n  - id: live-keep\n'
    live_settings.write_text(sentinel, encoding='utf-8')
    workspace = tmp_path / 'work'
    workspace.mkdir()

    monkeypatch.setattr(Path, 'home', classmethod(lambda cls: fake_home))
    monkeypatch.delenv('AMPLIFIER_HOME', raising=False)

    called = False

    def mutator(data):
        nonlocal called
        called = True
        data['wiped'] = True

    store = SettingsStore(tmp_path / 'app')
    with pytest.raises(RuntimeError, match=r'AMPLIFIER_HOME.*shared_home='):
        store.update(workspace, 'global', mutator)

    assert not called
    assert live_settings.read_text(encoding='utf-8') == sentinel
    assert not list(live_shared.glob('settings.yaml.bak.*'))

    # Empty AMPLIFIER_HOME and empty shared_home both fall back to Path.home() / '.amplifier'.
    monkeypatch.setenv('AMPLIFIER_HOME', '')
    with pytest.raises(RuntimeError, match=r'AMPLIFIER_HOME.*shared_home='):
        SettingsStore(tmp_path / 'app').update(workspace, 'global', mutator)
    monkeypatch.delenv('AMPLIFIER_HOME', raising=False)
    with pytest.raises(RuntimeError, match=r'AMPLIFIER_HOME.*shared_home='):
        SettingsStore(tmp_path / 'app', shared_home='').update(workspace, 'global', mutator)
    assert not called
    assert live_settings.read_text(encoding='utf-8') == sentinel


def test_settings_store_guard_checks_gettempdir_and_posix_temp_roots(tmp_path, monkeypatch):
    import os
    from amplifier_web import preferences

    fake_home = tmp_path / 'fake-home'
    (fake_home / '.amplifier').mkdir(parents=True)
    workspace = tmp_path / 'work'
    workspace.mkdir()
    # Non-/tmp root proves tempfile.gettempdir() itself is checked independently of POSIX /tmp.
    custom_temp = Path(Path.cwd().anchor) / 'amplifier-custom-temp-root'

    monkeypatch.setattr(Path, 'home', classmethod(lambda cls: fake_home))
    monkeypatch.delenv('AMPLIFIER_HOME', raising=False)
    monkeypatch.setattr(preferences.tempfile, 'gettempdir', lambda: str(custom_temp))

    with pytest.raises(RuntimeError, match='AMPLIFIER_HOME'):
        SettingsStore(custom_temp / 'app').update(workspace, 'global', lambda s: s.update(a=1))

    if os.name == 'posix':
        for posix_temp in (Path('/tmp/amplifier-guard-check'), Path('/var/tmp/amplifier-guard-check')):
            with pytest.raises(RuntimeError, match='AMPLIFIER_HOME'):
                SettingsStore(posix_temp).update(workspace, 'global', lambda s: s.update(a=1))

        # Path-component check must not match a sibling directory with a shared prefix.
        sibling = SettingsStore(Path('/tmp-not-temp/app'))
        sibling.update(workspace, 'global', lambda s: s.update(allowed='sibling'))
        assert yaml.safe_load((fake_home / '.amplifier' / 'settings.yaml').read_text(encoding='utf-8')) == {
            'allowed': 'sibling',
        }


def test_settings_store_allows_non_temp_home_explicit_shared_home_env_and_non_global_scopes(tmp_path, monkeypatch):
    fake_home = tmp_path / 'fake-home'
    live_shared = fake_home / '.amplifier'
    live_shared.mkdir(parents=True)
    live_settings = live_shared / 'settings.yaml'
    live_settings.write_text('origin: live\n', encoding='utf-8')
    workspace = tmp_path / 'work'
    workspace.mkdir()

    monkeypatch.setattr(Path, 'home', classmethod(lambda cls: fake_home))
    monkeypatch.delenv('AMPLIFIER_HOME', raising=False)

    # 1. Non-global scopes and read() remain allowed even with temp home and unset AMPLIFIER_HOME.
    temp_store = SettingsStore(tmp_path / 'app')
    assert temp_store.read(workspace, 'global') == {'origin': 'live'}
    temp_store.update(workspace, 'project', lambda s: s.update(scope='project'))
    temp_store.update(workspace, 'local', lambda s: s.update(scope='local'))
    temp_store.update(workspace, 'session', lambda s: s.update(scope='session'), session_id='sess-1')
    assert yaml.safe_load(live_settings.read_text(encoding='utf-8')) == {'origin': 'live'}

    # 2. Explicit shared_home= is always allowed (isolated or pointing to live home).
    isolated_shared = tmp_path / 'isolated-shared'
    SettingsStore(tmp_path / 'app', shared_home=isolated_shared).update(
        workspace, 'global', lambda s: s.update(source='explicit-isolated')
    )
    assert yaml.safe_load((isolated_shared / 'settings.yaml').read_text(encoding='utf-8')) == {
        'source': 'explicit-isolated',
    }
    assert yaml.safe_load(live_settings.read_text(encoding='utf-8')) == {'origin': 'live'}

    SettingsStore(tmp_path / 'app', shared_home=live_shared).update(
        workspace, 'global', lambda s: s.update(explicit_live=True)
    )
    assert yaml.safe_load(live_settings.read_text(encoding='utf-8')) == {
        'origin': 'live',
        'explicit_live': True,
    }

    # 3. Normal production behavior: non-temp app home can mutate default ~/.amplifier without AMPLIFIER_HOME.
    non_temp_app_home = Path(Path.cwd().anchor) / 'amplifier-non-temp-production-home' / 'app'
    SettingsStore(non_temp_app_home).update(workspace, 'global', lambda s: s.update(production=True))
    assert yaml.safe_load(live_settings.read_text(encoding='utf-8')) == {
        'origin': 'live',
        'explicit_live': True,
        'production': True,
    }

    # 4. AMPLIFIER_HOME set in os.environ (pytest / isolated or explicit opt-in) is allowed.
    env_isolated = tmp_path / 'env-shared'
    monkeypatch.setenv('AMPLIFIER_HOME', str(env_isolated))
    SettingsStore(tmp_path / 'app').update(workspace, 'global', lambda s: s.update(from_env='isolated'))
    assert yaml.safe_load((env_isolated / 'settings.yaml').read_text(encoding='utf-8')) == {
        'from_env': 'isolated',
    }

    monkeypatch.setenv('AMPLIFIER_HOME', str(live_shared))
    SettingsStore(tmp_path / 'app').update(workspace, 'global', lambda s: s.update(from_env='opt-in'))
    assert yaml.safe_load(live_settings.read_text(encoding='utf-8')) == {
        'origin': 'live',
        'explicit_live': True,
        'production': True,
        'from_env': 'opt-in',
    }

    # 5. Store already bound to a non-default shared_home remains allowed even if AMPLIFIER_HOME is later unset.
    bound_shared = tmp_path / 'bound-shared'
    monkeypatch.setenv('AMPLIFIER_HOME', str(bound_shared))
    bound_store = SettingsStore(tmp_path / 'app')
    monkeypatch.delenv('AMPLIFIER_HOME', raising=False)
    bound_store.update(workspace, 'global', lambda s: s.update(bound=True))
    assert yaml.safe_load((bound_shared / 'settings.yaml').read_text(encoding='utf-8')) == {'bound': True}


def test_settings_store_refuses_global_write_when_amplifier_home_set_after_construction(tmp_path, monkeypatch):
    fake_home = tmp_path / 'fake-home'
    live_shared = fake_home / '.amplifier'
    live_shared.mkdir(parents=True)
    live_settings = live_shared / 'settings.yaml'
    sentinel = 'config:\n  providers:\n  - id: live-keep\n'
    live_settings.write_text(sentinel, encoding='utf-8')
    isolated_shared = tmp_path / 'isolated-shared'
    isolated_shared.mkdir()
    workspace = tmp_path / 'work'
    workspace.mkdir()

    monkeypatch.setattr(Path, 'home', classmethod(lambda cls: fake_home))
    monkeypatch.delenv('AMPLIFIER_HOME', raising=False)

    store = SettingsStore(tmp_path / 'app')
    assert store.shared_home == live_shared.resolve()

    # Setting AMPLIFIER_HOME after construction does not rebind store.shared_home;
    # the guard must still reject global writes to live ~/.amplifier.
    monkeypatch.setenv('AMPLIFIER_HOME', str(isolated_shared))

    called = False

    def mutator(data):
        nonlocal called
        called = True
        data['wiped'] = True

    with pytest.raises(RuntimeError, match=r'AMPLIFIER_HOME.*shared_home='):
        store.update(workspace, 'global', mutator)

    assert not called
    assert live_settings.read_text(encoding='utf-8') == sentinel
    assert not list(live_shared.glob('settings.yaml.bak.*'))
    assert not (isolated_shared / 'settings.yaml').exists()


def test_settings_store_refuses_global_write_when_home_redirected_after_construction(tmp_path, monkeypatch):
    import os

    original_home = tmp_path / 'original-home'
    live_shared = original_home / '.amplifier'
    live_shared.mkdir(parents=True)
    live_settings = live_shared / 'settings.yaml'
    sentinel = 'config:\n  providers:\n  - id: live-keep\n'
    live_settings.write_text(sentinel, encoding='utf-8')

    redirected_home = tmp_path / 'redirected-home'
    (redirected_home / '.amplifier').mkdir(parents=True)
    workspace = tmp_path / 'work'
    workspace.mkdir()

    monkeypatch.setenv('HOME', str(original_home))
    if os.name == 'nt':
        monkeypatch.setenv('USERPROFILE', str(original_home))
    monkeypatch.delenv('AMPLIFIER_HOME', raising=False)
    assert Path.home().resolve() == original_home.resolve()

    store = SettingsStore(tmp_path / 'app')
    assert store.shared_home == live_shared.resolve()

    # Redirecting HOME after construction does not rebind store.shared_home;
    # the guard must still reject global writes to the original ~/.amplifier.
    monkeypatch.setenv('HOME', str(redirected_home))
    if os.name == 'nt':
        monkeypatch.setenv('USERPROFILE', str(redirected_home))
    assert Path.home().resolve() == redirected_home.resolve()

    called = False

    def mutator(data):
        nonlocal called
        called = True
        data['wiped'] = True

    with pytest.raises(RuntimeError, match=r'AMPLIFIER_HOME.*shared_home='):
        store.update(workspace, 'global', mutator)

    assert not called
    assert live_settings.read_text(encoding='utf-8') == sentinel
    assert not list(live_shared.glob('settings.yaml.bak.*'))
    assert not (redirected_home / '.amplifier' / 'settings.yaml').exists()
