"""Standalone settings migration and loop policy contracts."""
import copy
import json
import os
from pathlib import Path
from contextlib import contextmanager
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch

import yaml
from amplifier_foundation import Bundle

from amplifier_web.builtin_behaviors import APPENDED_DEFAULTS
from amplifier_web.host.config import _KEY_FILE_VALUES, _load_keys, app_home, load_config, prepare_registry, merge, expand_environment, HostConfig, WORK_SOURCE, PRECONFIGURED_BUNDLES
from amplifier_web.host.session import live_plan, repair_interrupted_receipts, redact, _apply_settings
from amplifier_web.shared_state import configuration_paths


@contextmanager
def isolated_read_config_collaborators(workspace, shared):
    """Keep the chain under test away from release files, SQLite and settings."""
    with patch("amplifier_web.host.config.read_settings", return_value={}) as settings, \
            patch("amplifier_web.updates.foundation_home",
                  side_effect=AssertionError("explicit registry_home must avoid release reads")), \
            patch("amplifier_web.access_mode.read_mode", return_value="ask") as access:
        yield settings, access
        settings.assert_called_once_with(
            workspace.resolve(), shared_home=shared.resolve(), session_id=None,
            global_only=False, cache=None)


class HostSettingsTests(unittest.TestCase):
    def test_windows_runtime_writer_binds_app_home_not_destination_parent(self):
        from amplifier_web.host import config
        root, path = Path('app'), Path('outside/report.json')
        with patch.object(config, 'os', SimpleNamespace(name='nt')), \
                patch.object(config, 'app_home', return_value=root), \
                patch.object(config, '_write_private') as write:
            config.write_private(path, 'private')
            write.assert_called_once_with(path, 'private', owned_root=root)

    def test_windows_registry_creation_uses_private_boundary_before_mkdir(self):
        from amplifier_web.host import config
        from amplifier_web import windows_files
        root = Path('app')
        target = root / 'foundation'
        seen = []
        @contextmanager
        def directory(path, **kwargs):
            seen.append((path, kwargs))
            yield
        with patch.object(config, 'os', SimpleNamespace(name='nt')), \
                patch.object(windows_files, 'directory', directory), \
                patch.object(Path, 'mkdir', side_effect=AssertionError('ordinary mkdir')):
            config.prepare_registry(SimpleNamespace(home=root, registry_home=target))
        self.assertEqual(seen, [(target, {'owned_root': root, 'create': True})])

    def test_work_is_available_without_changing_default_or_overriding_user_sources(self):
        config = HostConfig(Path('/app'), Path('/workspace'), {}, Path('/registry'))
        self.assertEqual(config.active_bundle, 'work')
        self.assertEqual(config.registrations['work'], WORK_SOURCE)
        config.settings['bundle'] = {'added': {'work': 'file:///custom/work.md'}}
        self.assertEqual(config.registrations['work'], 'file:///custom/work.md')
        config.settings['sources'] = {'bundles': {'work': 'file:///override/work.md'}}
        self.assertEqual(config.registrations['work'], 'file:///override/work.md')

    def test_four_default_roots_preserve_selected_bundle_and_user_bindings(self):
        expected = {'anchors', 'anchors-amp-dev', 'work', 'work-amp-dev'}
        self.assertEqual(set(PRECONFIGURED_BUNDLES), expected)
        for name in expected:
            with self.subTest(name=name):
                settings = {'bundle': {'active': 'chosen-root'}}
                config = HostConfig(Path('/app'), Path('/workspace'), settings, Path('/registry'))
                self.assertEqual(config.registrations[name], PRECONFIGURED_BUNDLES[name])
                settings['bundle']['added'] = {name: 'file:///custom/root.md'}
                self.assertEqual(config.registrations[name], 'file:///custom/root.md')
                settings['sources'] = {'bundles': {name: 'file:///override/root.md'}}
                self.assertEqual(config.registrations[name], 'file:///override/root.md')
                self.assertEqual(config.active_bundle, 'chosen-root')

    def test_app_home_honors_the_data_directory_override(self):
        with tempfile.TemporaryDirectory() as directory, patch.dict(
                os.environ, {"AMPLIFIER_WEB_DATA_DIR": directory}, clear=True):
            self.assertEqual(app_home(), Path(directory).resolve())

    @unittest.skipIf(os.name == "nt", "portable symlink/injected-Windows path; native junction case below")
    def test_windows_read_config_retains_original_home_for_private_io(self):
        from amplifier_web import deployment, windows_files
        from amplifier_web.host import config as host_config
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            unrelated = root / "unrelated"
            (unrelated / "config").mkdir(parents=True)
            sentinel = unrelated / "config/server.yaml"
            original = b"port: 9321\nextension: unrelated\n"
            sentinel.write_bytes(original)
            alias = root / "app-home"
            alias.symlink_to(unrelated, target_is_directory=True)
            workspace = root / "workspace"
            workspace.mkdir()
            shared = root / "shared"
            shared.mkdir()

            # Injection models the native pinned boundary's link refusal. The
            # native test below uses the real NTFS helper and a real junction.
            @contextmanager
            def pinned(path, *, owned_root, create=False):
                if owned_root.is_symlink():
                    raise PermissionError("original home is a reparse point")

                class Pinned:
                    def publish_private(self, name, content, *, replace=False):
                        (path / name).write_bytes(content)
                yield Pinned()

            with patch.object(host_config, "os", SimpleNamespace(
                    name="nt", environ={"AMPLIFIER_WEB_HOME": str(alias)})), \
                    patch.object(deployment, "_WINDOWS", True), \
                    patch.object(windows_files, "directory", pinned):
                for explicit_home in (None, alias):
                    with self.subTest(explicit_home=explicit_home), \
                            isolated_read_config_collaborators(workspace, shared) as (_, access):
                        config = host_config.read_config(
                            workspace, home=explicit_home, shared_home=shared,
                            registry_home=root / "registry")
                        with self.assertRaisesRegex(PermissionError, "reparse"):
                            deployment.write_private(
                                config.home / "config/server.yaml", b"must-not-replace",
                                owned_root=config.home)
                        self.assertEqual(config.home, alias)
                        self.assertEqual(access.call_args.args[0], alias)
                        self.assertEqual(sentinel.read_bytes(), original)

    @unittest.skipUnless(os.name == "posix", "POSIX home canonicalization")
    def test_posix_read_config_still_resolves_home(self):
        from amplifier_web.host import config as host_config
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            target = root / "target"
            target.mkdir()
            alias = root / "alias"
            alias.symlink_to(target, target_is_directory=True)
            with isolated_read_config_collaborators(root, root) as (_, access):
                config = host_config.read_config(
                    root, home=alias, shared_home=root, registry_home=root / "registry")
                self.assertEqual(config.home, target)
                self.assertEqual(access.call_args.args[0], target)

    def test_configuration_invalidation_tracks_shared_inputs_without_snapshots(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            home = root / "home"
            legacy = root / "legacy"
            workspace = root / "workspace"
            workspace.mkdir()
            (workspace / ".amplifier").mkdir()

            load_config(workspace, home=home, legacy_home=legacy)

            legacy_snapshots = home / "config" / "workspaces"
            self.assertFalse(legacy_snapshots.exists())
            paths = configuration_paths(workspace, "session-id", home)
            self.assertIn(Path(os.environ["AMPLIFIER_HOME"]) / "settings.yaml", paths)
            self.assertIn(workspace.resolve() / ".amplifier" / "settings.local.yaml", paths)
            self.assertFalse(any(legacy_snapshots in path.parents for path in paths))

    def test_configuration_inputs_are_stable_through_symlink_aliases(self):
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory)
            workspace=root/'workspace';workspace.mkdir()
            alias=root/'alias';alias.symlink_to(workspace,target_is_directory=True)
            home=root/'home';home.mkdir()
            home_alias=root/'home-alias';home_alias.symlink_to(home,target_is_directory=True)
            self.assertEqual(
                [path.resolve() for path in configuration_paths(alias, 'session-id', home_alias)],
                [path.resolve() for path in configuration_paths(workspace, 'session-id', home)])

    def test_keys_file_refreshes_a_value_it_previously_loaded(self):
        with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, {}, clear=True):
            path = Path(directory) / "keys.env"
            path.write_text("AMPLIFIER_WEB_REFRESH_TEST=first\n")
            _KEY_FILE_VALUES.clear()
            _load_keys(path)
            path.write_text("AMPLIFIER_WEB_REFRESH_TEST=second\n")
            _load_keys(path)
            self.assertEqual(os.environ["AMPLIFIER_WEB_REFRESH_TEST"], "second")
            _KEY_FILE_VALUES.clear()

    def test_shared_settings_reload_while_runtime_cache_remains_owned(self):
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory);legacy=root/'legacy';home=root/'owned';workspace=root/'workspace'
            legacy.mkdir();workspace.mkdir();(workspace/'.amplifier').mkdir()
            (legacy/'settings.yaml').write_text(yaml.safe_dump({'bundle':{'active':'custom'},'config':{'providers':[{'module':'provider-test','id':'first','config':{'model':'a'}}]}}))
            (legacy/'keys.env').write_text('AMPLIFIER_MIGRATION_TEST_TOKEN="example test credential"\n')
            (legacy/'cache/module').mkdir(parents=True);(legacy/'cache/module/source.py').write_text('pass')
            (legacy/'registry.json').write_text(json.dumps({'version':1,'bundles':{'custom':{'uri':'git+https://example.org/custom','local_path':str(legacy/'cache/module')}}}))
            (workspace/'.amplifier/settings.yaml').write_text(yaml.safe_dump({'config':{'providers':[{'module':'provider-test','id':'first','config':{'model':'b'}},{'module':'provider-test','id':'second','config':{'model':'c'}}]}}))
            with patch.dict(os.environ, {}, clear=False):
                config=load_config(workspace,home=home,legacy_home=legacy)
                self.assertEqual(config.active_bundle,'custom')
                self.assertEqual([r['config']['model'] for r in config.providers],['b','c'])
                self.assertEqual(os.environ['AMPLIFIER_MIGRATION_TEST_TOKEN'],'example test credential')
                self.assertFalse((home/'config/keys.env').exists())
                self.assertFalse((home/'foundation').exists())
                prepare_registry(config)
                self.assertFalse((home/'foundation/registry.json').exists())
                self.assertFalse((home/'foundation/cache/module').exists())
                self.assertEqual((legacy/'cache/module/source.py').read_text(),'pass')
                self.assertEqual(json.loads((legacy/'registry.json').read_text())['bundles']['custom']['local_path'],str(legacy/'cache/module'))
                (legacy/'settings.yaml').write_text('bundle:\n  active: changed-externally\n')
                again=load_config(workspace,home=home,legacy_home=legacy)
                self.assertEqual(again.active_bundle,'changed-externally')

    def test_provider_instances_merge_by_instance_not_module(self):
        result=merge([{'module':'p','id':'a','config':{'secret':'retained','model':'old'}},{'module':'p','id':'b'}],
                     [{'module':'p','id':'a','config':{'model':'new'}}])
        self.assertEqual(len(result),2)
        self.assertEqual(result[0]['config'],{'secret':'retained','model':'new'})

    def test_legacy_private_settings_do_not_override_shared_workspace(self):
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory);home=root/'home';workspace=root/'project';legacy=root/'legacy'
            (home/'config').mkdir(parents=True);workspace.mkdir();(workspace/'.amplifier').mkdir()
            (home/'config/settings.yaml').write_text(yaml.safe_dump({'bundle':{'app':['added']},'web_bundles':{
                'entries':[{'uri':'added','role':'behavior','enabled':True},{'uri':'disabled','role':'behavior','enabled':False}],
                'excluded':['removed']}}))
            (workspace/'.amplifier/settings.yaml').write_text(yaml.safe_dump({'bundle':{'app':['disabled','removed','project-only']}}))
            (workspace/'.amplifier-unified').mkdir()
            (workspace/'.amplifier-unified/settings.local.yaml').write_text('local_setting: active\n')
            result=load_config(workspace,home=home,legacy_home=legacy)
            self.assertEqual(result.app_bundles,['disabled','removed','project-only',*APPENDED_DEFAULTS])
            self.assertNotIn('local_setting',result.settings)

    def test_legacy_provider_ids_map_to_core_instances_without_collapsing(self):
        bundle=Bundle(name='provider-settings-fixture', providers=[{'module':'p','instance_id':'one','config':{'model':'old'}}])
        providers=[{'module':'p','id':'one','config':{'model':'new'}},{'module':'p','id':'two'}]
        config=SimpleNamespace(settings={'config':{'providers':providers}},providers=providers)
        result=_apply_settings(bundle,config)
        self.assertEqual([p['instance_id'] for p in result.providers],['one','two'])
        self.assertEqual(result.providers[0]['config']['model'],'new')

    def test_environment_values_never_execute_shell_and_missing_is_explicit(self):
        with patch.dict(os.environ,{'AMPLIFIER_TEST_VALUE':'$(echo private)','AMPLIFIER_TEST_EMPTY':''},clear=False):
            self.assertEqual(expand_environment('${AMPLIFIER_TEST_VALUE}'),'$(echo private)')
            self.assertEqual(expand_environment('${AMPLIFIER_TEST_VALUE}',environment={'AMPLIFIER_TEST_VALUE':'injected'}),'injected')
            self.assertEqual(expand_environment('${AMPLIFIER_TEST_ABSENT:-fallback}'),'fallback')
            self.assertEqual(expand_environment('${AMPLIFIER_TEST_ABSENT:INFO}'),'INFO')
            self.assertEqual(expand_environment('${AMPLIFIER_TEST_ABSENT:}'),'')
            self.assertEqual(expand_environment('${AMPLIFIER_TEST_EMPTY:-fallback}'),'fallback')
            self.assertEqual(expand_environment('${AMPLIFIER_TEST_EMPTY:fallback}'),'')
            with self.assertRaisesRegex(ValueError,'AMPLIFIER_TEST_ABSENT'):
                expand_environment('${AMPLIFIER_TEST_ABSENT}')

    def test_apply_settings_defers_provider_config_but_expands_provider_source(self):
        bundle=Bundle(name='provider-settings-fixture')
        providers=[{'module':'provider-test','id':'one','source':'${PROVIDER_SOURCE}','config':{'base_url':'${OPTIONAL_BASE_URL}'}}]
        config=SimpleNamespace(settings={'config':{'providers':providers}},providers=providers)
        with patch.dict(os.environ,{'PROVIDER_SOURCE':'source'},clear=False):
            result=_apply_settings(bundle,config)
            self.assertEqual(result.providers[0]['source'],'source')
            self.assertEqual(result.providers[0]['config']['base_url'],'${OPTIONAL_BASE_URL}')

    def test_unsupported_root_orchestrator_is_not_silently_replaced(self):
        with self.assertRaisesRegex(ValueError,'not compatible'):
            live_plan({'session':{'orchestrator':{'module':'custom-loop'}}})

    def test_loop_overlay_preserves_baseline_and_custom_finite_agent(self):
        original={'session':{'orchestrator':{'module':'loop-streaming','config':{'max_turns':10}}},
                  'agents':{'worker':{'session':{'orchestrator':{'module':'custom-finite'}}}}}
        adapted,replacements=live_plan(original)
        self.assertEqual(original['session']['orchestrator']['module'],'loop-streaming')
        self.assertEqual(adapted['session']['orchestrator']['module'],'loop-live')
        self.assertEqual(adapted['agents']['worker']['session']['orchestrator']['module'],'custom-finite')
        self.assertTrue(replacements)

    def test_live_plan_preserves_opt_in_background_policy(self):
        adapted, _ = live_plan({'session': {'orchestrator': {'module': 'loop-live', 'config': {'background_delegate': False}}}})
        self.assertFalse(adapted['session']['orchestrator']['config']['background_delegate'])

    def test_boundary_context_gets_archive_recovery_on_every_mount(self):
        original = {'session': {'orchestrator': {'module': 'loop-live'},
            'context': {'module': 'context-managed', 'config': {'engine': 'boundary'}}}}
        adapted, _ = live_plan(original)
        config = adapted['session']['context']['config']
        self.assertTrue(config['archive_recovery'])
        self.assertTrue(config['durable_checkpoints'])
        self.assertNotIn('archive_recovery', original['session']['context']['config'])

    def test_default_boundary_context_gets_host_checkpoint_policy(self):
        for context in ('context-managed', {'module': 'context-managed'},
                        {'module': 'context-managed', 'config': {}}):
            with self.subTest(context=context):
                original = {'session': {'orchestrator': 'loop-live', 'context': context},
                    'agents': {'worker': {'session': {'orchestrator': 'loop-streaming',
                        'context': context}}}}
                before = copy.deepcopy(original)
                adapted, _ = live_plan(original)
                for session in (adapted['session'], adapted['agents']['worker']['session']):
                    self.assertTrue(session['context']['config']['durable_checkpoints'])
                    self.assertTrue(session['context']['config']['archive_recovery'])
                    self.assertNotIn('engine', session['context']['config'])
                self.assertEqual(original, before)

    def test_boundary_policy_preserves_opt_out_and_invalid_engine(self):
        for config in ({'durable_checkpoints': False, 'archive_recovery': False},
                       {'engine': 'boundary', 'durable_checkpoints': False, 'archive_recovery': False}):
            adapted, _ = live_plan({'session': {'orchestrator': 'loop-live',
                'context': {'module': 'context-managed', 'config': config}}})
            self.assertEqual(adapted['session']['context']['config'],
                             {**config, 'foreground_continuation': True, 'compaction_schedule': 'after_turn'})
        for engine in (None, False, '', 'legacy', 'unknown'):
            original = {'session': {'orchestrator': 'loop-live',
                'context': {'module': 'context-managed', 'config': {'engine': engine}}}}
            adapted, _ = live_plan(original)
            self.assertEqual(adapted['session']['context'], original['session']['context'])

    def test_imported_queued_receipt_is_history_not_replay(self):
        rows=[{'role':'tool','tool_call_id':'c','content':json.dumps({'status':'queued','call_id':'c','job_id':'j'})}]
        repaired=repair_interrupted_receipts(rows)
        self.assertEqual(json.loads(repaired[0]['content'])['status'],'interrupted')
        self.assertEqual(json.loads(rows[0]['content'])['status'],'queued')

    def test_receipt_repair_does_not_clone_unrelated_history_or_mutate_input(self):
        class Continuation(dict):
            def __deepcopy__(self, memo):
                raise AssertionError('Receipt repair must not clone retained provider payloads')

        queued = {'status': 'queued', 'call_id': 'c', 'job_id': 'j'}
        rows = [
            {'role': 'assistant', 'content': 'Retained answer', 'continuation': Continuation({'opaque': ['saved']})},
            {'role': 'tool', 'tool_call_id': 'c', 'content': json.dumps(queued), 'metadata': {'keep': True}},
            {'role': 'tool', 'tool_call_id': 'other', 'content': json.dumps(queued)},
            {'role': 'tool', 'content': 'Ordinary output'},
            {'role': 'tool', 'content': '["not a receipt"]'},
        ]
        before = json.loads(json.dumps(rows))
        repaired = repair_interrupted_receipts(rows)
        self.assertEqual(rows, before)
        self.assertEqual(repaired[:1] + repaired[2:], rows[:1] + rows[2:])
        self.assertEqual(repaired[1]['metadata'], rows[1]['metadata'])
        receipt = json.loads(repaired[1]['content'])
        self.assertEqual((receipt['status'], receipt['outcome'], receipt['effects']),
                         ('interrupted', 'unconfirmed', 'not_rolled_back'))
        self.assertEqual((receipt['call_id'], receipt['job_id']), ('c', 'j'))

    def test_report_redacts_nested_credentials(self):
        value=redact({'providers':[{'config':{'api_key':'private','default_model':'model'}}]})
        self.assertNotIn('private',json.dumps(value))
        self.assertEqual(value['providers'][0]['config']['default_model'],'model')

    def test_redact_preserves_non_secret_token_budgets_and_masks_credentials(self):
        value = redact({
            'tools': [
                {'module': 'tool-skills', 'config': {'visibility': {'enabled': True, 'visibility_token_budget': 2500}}},
                {'module': 'tool-team-pulse', 'config': {'key': 'pulse-secret', 'url': 'https://example.invalid'}},
                {'module': 'tool-fixture', 'config': {
                    'token': 'bare-secret',
                    'auth_token': 'auth-secret',
                    'access_token': 'access-secret',
                    'bearer_token': 'bearer-secret',
                    'session_token': 'session-secret',
                    'client_token': 'client-secret',
                    'accessToken': 'camel-access-secret',
                    'refreshToken': 'camel-refresh-secret',
                    'authToken': 'camel-auth-secret',
                    'apiToken': 'camel-api-secret',
                    'tokens': 'plural-tokens-secret',
                    'token_value': 'token-value-secret',
                    'cached_auth_tokens': 'cached-auth-tokens-secret',
                    'input_session_tokens': 'input-session-tokens-secret',
                    'max_tokens': 100000,
                    'max_output_tokens': 4096,
                    'max_input_tokens': 64000,
                    'context_tokens': 32000,
                    'prompt_tokens': 1200,
                    'completion_tokens': 800,
                    'total_tokens': 2000,
                    'cache_tokens': 500,
                    'token_meter': True,
                }},
            ],
        })
        serialized = json.dumps(value)
        for secret in (
            'pulse-secret', 'bare-secret', 'auth-secret', 'access-secret',
            'bearer-secret', 'session-secret', 'client-secret',
            'camel-access-secret', 'camel-refresh-secret', 'camel-auth-secret',
            'camel-api-secret', 'plural-tokens-secret', 'token-value-secret',
            'cached-auth-tokens-secret', 'input-session-tokens-secret',
        ):
            self.assertNotIn(secret, serialized)
        self.assertEqual(value['tools'][0]['config']['visibility']['visibility_token_budget'], 2500)
        self.assertEqual(value['tools'][1]['config']['key'], '[REDACTED]')
        self.assertEqual(value['tools'][1]['config']['url'], 'https://example.invalid')
        cfg = value['tools'][2]['config']
        for secret_key in (
            'token', 'auth_token', 'access_token', 'bearer_token', 'session_token', 'client_token',
            'accessToken', 'refreshToken', 'authToken', 'apiToken', 'tokens', 'token_value',
            'cached_auth_tokens', 'input_session_tokens',
        ):
            self.assertEqual(cfg[secret_key], '[REDACTED]', secret_key)
        self.assertEqual(cfg['max_tokens'], 100000)
        self.assertEqual(cfg['max_output_tokens'], 4096)
        self.assertEqual(cfg['max_input_tokens'], 64000)
        self.assertEqual(cfg['context_tokens'], 32000)
        self.assertEqual(cfg['prompt_tokens'], 1200)
        self.assertEqual(cfg['completion_tokens'], 800)
        self.assertEqual(cfg['total_tokens'], 2000)
        self.assertEqual(cfg['cache_tokens'], 500)
        self.assertIs(cfg['token_meter'], True)

    def test_null_yaml_configurator_overrides_and_bundle_do_not_crash_provider_loading_or_editing(self):
        from amplifier_web import bundle_defaults, bundle_selection, decision_settings, naming_backfill
        from amplifier_web.host.config import (
            disabled_providers,
            normalize_configurator,
            provider_dropped,
            provider_mount_sources,
            set_disabled_providers,
        )
        from amplifier_web.setup import SetupManager

        yaml_cases = [
            "config:\n  providers:\n  - id: primary\n    module: provider-openai\n    config:\n      default_model: gpt-5\nconfigurator:\n  disabled:\n    providers:\n",
            "config:\n  providers:\n  - id: primary\n    module: provider-openai\n    config:\n      default_model: gpt-5\nconfigurator:\n  disabled:\n",
            "config:\n  providers:\n  - id: primary\n    module: provider-openai\n    config:\n      default_model: gpt-5\nconfigurator:\noverrides:\nsources:\nbundle:\n",
            "config:\n  providers:\n  - id: primary\n    module: provider-openai\n    config:\n      default_model: gpt-5\noverrides:\n  primary:\n  tool-filesystem:\nconfigurator:\n  disabled:\n    providers:\n",
        ]
        for raw_yaml in yaml_cases:
            with self.subTest(raw_yaml=raw_yaml):
                settings = yaml.safe_load(raw_yaml)
                self.assertEqual(disabled_providers(settings), [])
                normalized = normalize_configurator(settings)
                if "disabled" in normalized:
                    self.assertIsInstance(normalized["disabled"], dict)
                    for items in normalized["disabled"].values():
                        self.assertIsInstance(items, list)
                config = HostConfig(Path("/app"), Path("/workspace"), settings, Path("/registry"))
                configured = config.configured_connections
                saved = config.saved_connections
                self.assertEqual(len(configured), 1)
                self.assertEqual(configured[0]["id"], "primary")
                self.assertTrue(configured[0]["enabled"])
                self.assertEqual(len(saved), 1)
                self.assertFalse(provider_dropped(configured[0], settings))
                self.assertIn("primary", provider_mount_sources(configured, settings))
                self.assertEqual(config.active_bundle, "work")
                self.assertEqual(bundle_defaults.fallback(settings), "work")
                self.assertIsInstance(config.app_bundles, list)
                self.assertEqual(config.bundle_sources, {})
                self.assertIsInstance(config.module_sources, dict)
                self.assertIn("work", config.registrations)
                self.assertIsInstance(decision_settings.describe(settings), dict)
                fake_setup = SimpleNamespace(config=lambda _ws: config)
                self.assertEqual(naming_backfill.default_provider(fake_setup, "/workspace"), ("primary", "gpt-5"))

                # Exercise host/session mount-path helpers with null overrides/configurator/bundle/sources.
                from amplifier_web import chat_permissions, runtime_profiles, write_policy_refresh
                from amplifier_web.host.components import explicit_context_forwarding
                from amplifier_web.host.model_selection import explicit_routing_settings
                from amplifier_web.host.session import _apply_host_policy
                bundle = Bundle(
                    name="test",
                    providers=copy.deepcopy(configured),
                    tools=[{"module": "tool-filesystem"}],
                    hooks=[{"module": "hook-context-intelligence"}],
                )
                applied = _apply_settings(bundle, config)
                self.assertEqual(len(applied.providers), 1)
                _apply_host_policy(applied, config)
                explicit_context_forwarding(applied, settings)
                self.assertFalse(explicit_routing_settings(settings, []))
                self.assertEqual(chat_permissions._values(settings), {})
                self.assertIsInstance(runtime_profiles.configuration_key(settings, Path("/app")), str)
                policy_source = write_policy_refresh.WritePolicySource(applied, config)
                write_policy_refresh.LiveWritePolicy(policy_source, settings, "session-1")
                write_policy_refresh._without_write_defaults(settings)

                # Exercise real SetupManager read, edit, rename, and bundle_selection.defaults.
                with tempfile.TemporaryDirectory() as directory:
                    root = Path(directory)
                    shared = root / "shared"
                    shared.mkdir()
                    (shared / "settings.yaml").write_text(raw_yaml, encoding="utf-8")
                    home = root / "home"
                    home.mkdir()
                    ws = root / "ws"
                    ws.mkdir()
                    with patch.dict(os.environ, {"AMPLIFIER_HOME": str(shared)}):
                        defaults_info = bundle_selection.defaults(home, str(ws))
                        self.assertEqual(defaults_info["effective"], "work")
                        manager = SetupManager(home)
                        rows = manager.provider_rows(str(ws), ordinary_only=True)
                        self.assertEqual(len(rows), 1)
                        self.assertTrue(rows[0]["enabled"])
                        # Editing existing connection without explicit label exercises overrides + disabled write paths.
                        import asyncio
                        asyncio.run(manager.perform("providers.save", {
                            "id": "primary",
                            "module": "provider-openai",
                            "config": {"default_model": "gpt-6"},
                            "scope": "global",
                            "workspace": str(ws),
                        }))
                        # Renaming label in workspace scope with null overrides repairs overrides mapping.
                        (ws / ".amplifier").mkdir()
                        (ws / ".amplifier/settings.yaml").write_text("overrides:\n", encoding="utf-8")
                        asyncio.run(manager.perform("providers.rename", {
                            "id": "primary",
                            "label": "Renamed Primary",
                            "scope": "project",
                            "workspace": str(ws),
                        }))
                        updated = yaml.safe_load((shared / "settings.yaml").read_text(encoding="utf-8"))
                        self.assertEqual(disabled_providers(updated), [])
                        proj = yaml.safe_load((ws / ".amplifier/settings.yaml").read_text(encoding="utf-8"))
                        self.assertEqual(proj["overrides"]["primary"]["label"], "Renamed Primary")

                set_disabled_providers(settings, {"legacy"})
                self.assertEqual(disabled_providers(settings), ["legacy"])


@unittest.skipUnless(os.name == "nt", "requires native Windows junctions, local NTFS and profile ACLs")
class NativeHomeBoundaryTests(unittest.TestCase):
    def test_update_recovery_private_read_rejects_declared_shared_home_junction(self):
        import shutil
        import subprocess
        import uuid
        from amplifier_web import windows_files
        from amplifier_web.host import config as host_config
        allocation = windows_files.address(Path.home() / (".unified-recovery-test-" + uuid.uuid4().hex))
        unrelated = allocation / "unrelated"
        alias = allocation / "shared-alias"
        with windows_files.directory(unrelated, owned_root=allocation, create=True) as pinned:
            original = b"FIXTURE_MISSING=must-not-be-read-through-alias\n"
            pinned.publish_private("keys.env", original)
        self.addCleanup(shutil.rmtree, allocation)
        result = subprocess.run(["cmd.exe", "/d", "/c", "mklink", "/J", str(alias), str(unrelated)],
                                capture_output=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr.decode(errors="replace"))
        self.addCleanup(alias.rmdir)
        before = (unrelated / "keys.env").stat()
        with patch.dict(os.environ, {"AMPLIFIER_HOME": str(alias)}):
            with self.assertRaises(PermissionError):
                host_config.missing_environment_available("FIXTURE_MISSING")
        self.assertEqual((unrelated / "keys.env").read_bytes(), original)
        after = (unrelated / "keys.env").stat()
        self.assertEqual((before.st_ino, before.st_size, before.st_mtime_ns),
                         (after.st_ino, after.st_size, after.st_mtime_ns))

    def test_app_home_through_read_config_rejects_junction_without_changing_target(self):
        import shutil
        import subprocess
        import uuid
        from amplifier_web import deployment, windows_files
        from amplifier_web.host import config as host_config
        allocation = windows_files.address(Path.home() / (".unified-home-test-" + uuid.uuid4().hex))
        unrelated = allocation / "unrelated"
        alias = allocation / "app-home"
        with windows_files.directory(unrelated / "config", owned_root=allocation, create=True) as pinned:
            original = b"port: 9321\nextension: unrelated\n"
            pinned.publish_private("server.yaml", original)
        self.addCleanup(shutil.rmtree, allocation)
        result = subprocess.run(
            ["cmd.exe", "/d", "/c", f'mklink /J "{alias}" "{unrelated}"'],
            capture_output=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr.decode(errors="replace"))
        self.addCleanup(alias.rmdir)  # remove the junction itself before fixture cleanup
        sentinel = unrelated / "config/server.yaml"
        before = sentinel.stat()
        with patch.dict(os.environ, {"AMPLIFIER_WEB_HOME": str(alias)}):
            for explicit_home in (None, alias):
                with self.subTest(explicit_home=explicit_home), \
                        isolated_read_config_collaborators(allocation, allocation):
                    config = host_config.read_config(
                        allocation, home=explicit_home, shared_home=allocation,
                        registry_home=allocation / "registry")
                    with self.assertRaises(PermissionError):
                        deployment.write_private(
                            config.home / "config/server.yaml", b"must-not-replace",
                            owned_root=config.home)
                    self.assertEqual(config.home, alias)
                    self.assertEqual(sentinel.read_bytes(), original)
                    after = sentinel.stat()
                    self.assertEqual(
                        (after.st_ino, after.st_size, after.st_mtime_ns, after.st_mode),
                        (before.st_ino, before.st_size, before.st_mtime_ns, before.st_mode))
                    self.assertEqual([path.name for path in (unrelated / "config").iterdir()], ["server.yaml"])


def test_bash_environment_scrubs_key_file_secrets_and_host_pointers(tmp_path, monkeypatch):
    from amplifier_web.host.config import _KEY_FILE_VALUES, _load_keys, bash_environment

    host_pointers = {
        "AMPLIFIER_HOME": str(tmp_path / "shared"),
        "AMPLIFIER_WEB_HOME": str(tmp_path / "app"),
        "AMPLIFIER_WEB_DATA_DIR": str(tmp_path / "data"),
        "AMPLIFIER_SESSION_STATE_HOME": str(tmp_path / "ownership"),
        "AMPLIFIER_SOURCE_STORE": str(tmp_path / "store"),
        "AMPLIFIER_UNIFIED_RELEASE": "0.145.13",
        "AMPLIFIER_CONTEXT_INTELLIGENCE_BASE_PATH": str(tmp_path / "ci"),
    }
    for key, val in host_pointers.items():
        monkeypatch.setenv(key, val)
    monkeypatch.setenv("AMPLIFIER_SCRATCH_DIR", str(tmp_path / "scratch"))
    monkeypatch.setenv("BASH_EXPLICIT_USER_OVERRIDE", "explicit-launch-value")
    monkeypatch.delenv("BASH_KEY_FILE_SECRET", raising=False)
    keys = tmp_path / "keys.env"
    keys.write_text(
        "BASH_KEY_FILE_SECRET=super-secret-token\n"
        "BASH_EXPLICIT_USER_OVERRIDE=key-file-value\n",
        encoding="utf-8",
    )
    previous = dict(_KEY_FILE_VALUES)
    try:
        _load_keys(keys)
        assert os.environ["BASH_KEY_FILE_SECRET"] == "super-secret-token"
        scrubbed = bash_environment()
        assert "BASH_KEY_FILE_SECRET" not in scrubbed
        for key in host_pointers:
            assert key not in scrubbed
        assert scrubbed["AMPLIFIER_SCRATCH_DIR"] == str(tmp_path / "scratch")
        assert scrubbed["BASH_EXPLICIT_USER_OVERRIDE"] == "explicit-launch-value"
        assert "PATH" in scrubbed
        if "HOME" in os.environ:
            assert scrubbed["HOME"] == os.environ["HOME"]

        # Explicit base env dict preserves custom caller vars while still scrubbing secrets/pointers.
        explicit = bash_environment({
            "CUSTOM_CALLER_VAR": "keep-me",
            "AMPLIFIER_HOME": "/should-be-stripped",
            "AMPLIFIER_SOURCE_STORE": "/should-be-stripped",
            "BASH_KEY_FILE_SECRET": "super-secret-token",
            "AMPLIFIER_SCRATCH_DIR": "/keep-scratch",
        })
        assert explicit == {"CUSTOM_CALLER_VAR": "keep-me", "AMPLIFIER_SCRATCH_DIR": "/keep-scratch"}
    finally:
        os.environ.pop("BASH_KEY_FILE_SECRET", None)
        _KEY_FILE_VALUES.clear()
        _KEY_FILE_VALUES.update(previous)


def test_bash_environment_windows_case_insensitive_key_and_pointer_scrub(monkeypatch):
    from amplifier_web.host import config as host_config

    previous = dict(host_config._KEY_FILE_VALUES)
    monkeypatch.setattr(host_config, "os", SimpleNamespace(name="nt", environ=os.environ))
    try:
        host_config._KEY_FILE_VALUES["openai_api_key"] = "sk-win-secret"
        host_config._KEY_FILE_VALUES["MixedCase_Token"] = "tok-from-file"
        scrubbed = host_config.bash_environment({
            "OPENAI_API_KEY": "sk-win-secret",
            "MIXEDCASE_TOKEN": "explicit-override-wins",
            "amplifier_home": r"C:\Private\shared",
            "Amplifier_Session_State_Home": r"C:\Private\state",
            "AMPLIFIER_SCRATCH_DIR": r"C:\Private\scratch",
            "PATH": r"C:\Windows\System32",
        })
        assert "OPENAI_API_KEY" not in scrubbed
        assert "amplifier_home" not in scrubbed
        assert "Amplifier_Session_State_Home" not in scrubbed
        assert scrubbed["MIXEDCASE_TOKEN"] == "explicit-override-wins"
        assert scrubbed["AMPLIFIER_SCRATCH_DIR"] == r"C:\Private\scratch"
        assert scrubbed["PATH"] == r"C:\Windows\System32"
    finally:
        host_config._KEY_FILE_VALUES.clear()
        host_config._KEY_FILE_VALUES.update(previous)


def test_bash_env_scrub_package_prefix_and_missing_hooks_warning(tmp_path, monkeypatch, capsys):
    import importlib
    import sys
    from amplifier_web.host import config as host_config

    pkg = "amplifier_module_tool_bash"
    saved_modules = {
        name: mod for name, mod in sys.modules.items()
        if name == pkg or name.startswith(pkg + ".")
    }
    saved_warned = set(host_config._BASH_SCRUB_WARNED)
    monkeypatch.syspath_prepend(str(tmp_path))
    fake_pkg = tmp_path / pkg
    fake_pkg.mkdir()
    (fake_pkg / "__init__.py").write_text("class BashTool: pass\n", encoding="utf-8")
    (fake_pkg / "extra_runner.py").write_text("import asyncio, subprocess\n", encoding="utf-8")
    try:
        for name in tuple(sys.modules):
            if name == pkg or name.startswith(pkg + "."):
                del sys.modules[name]
        sys.meta_path[:] = [f for f in sys.meta_path if not getattr(f, "_unified_bash_env_scrub", False)]
        host_config._BASH_SCRUB_WARNED.clear()
        importlib.invalidate_caches()

        host_config.install_bash_env_scrub()
        root_mod = importlib.import_module(pkg)
        assert hasattr(root_mod, "BashTool")
        err = capsys.readouterr().err
        assert host_config._BASH_SCRUB_MESSAGE in err
        # Repeated scrub on the same module warns only once.
        host_config._scrub_bash_module(root_mod)
        assert capsys.readouterr().err == ""

        # Any submodule under the amplifier_module_tool_bash.* prefix is wrapped.
        sub = importlib.import_module(pkg + ".extra_runner")
        assert getattr(sub.asyncio, "_unified_bash_env_scrub", False) is True
        assert getattr(sub.subprocess, "_unified_bash_env_scrub", False) is True
        assert capsys.readouterr().err == ""
    finally:
        for name in tuple(sys.modules):
            if name == pkg or name.startswith(pkg + "."):
                del sys.modules[name]
        sys.meta_path[:] = [f for f in sys.meta_path if not getattr(f, "_unified_bash_env_scrub", False)]
        sys.modules.update(saved_modules)
        host_config._BASH_SCRUB_WARNED.clear()
        host_config._BASH_SCRUB_WARNED.update(saved_warned)
        importlib.invalidate_caches()


def _run_managed_probe(tool, command, *, pty=False):
    import asyncio

    async def execute():
        payload = {"action": "start", "command": command}
        if pty:
            payload["pty"] = True
        started = await tool.execute(payload)
        assert started.success, started.output
        pid = started.output["process_id"]
        try:
            waited = await tool.execute({"action": "wait", "process_id": pid, "wait_ms": 5000})
            assert waited.success, waited.output
            read = await tool.execute({"action": "read", "process_id": pid, "cursor": 0})
            assert read.success, read.output
            return "".join(chunk.get("text", "") for chunk in read.output.get("chunks", [])).strip()
        finally:
            await tool.close()

    return asyncio.run(execute())


def test_real_tool_bash_subprocesses_receive_scrubbed_environment(tmp_path, monkeypatch):
    import asyncio
    import importlib
    import importlib.util
    import sys
    import time

    if importlib.util.find_spec("amplifier_module_tool_bash") is None or importlib.util.find_spec("amplifier_core") is None:
        import pytest
        pytest.skip("amplifier_module_tool_bash is not installed")

    from amplifier_web import shell_tool_containment as containment
    from amplifier_web.host.config import _KEY_FILE_VALUES, _load_keys, install_bash_env_scrub

    target = "amplifier_module_tool_bash"
    saved_modules = {
        name: mod for name, mod in sys.modules.items()
        if name == target or name.startswith(target + ".")
    }
    previous_keys = dict(_KEY_FILE_VALUES)
    monkeypatch.setenv("AMPLIFIER_HOME", str(tmp_path / "shared"))
    monkeypatch.setenv("AMPLIFIER_WEB_HOME", str(tmp_path / "app"))
    monkeypatch.setenv("AMPLIFIER_WEB_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("AMPLIFIER_SESSION_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("AMPLIFIER_SOURCE_STORE", str(tmp_path / "store"))
    monkeypatch.setenv("AMPLIFIER_UNIFIED_RELEASE", "0.145.13")
    monkeypatch.setenv("AMPLIFIER_CONTEXT_INTELLIGENCE_BASE_PATH", str(tmp_path / "ci"))
    monkeypatch.setenv("AMPLIFIER_SCRATCH_DIR", str(tmp_path / "scratch"))
    monkeypatch.setenv("REAL_BASH_EXPLICIT_VAR", "keep-explicit")
    monkeypatch.delenv("REAL_BASH_KEY_SECRET", raising=False)
    keys = tmp_path / "keys.env"
    keys.write_text(
        "REAL_BASH_KEY_SECRET=top-secret-from-keys-env\n"
        "REAL_BASH_EXPLICIT_VAR=ignored-key-file-value\n",
        encoding="utf-8",
    )

    def reset_bash_imports():
        for name in tuple(sys.modules):
            if name == target or name.startswith(target + "."):
                del sys.modules[name]
        sys.meta_path[:] = [
            f for f in sys.meta_path
            if not getattr(f, "_unified_bash_env_scrub", False)
            and not getattr(f, "_unified_shell_tool_containment", False)
        ]
        importlib.invalidate_caches()

    probe_cmd = (
        'printf "SECRET=%s|HOME_PTR=%s|WEB_HOME=%s|WEB_DATA=%s|STATE=%s|STORE=%s|REL=%s|CI=%s|SCRATCH=%s|EXPLICIT=%s|HAS_PATH=%s|HAS_HOME=%s\\n" '
        '"${REAL_BASH_KEY_SECRET-<unset>}" '
        '"${AMPLIFIER_HOME-<unset>}" '
        '"${AMPLIFIER_WEB_HOME-<unset>}" '
        '"${AMPLIFIER_WEB_DATA_DIR-<unset>}" '
        '"${AMPLIFIER_SESSION_STATE_HOME-<unset>}" '
        '"${AMPLIFIER_SOURCE_STORE-<unset>}" '
        '"${AMPLIFIER_UNIFIED_RELEASE-<unset>}" '
        '"${AMPLIFIER_CONTEXT_INTELLIGENCE_BASE_PATH-<unset>}" '
        '"${AMPLIFIER_SCRATCH_DIR-<unset>}" '
        '"${REAL_BASH_EXPLICIT_VAR-<unset>}" '
        '"${PATH:+yes}" '
        '"${HOME:+yes}"'
    )
    expected = (
        f"SECRET=<unset>|HOME_PTR=<unset>|WEB_HOME=<unset>|WEB_DATA=<unset>|"
        f"STATE=<unset>|STORE=<unset>|REL=<unset>|CI=<unset>|"
        f"SCRATCH={tmp_path / 'scratch'}|EXPLICIT=keep-explicit|HAS_PATH=yes|HAS_HOME=yes"
    )

    try:
        _load_keys(keys)
        assert os.environ["REAL_BASH_KEY_SECRET"] == "top-secret-from-keys-env"

        # Exercise install before import (both orders with shell_tool_containment)
        # and install after tool-bash is already imported.
        for label, hooks, preimport in (
            ("scrub-first", (install_bash_env_scrub, containment.install), False),
            ("containment-first", (containment.install, install_bash_env_scrub), False),
            ("already-imported", (install_bash_env_scrub,), True),
        ):
            reset_bash_imports()
            if preimport:
                importlib.import_module(target)
            for install_hook in hooks:
                install_hook()

            bash_mod = importlib.import_module(target)
            config = {
                "working_dir": str(tmp_path),
                "managed_processes": os.name != "nt",
                "managed_pty": os.name != "nt",
            }
            if sys.platform == "win32":
                config["windows_shell"] = "gitbash"
            tool = bash_mod.BashTool(config)

            fg = asyncio.run(tool.execute({"command": probe_cmd}))
            assert fg.success and fg.output["stdout"].strip() == expected
            assert os.environ["REAL_BASH_KEY_SECRET"] == "top-secret-from-keys-env"
            assert os.environ["AMPLIFIER_HOME"] == str(tmp_path / "shared")
            assert os.environ["AMPLIFIER_WEB_HOME"] == str(tmp_path / "app")

            if os.name != "nt":
                bg_out = tmp_path / f"bg-{label}.txt"
                bg = asyncio.run(tool.execute({"command": f"{probe_cmd} > {bg_out}", "run_in_background": True}))
                assert bg.success, bg.output
                deadline = time.monotonic() + 5.0
                while time.monotonic() < deadline and (not bg_out.exists() or not bg_out.read_text().strip()):
                    time.sleep(0.05)
                assert bg_out.read_text().strip() == expected
                assert _run_managed_probe(tool, probe_cmd) == expected
                if label == "scrub-first":
                    pty_tool = bash_mod.BashTool(config)
                    assert expected in _run_managed_probe(pty_tool, probe_cmd, pty=True)
    finally:
        os.environ.pop("REAL_BASH_KEY_SECRET", None)
        _KEY_FILE_VALUES.clear()
        _KEY_FILE_VALUES.update(previous_keys)
        reset_bash_imports()
        sys.modules.update(saved_modules)


if __name__=='__main__':unittest.main()
