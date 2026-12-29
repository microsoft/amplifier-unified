"""Synthetic stub-provider A/B regression tests for #2847 and #1201.

Verifies:
1. Existing inherited conversations preserve provider A across `providers.reorder`,
   configuration refresh, and full host/worker restart (and explicit `provider.reset`
   still works when requested by the user).
2. Explicit-selection control conversations keep provider A across reorder and restart.
3. New conversations created after reorder use provider B, and the provider displayed
   before sending matches the actual provider used on the first request without
   silently reverting to a CLI default (#1201).
4. Persistent new-chat-only defaults round-trip cleanly via host state and `app_control`
   (both `app` and `workspace` scopes, plus clear) without redirecting existing chats.
5. Negative controls for invalid, disabled, non-chat, removed, and unauthorized
   provider defaults fail closed without silent provider substitution.
"""
import asyncio
import copy
import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml
from amplifier_core import ProviderInfo
from amplifier_core.message_models import ChatRequest
from amplifier_foundation import Bundle
from amplifier_module_loop_live.orchestrator import BundleLiveOrchestrator
from configuration_admin import authorized_admin
import test_worker_install_overrides as worker_fixtures

from amplifier_web import draft_defaults, new_chat, provider_environment, provider_probe, runtime_controls, runtime_worker
from amplifier_web.draft_defaults_probe import query as probe_draft_defaults
from amplifier_web.host import config as host_config, session as host_session
from amplifier_web.host.model_selection import ProviderSelectionError
from amplifier_web.management import Management
from amplifier_web.new_chat import (
    clear_inherited_selection,
    establish_inherited,
    inherited_candidate,
    load_inherited_selection,
    normalize_inherited_selection,
    save_inherited_selection,
)
from amplifier_web.provider_isolation import UnavailableProvider, require_available, require_selected
from amplifier_web.runtime import RuntimeManager
from amplifier_web.runtime_controls import RuntimeControls
from amplifier_web.service import AppError, AppService
from amplifier_web.setup import SetupManager


async def settle(service):
    for _ in range(100):
        tasks = list(service.tasks)
        if not tasks:
            return
        await asyncio.gather(*tasks)
    pytest.fail('AppService background tasks did not settle')


class StubProvider:
    """In-process synthetic provider that records every actual execution call."""

    def __init__(self, config):
        self.config = copy.deepcopy(config)
        self.priority = config.get('priority', 100)
        self.default_model = config.get('default_model', 'default-model')
        self.calls = []

    def get_info(self):
        return ProviderInfo(
            id=self.config.get('stub_kind', 'stub'),
            display_name=self.config.get('display_name', 'Stub Provider'),
            defaults={
                'model': self.default_model,
                'reasoning_effort': self.config.get('reasoning_effort'),
            },
        )

    def get_config_schema(self):
        return {
            'fields': [{
                'id': 'reasoning_effort',
                'field_type': 'choice',
                'choices': ['low', 'medium', 'high'],
                'required': False,
            }]
        }

    async def list_models(self):
        return [
            {'id': self.default_model},
            {'id': f'{self.default_model}-alt'},
        ]

    async def complete(self, request, **kwargs):
        self.calls.append({
            'model': kwargs.get('model') or request.model or self.default_model,
            'effort': kwargs.get('reasoning_effort') or request.reasoning_effort or self.config.get('reasoning_effort'),
        })
        return f"reply-from-{self.config.get('display_name', 'stub')}"


class SyntheticABHarness:
    """Drives real shared settings, real draft_defaults_probe, real RuntimeControls,
    real BundleLiveOrchestrator, real host_session inherited-selection logic,
    and real AppService + app_control without external network or module installs."""

    def __init__(self, tmp_path, monkeypatch):
        self.tmp_path = tmp_path
        self.home = tmp_path / 'app'
        self.shared = tmp_path / 'shared'
        self.workspace = tmp_path / 'workspace'
        self.home.mkdir()
        self.shared.mkdir()
        self.workspace.mkdir()
        monkeypatch.setenv('AMPLIFIER_WEB_HOME', str(self.home))
        monkeypatch.setenv('AMPLIFIER_HOME', str(self.shared))
        self.settings_path = self.shared / 'settings.yaml'
        self.rows = [
            {
                'module': 'provider-stub-a',
                'id': 'provider-a',
                'label': 'Provider A',
                'config': {
                    'display_name': 'Provider A',
                    'stub_kind': 'stub-a',
                    'base_url': 'https://stub-a.invalid',
                    'priority': 1,
                    'default_model': 'model-a',
                    'reasoning_effort': 'low',
                },
            },
            {
                'module': 'provider-stub-b',
                'id': 'provider-b',
                'label': 'Provider B',
                'config': {
                    'display_name': 'Provider B',
                    'stub_kind': 'stub-b',
                    'base_url': 'https://stub-b.invalid',
                    'priority': 2,
                    'default_model': 'model-b',
                    'reasoning_effort': 'high',
                },
            },
        ]
        self.save_settings()
        monkeypatch.setattr(host_session, 'load_root_bundle', self._load_root_bundle)
        monkeypatch.setattr(provider_environment, 'provider_class', lambda module: StubProvider)
        monkeypatch.setattr(provider_probe, 'provider_class', lambda module: StubProvider)
        monkeypatch.setattr(draft_defaults, 'resolve_defaults', self._resolve_defaults)
        async def stub_probe(manager, action, args, workspace):
            return {'models': [], 'modelsProviderId': args.get('id')}
        monkeypatch.setattr(SetupManager, 'probe', stub_probe)
        self.service = self._make_service()

    def save_settings(self, rows=None):
        if rows is not None:
            self.rows = rows
        self.settings_path.write_text(
            yaml.safe_dump({'bundle': {'active': 'stub-bundle'}, 'config': {'providers': self.rows}}),
            encoding='utf-8',
        )

    def _make_service(self):
        service = AppService(self.home, workspace=str(self.workspace))
        service.management = Management(service)
        return service

    async def restart_service(self):
        await self.service.close()
        self.service = self._make_service()
        return self.service

    async def close(self):
        await self.service.close()

    async def _load_root_bundle(self, conf, bundle, **kwargs):
        loaded = Bundle.from_dict({'bundle': {'name': bundle or 'stub-bundle'}})
        loaded = host_session._apply_settings(loaded, conf)
        return None, loaded, None

    async def _resolve_defaults(self, home, workspace, bundle=None, app_bundle=None, **kwargs):
        chosen = bundle or app_bundle or 'stub-bundle'
        result = await probe_draft_defaults({
            'home': str(home),
            'workspace': str(workspace),
            'bundle': chosen,
            'globalOnly': kwargs.get('global_only', False),
            **({'sessionId': kwargs['session_id']} if kwargs.get('session_id') else {}),
        })
        return {**result, 'bundle': chosen}

    async def warm_draft_defaults(self, workspace=None, bundle='stub-bundle', global_only=False):
        ws = str(workspace or self.workspace)
        args = {'bundle': bundle}
        if global_only:
            args['location'] = {'kind': 'managed'}
        else:
            args['workspace'] = ws
        await self.service.dispatch('configuration.defaults', args)
        await settle(self.service)
        key = json.dumps(['' if global_only else ws, bundle] + (['managed'] if global_only else []),
                         separators=(',', ':'), ensure_ascii=False)
        return self.service.state.get('draftDefaults', {}).get(key)

    async def execute_turn(self, session_id, *, replace_saved_selection=False, explicit_reset=False):
        """Mount a fresh worker-equivalent session with real settings, real
        inherited-selection binding, real RuntimeControls.restore()/persist(),
        and execute one actual ChatRequest against the resolved provider."""
        session = self.service._session(session_id)
        establish_inherited(self.home, session)  # RuntimeManager.start does this.
        runtime_id = session.get('runtimeSessionId') or session.get('nativeIdentity') or session['id']
        conf = host_config.load_config(session['workspace'], home=self.home)
        _, loaded, _ = await self._load_root_bundle(conf, session.get('bundle') or 'stub-bundle')
        providers = {
            (row.get('instance_id') or row.get('id')): StubProvider(row.get('config') or {})
            for row in loaded.providers
            if row.get('enabled') is not False
        }
        choices = [
            {
                'id': identity,
                'provider': provider.get_info().id,
                'model': provider.default_model,
                'effort': provider.config.get('reasoning_effort'),
            }
            for identity, provider in providers.items()
        ]
        loop = BundleLiveOrchestrator({})
        plan = {'session': {}, 'providers': loaded.providers}
        coordinator = SimpleNamespace(
            config=plan,
            session_state={},
            get=lambda name: {'providers': providers, 'orchestrator': loop, 'context': None}.get(name),
            get_capability=lambda name: None,
            register_capability=lambda *args: None,
        )

        # Mirror runtime_worker.py + host/session.py selection & inherited_selection resolution
        selection = copy.deepcopy(session.get('selection'))
        controls_path = self.home / 'sessions' / runtime_id / 'control-state.json'
        if not replace_saved_selection and controls_path.exists():
            saved_controls = json.loads(controls_path.read_text(encoding='utf-8'))
            if 'selection' in saved_controls:
                selection = saved_controls['selection']

        inherited_selection = None
        if not selection and not replace_saved_selection:
            inherited_selection = (
                load_inherited_selection(self.home, runtime_id)
                or normalize_inherited_selection(session.get('inheritedSelection'))
            )
        elif replace_saved_selection or selection:
            clear_inherited_selection(self.home, runtime_id)

        if selection:
            identity = selection.get('instance')
            if identity not in providers or not selection.get('model'):
                raise ProviderSelectionError('Root selection needs an available provider instance and model')
            loop.root_provider = host_session.SelectedProvider(providers[identity], selection)
        elif inherited_selection:
            identity = inherited_selection.get('instance')
            if not identity or identity not in providers:
                raise ProviderSelectionError(
                    f"This conversation's established provider '{identity}' is unavailable; select a connection explicitly."
                )
            require_available(coordinator, identity)
            host_session._install_inherited_selection(loop, coordinator, inherited_selection)

        require_selected(coordinator)
        selected = loop._select_provider(providers)
        selected_original = getattr(selected, 'original', selected)
        effective = selection or next((row for row in choices if providers[row['id']] is selected_original), None)
        if not selection and effective is not None:
            if inherited_selection:
                effective = {**effective}
                if inherited_selection.get('model'):
                    effective['model'] = inherited_selection['model']
            established = normalize_inherited_selection(effective)
            if established:
                save_inherited_selection(self.home, runtime_id, established)
                if not inherited_selection:
                    host_session._install_inherited_selection(loop, coordinator, established)

        # Exercise the REAL unmodified RuntimeControls.restore() and persist()!
        controls = RuntimeControls(
            SimpleNamespace(session_id=runtime_id, coordinator=coordinator, config=plan),
            SimpleNamespace(generation=None, queued_inputs=0),
        )
        try:
            await controls.restore()
            if explicit_reset:
                host_session.clear_inherited_selection_pin(loop)
                clear_inherited_selection(self.home, runtime_id)
                await controls.perform('provider.reset', {})
                session.pop('inheritedSelection', None)
                session['selection'] = None
            controls.persist()
            report = await controls.perform('configuration.providers')
            # Simulate host accept_report on runtime.ready
            from amplifier_web.conversation_models import accept_report
            accept_report(
                self.service,
                session,
                {'report': {'effective_selection': effective, 'selection': selection}},
            )
            # Execute an actual foreground LLM request through loop._select_provider(providers)!
            chosen_provider = loop._select_provider(providers)
            await chosen_provider.complete(ChatRequest(messages=[]))
            actual_calls = [
                {'instance': identity, **call}
                for identity, prov in providers.items()
                for call in prov.calls
            ]
            assert len(actual_calls) == 1
            return {
                'dispatch': actual_calls[0],
                'report': report,
                'effective': effective,
                'controls_saved': json.loads(controls_path.read_text(encoding='utf-8')),
            }
        finally:
            await controls.close()


@pytest.mark.asyncio
async def test_existing_inherited_conversation_keeps_provider_a_across_reorder_refresh_and_restart(
    tmp_path, monkeypatch
):
    """Exit (1): Existing inherited chats (started AND unstarted) preserve provider A
    across providers.reorder, configuration refresh, and full host/worker restart."""
    harness = SyntheticABHarness(tmp_path, monkeypatch)
    try:
        # Create two inherited conversations while provider-a is priority 1 (no explicit selection)
        c1_res = await harness.service.dispatch('session.create', {'workspace': str(harness.workspace)})
        c1_id = c1_res['sessionId']
        c_unstarted_res = await harness.service.dispatch('session.create', {'workspace': str(harness.workspace)})
        c_unstarted_id = c_unstarted_res['sessionId']
        assert harness.service._session(c1_id).get('selection') is None
        assert harness.service._session(c_unstarted_id).get('selection') is None

        # Turn 1 on C1 before reorder -> resolves provider-a via priority; control-state writes selection: null
        turn1 = await harness.execute_turn(c1_id)
        assert turn1['dispatch'] == {'instance': 'provider-a', 'model': 'model-a', 'effort': 'low'}
        assert turn1['controls_saved']['selection'] is None
        assert harness.service._session(c1_id)['inheritedSelection'] == {
            'instance': 'provider-a', 'model': 'model-a', 'effort': 'low'
        }

        # Reorder Preferred chat connection to put provider-b first (real providers.reorder action)
        reorder_res = await harness.service.dispatch('providers.reorder', {
            'ids': ['provider-b', 'provider-a'],
            'expectedIds': ['provider-a', 'provider-b'],
        })
        assert reorder_res['accepted'] is True
        await settle(harness.service)

        # Verify shared settings now rank provider-b above provider-a
        reordered_settings = yaml.safe_load(harness.settings_path.read_text(encoding='utf-8'))
        priorities = {row['id']: row['config']['priority'] for row in reordered_settings['config']['providers']}
        assert priorities['provider-b'] < priorities['provider-a']

        # Turn 2 on C1 after reorder + refresh -> MUST still execute on provider-a!
        turn2 = await harness.execute_turn(c1_id)
        assert turn2['dispatch'] == {'instance': 'provider-a', 'model': 'model-a', 'effort': 'low'}

        # Full host restart -> BOTH C1 (previously started) and C_unstarted (created before reorder)
        # MUST still execute on provider-a (even though control-state.json has selection: null)!
        await harness.restart_service()
        turn3 = await harness.execute_turn(c1_id)
        assert turn3['dispatch'] == {'instance': 'provider-a', 'model': 'model-a', 'effort': 'low'}

        turn_unstarted = await harness.execute_turn(c_unstarted_id)
        assert turn_unstarted['dispatch'] == {'instance': 'provider-a', 'model': 'model-a', 'effort': 'low'}

        # Explicit user provider.reset DOES clear the inherited pin and adopts provider-b
        turn_after_reset = await harness.execute_turn(c1_id, explicit_reset=True)
        assert turn_after_reset['dispatch'] == {'instance': 'provider-b', 'model': 'model-b', 'effort': 'high'}
    finally:
        await harness.close()


@pytest.mark.asyncio
async def test_explicit_selection_control_keeps_provider_a_across_reorder_and_restart(
    tmp_path, monkeypatch
):
    """Exit (2): Control conversation with explicit provider-a selection stays on provider-a
    across providers.reorder, refresh, and restart."""
    harness = SyntheticABHarness(tmp_path, monkeypatch)
    try:
        c2_res = await harness.service.dispatch('session.create', {
            'workspace': str(harness.workspace),
            'selection': {'instance': 'provider-a', 'model': 'model-a', 'effort': 'low'},
        })
        c2_id = c2_res['sessionId']

        turn1 = await harness.execute_turn(c2_id)
        assert turn1['dispatch'] == {'instance': 'provider-a', 'model': 'model-a', 'effort': 'low'}

        await harness.service.dispatch('providers.reorder', {
            'ids': ['provider-b', 'provider-a'],
            'expectedIds': ['provider-a', 'provider-b'],
        })
        await settle(harness.service)

        # Refresh + restart
        turn2 = await harness.execute_turn(c2_id)
        assert turn2['dispatch'] == {'instance': 'provider-a', 'model': 'model-a', 'effort': 'low'}

        await harness.restart_service()
        turn3 = await harness.execute_turn(c2_id)
        assert turn3['dispatch'] == {'instance': 'provider-a', 'model': 'model-a', 'effort': 'low'}
    finally:
        await harness.close()


@pytest.mark.asyncio
async def test_new_chat_after_reorder_uses_b_and_presend_matches_first_request_1201(
    tmp_path, monkeypatch
):
    """Exit (3) / #1201: New conversation created after reorder displays provider-b before
    sending and actually executes on provider-b on its first request without silently
    reverting to a CLI default."""
    harness = SyntheticABHarness(tmp_path, monkeypatch)
    try:
        # Reorder so provider-b is first
        await harness.service.dispatch('providers.reorder', {
            'ids': ['provider-b', 'provider-a'],
            'expectedIds': ['provider-a', 'provider-b'],
        })
        await settle(harness.service)

        # Pre-send draft defaults probe resolves provider-b
        draft = await harness.warm_draft_defaults()
        assert draft['effective'] == {'instance': 'provider-b', 'model': 'model-b', 'effort': 'high'}

        # Create new conversation C3 (no explicit selection argument)
        c3_res = await harness.service.dispatch('session.create', {
            'workspace': str(harness.workspace),
            'bundle': 'stub-bundle',
        })
        c3_id = c3_res['sessionId']
        c3 = harness.service._session(c3_id)

        # Pre-send displayed provider/model matches provider-b (and does not pin explicit selection)
        assert c3['initialModel']['instance'] == 'provider-b'
        assert c3['initialModel']['model'] == 'model-b'
        assert c3.get('selection') is None

        # Even if CLI shared settings drift back to provider-a before first request (#1201!),
        # the first request MUST still execute on the pre-send displayed provider-b!
        harness.save_settings([
            {**harness.rows[0], 'config': {**harness.rows[0]['config'], 'priority': 1}},
            {**harness.rows[1], 'config': {**harness.rows[1]['config'], 'priority': 2}},
        ])
        turn1 = await harness.execute_turn(c3_id)
        assert turn1['dispatch']['instance'] == c3['initialModel']['instance'] == 'provider-b'
        assert turn1['dispatch']['model'] == c3['initialModel']['model'] == 'model-b'
    finally:
        await harness.close()


@pytest.mark.asyncio
async def test_persistent_new_chat_default_round_trips_via_host_state_and_app_control(
    tmp_path, monkeypatch
):
    """Exit (4) + Exit (1) + #1201: Persistent new-chat-only default round-trips cleanly
    via host state and app_control, survives restart, applies to new chats (pre-send ==
    actual first request even while CLI priority still has A first), and NEVER redirects
    existing inherited conversations."""
    harness = SyntheticABHarness(tmp_path, monkeypatch)
    try:
        # Create existing inherited conversation C1 on provider-a (CLI priority 1)
        c1_id = (await harness.service.dispatch('session.create', {'workspace': str(harness.workspace)}))['sessionId']
        assert (await harness.execute_turn(c1_id))['dispatch']['instance'] == 'provider-a'

        # app_control lists both read and write actions
        actions = await harness.service.app_bridge('list_actions', {'prefix': 'newChat.'}, c1_id)
        action_names = {item['name'] for item in actions['items']}
        assert {'newChat.default.get', 'newChat.default.set'} <= action_names

        # Initial read parity via get_state and app_control dispatch
        initial_state = await harness.service.app_bridge('get_state', {'path': '/newChatDefaults'}, c1_id)
        initial_map = {item['key']: item['value'] for item in initial_state['items']}
        assert initial_map['effective'] is None
        initial_read = await harness.service.app_bridge(
            'dispatch', {'action': 'newChat.default.get', 'args': {}}, c1_id
        )
        assert initial_read['result']['effective'] is None

        # Write persistent app-level new-chat default to provider-b via app_control (with authority grant)
        admin = await authorized_admin(harness.service, c1_id, effects=['model_defaults'], scopes=['global', 'local'])
        set_res = await admin(
            'dispatch',
            {
                'action': 'newChat.default.set',
                'args': {
                    'scope': 'app',
                    'selection': {'instance': 'provider-b', 'model': 'model-b', 'effort': 'high'},
                },
            },
        )
        assert set_res['accepted'] is True
        assert set_res['result']['app'] == {'instance': 'provider-b', 'model': 'model-b', 'effort': 'high'}
        assert set_res['result']['effective'] == {'instance': 'provider-b', 'model': 'model-b', 'effort': 'high'}
        assert set_res['result']['source'] == 'app'

        # Host state parity before restart
        assert harness.service.state['newChatDefaults']['effective'] == {
            'instance': 'provider-b', 'model': 'model-b', 'effort': 'high'
        }
        assert harness.service.state['settings']['newChatDefault'] == {
            'instance': 'provider-b', 'model': 'model-b', 'effort': 'high'
        }
        # Existing inherited chat C1 was NOT marked configurationPending and still executes on provider-a
        assert harness.service._session(c1_id).get('configurationPending') is not True
        assert (await harness.execute_turn(c1_id))['dispatch']['instance'] == 'provider-a'

        # Full restart -> persistent default survives in host state AND app_control
        await harness.restart_service()
        after_restart_state = await harness.service.app_bridge('get_state', {'path': '/newChatDefaults'}, c1_id)
        after_restart_map = {item['key']: item['value'] for item in after_restart_state['items']}
        assert after_restart_map['effective'] == {
            'instance': 'provider-b', 'model': 'model-b', 'effort': 'high'
        }
        after_restart_read = await harness.service.app_bridge(
            'dispatch', {'action': 'newChat.default.get', 'args': {}}, c1_id
        )
        assert after_restart_read['result']['effective'] == {
            'instance': 'provider-b', 'model': 'model-b', 'effort': 'high'
        }

        # Pre-send draft defaults display provider-b (even though CLI settings still rank provider-a #1!)
        draft = await harness.warm_draft_defaults()
        assert draft['effective'] == {'instance': 'provider-b', 'model': 'model-b', 'effort': 'high'}
        assert draft['defaultSource'] == 'app'

        # New conversation C4 adopts provider-b cleanly and first request matches pre-send display (#1201)
        c4_id = (await harness.service.dispatch('session.create', {
            'workspace': str(harness.workspace), 'bundle': 'stub-bundle',
        }))['sessionId']
        c4 = harness.service._session(c4_id)
        assert c4['initialModel']['instance'] == 'provider-b'
        assert c4['initialModel']['model'] == 'model-b'
        c4_turn1 = await harness.execute_turn(c4_id)
        assert c4_turn1['dispatch'] == {'instance': 'provider-b', 'model': 'model-b', 'effort': 'high'}

        # Existing inherited chat C1 STILL executes on provider-a after restart!
        assert (await harness.execute_turn(c1_id))['dispatch'] == {
            'instance': 'provider-a', 'model': 'model-a', 'effort': 'low'
        }

        # Workspace-scoped default overrides app-scoped default for that workspace, and clearing restores app scope
        admin2 = await authorized_admin(harness.service, c1_id, effects=['model_defaults'], scopes=['global', 'local'])
        ws_res = await admin2(
            'dispatch',
            {
                'action': 'newChat.default.set',
                'args': {
                    'scope': 'workspace',
                    'workspace': str(harness.workspace),
                    'selection': {'instance': 'provider-a', 'model': 'model-a', 'effort': 'low'},
                },
            },
        )
        assert ws_res['result']['source'] == 'workspace'
        assert ws_res['result']['effective']['instance'] == 'provider-a'

        clear_ws = await admin2(
            'dispatch',
            {
                'action': 'newChat.default.set',
                'args': {'scope': 'workspace', 'workspace': str(harness.workspace), 'selection': None},
            },
        )
        assert clear_ws['result']['workspace'] is None
        assert clear_ws['result']['source'] == 'app'
        assert clear_ws['result']['effective']['instance'] == 'provider-b'
    finally:
        await harness.close()


@pytest.mark.asyncio
async def test_negative_controls_invalid_and_removed_provider_defaults_fail_closed(
    tmp_path, monkeypatch
):
    """Exit (5): Invalid, disabled, non-chat, removed, and unauthorized defaults fail closed
    without ever silently substituting another provider."""
    harness = SyntheticABHarness(tmp_path, monkeypatch)
    try:
        # 1. Invalid / nonexistent provider rejected on write and nothing persisted
        with pytest.raises(AppError) as missing_exc:
            await harness.service.dispatch('newChat.default.set', {
                'scope': 'app',
                'selection': {'instance': 'provider-does-not-exist', 'model': 'ghost-model'},
            })
        assert missing_exc.value.status == 409
        assert harness.service.state['newChatDefaults']['effective'] is None

        # 2. Disabled and non-chat providers rejected on write
        harness.save_settings([
            *harness.rows,
            {
                'module': 'provider-stub-c',
                'id': 'provider-disabled',
                'enabled': False,
                'config': {'priority': 3, 'default_model': 'model-c'},
            },
            {
                'module': 'provider-stub-d',
                'id': 'provider-image-only',
                'config': {'priority': 4, 'default_model': 'model-d', 'chat_enabled': False},
            },
        ])
        for bad_id in ('provider-disabled', 'provider-image-only'):
            with pytest.raises(AppError) as bad_exc:
                await harness.service.dispatch('newChat.default.set', {
                    'scope': 'app',
                    'selection': {'instance': bad_id, 'model': 'some-model'},
                })
            assert bad_exc.value.status == 409
        assert harness.service.state['newChatDefaults']['effective'] is None

        # 3. (Agent authority is covered by test_agent_default_writes_require_exact_authority.)
        c1_id = (await harness.service.dispatch('session.create', {'workspace': str(harness.workspace)}))['sessionId']

        # 4. Save valid default provider-b, then REMOVE provider-b from settings ->
        #    both draft_defaults_probe and session.create MUST fail closed (no silent fallback to provider-a!)
        await harness.service.dispatch('newChat.default.set', {
            'scope': 'app',
            'selection': {'instance': 'provider-b', 'model': 'model-b', 'effort': 'high'},
        })
        assert (await harness.execute_turn(c1_id))['dispatch']['instance'] == 'provider-a'

        # Remove provider-b from settings (leaving only provider-a)
        harness.save_settings([harness.rows[0]])

        # Pre-send draft defaults fail closed (effective is None + defaultError)
        broken_draft = await harness.warm_draft_defaults()
        assert broken_draft['effective'] is None
        assert 'provider-b' in broken_draft.get('defaultError', '')

        # session.create without explicit selection fails closed (refuses to silently fall back to provider-a)
        with pytest.raises(AppError) as removed_exc:
            await harness.service.dispatch('session.create', {'workspace': str(harness.workspace)})
        assert removed_exc.value.status == 409
        assert 'provider-b' in str(removed_exc.value)

        # Explicit selection on remaining provider-a still succeeds
        explicit_ok = await harness.service.dispatch('session.create', {
            'workspace': str(harness.workspace),
            'selection': {'instance': 'provider-a', 'model': 'model-a'},
        })
        assert (await harness.execute_turn(explicit_ok['sessionId']))['dispatch']['instance'] == 'provider-a'

        # 5. Removing provider-a after existing inherited conversation C1 established provider-a
        #    MUST fail closed on C1 execution (never silently redirect C1 to another provider)
        harness.save_settings([
            {
                'module': 'provider-stub-b',
                'id': 'provider-b',
                'label': 'Provider B',
                'config': {
                    'display_name': 'Provider B',
                    'stub_kind': 'stub-b',
                    'base_url': 'https://stub-b.invalid',
                    'priority': 1,
                    'default_model': 'model-b',
                    'reasoning_effort': 'high',
                },
            },
        ])
        with pytest.raises(ProviderSelectionError):
            await harness.execute_turn(c1_id)
    finally:
        await harness.close()


@pytest.mark.asyncio
async def test_prepare_manager_persists_and_enforces_inherited_selection_across_resume(
    tmp_path, monkeypatch
):
    """Direct real prepare_manager test: inherited session establishes provider-a on disk,
    retains provider-a across priority reorder + resume, fails closed if provider-a is
    removed, and adopts provider-b only on explicit replace_saved_selection=True."""
    import sys
    from unittest.mock import AsyncMock, Mock
    import amplifier_foundation

    workspace = tmp_path / 'workspace'
    workspace.mkdir()
    home = tmp_path / 'app'
    home.mkdir()
    monkeypatch.setenv('AMPLIFIER_WEB_HOME', str(home))
    monkeypatch.chdir(workspace)

    current_providers = {}

    def make_providers(order):
        provs = {}
        for prio, (pid, model, effort) in enumerate(order, start=1):
            provs[pid] = StubProvider({
                'display_name': f'Stub {pid}',
                'stub_kind': pid,
                'priority': prio,
                'default_model': model,
                'reasoning_effort': effort,
            })
        return provs

    async def run_prepare(*, order, resume=False, replace_saved_selection=False):
        nonlocal current_providers
        current_providers = make_providers(order)
        runtime = SimpleNamespace(session_id='inherited-native-id', observer=None)
        context = SimpleNamespace(messages=[])
        context.set_messages = AsyncMock()
        context.get_messages = AsyncMock(return_value=[])
        loop = BundleLiveOrchestrator({})
        loop.load_failures = []
        capabilities = {}
        mounted_config = {
            'providers': [
                {'id': pid, 'instance_id': pid, 'module': f'provider-{pid}', 'config': p.config}
                for pid, p in current_providers.items()
            ]
        }
        coordinator = SimpleNamespace(
            session_id=runtime.session_id,
            session_state={},
            get=lambda key: {
                'context': context,
                'orchestrator': loop,
                'providers': current_providers,
                'tools': {},
            }.get(key),
            get_capability=capabilities.get,
            register_capability=lambda key, value: capabilities.update({key: value}),
            hooks=SimpleNamespace(register=Mock()),
            register_cleanup=Mock(),
            config=mounted_config,
        )
        session = SimpleNamespace(
            session_id=runtime.session_id,
            coordinator=coordinator,
            config=mounted_config,
            cleanup=AsyncMock(),
            execute=AsyncMock(),
        )
        prepared = SimpleNamespace(
            mount_plan={'session': {'orchestrator': {'module': 'loop-live'}}, 'providers': mounted_config['providers']},
            create_session=AsyncMock(return_value=session),
        )
        loaded = Bundle(name='stub-bundle')
        loaded.to_mount_plan = lambda: copy.deepcopy(prepared.mount_plan)
        loaded.prepare = AsyncMock(return_value=prepared)
        registry = SimpleNamespace(
            list_registered=lambda: {},
            find=lambda _: None,
            register=Mock(),
            save=Mock(),
            load=AsyncMock(return_value=loaded),
        )
        configurator = SimpleNamespace(apply_saved_settings=AsyncMock(), take_snapshot=Mock())
        conf = SimpleNamespace(
            workspace=workspace,
            home=home,
            registry_home=home,
            resolve_source=lambda value: value,
            registrations={},
            active_bundle='stub-bundle',
            app_bundles=[],
            settings={},
            module_sources={},
            config_home=None,
            settings_file=home / 'settings.yaml',
            image_intent_sources=(),
        )
        monkeypatch.setattr(host_session, 'load_config', lambda _, **kwargs: conf)
        monkeypatch.setattr(amplifier_foundation, 'BundleRegistry', lambda *, persist=True, read_persisted=True, **_: registry)
        monkeypatch.setattr(amplifier_foundation, 'SessionConfigurator', lambda *a, **k: configurator)
        monkeypatch.setitem(sys.modules, 'amplifier_module_loop_live.runtime', SimpleNamespace(Runtime=lambda: runtime))
        monkeypatch.setitem(sys.modules, 'amplifier_module_loop_live.job_store', SimpleNamespace(
            JobStore=lambda _: SimpleNamespace(rows=[], close=Mock())))
        monkeypatch.setitem(sys.modules, 'amplifier_web.host.children', SimpleNamespace(
            install_children=AsyncMock(), StandaloneHostAdapter=lambda: object()))
        monkeypatch.setattr(host_session, 'compose_configured_bundle', AsyncMock(return_value=loaded))
        monkeypatch.setattr(host_session, 'is_snapshot', lambda _: False)
        monkeypatch.setattr(host_session, 'materialize_bundle_providers', AsyncMock())
        monkeypatch.setattr(host_session, 'apply_provider_environment', lambda _: None)
        return await host_session.prepare_manager(
            workspace,
            runtime=runtime,
            bundle='stub-bundle',
            resume=resume,
            selection=None,
            replace_saved_selection=replace_saved_selection,
        )

    # 1. Initial mount with A first -> establishes & persists provider-a on disk
    sess1, _, report1 = await run_prepare(
        order=[('provider-a', 'model-a', 'low'), ('provider-b', 'model-b', 'high')],
        resume=False,
    )
    assert report1['effective_selection']['id'] == 'provider-a'
    assert load_inherited_selection(home, 'inherited-native-id') == {
        'instance': 'provider-a', 'model': 'model-a', 'effort': 'low'
    }
    await sess1.coordinator.get('orchestrator')._select_provider(current_providers).complete(ChatRequest(messages=[]))
    assert len(current_providers['provider-a'].calls) == 1
    assert len(current_providers['provider-b'].calls) == 0

    # 2. Resume after reorder puts B first (priority 1) -> STILL resolves & executes on provider-a!
    sess2, _, report2 = await run_prepare(
        order=[('provider-b', 'model-b', 'high'), ('provider-a', 'model-a', 'low')],
        resume=True,
    )
    assert report2['effective_selection']['id'] == 'provider-a'
    assert report2['effective_selection']['model'] == 'model-a'
    await sess2.coordinator.get('orchestrator')._select_provider(current_providers).complete(ChatRequest(messages=[]))
    assert len(current_providers['provider-a'].calls) == 1
    assert len(current_providers['provider-b'].calls) == 0

    # 3. Resume after removing provider-a -> FAILS CLOSED (never silently falls back to provider-b)
    with pytest.raises(ProviderSelectionError):
        await run_prepare(order=[('provider-b', 'model-b', 'high')], resume=True)

    # 4. Explicit replace_saved_selection=True clears inherited pin and adopts provider-b
    sess4, _, report4 = await run_prepare(
        order=[('provider-b', 'model-b', 'high')],
        resume=True,
        replace_saved_selection=True,
    )
    assert report4['effective_selection']['id'] == 'provider-b'
    await sess4.coordinator.get('orchestrator')._select_provider(current_providers).complete(ChatRequest(messages=[]))
    assert len(current_providers['provider-b'].calls) == 1


policy_worker = worker_fixtures.policy_worker
B_FIRST = {'ids': ['provider-b', 'provider-a'], 'expectedIds': ['provider-a', 'provider-b']}
PIN_A = {'instance': 'provider-a', 'model': 'model-a', 'effort': 'low'}
PICK_B = {'instance': 'provider-b', 'model': 'model-b', 'effort': 'high'}


@pytest.fixture
async def harness(tmp_path, monkeypatch):
    value = SyntheticABHarness(tmp_path, monkeypatch)
    try:
        yield value
    finally:
        await value.close()


async def create(harness, **extra):
    args = {'workspace': str(harness.workspace), **extra}
    return (await harness.service.dispatch('session.create', args))['sessionId']


def make_pre_upgrade(harness, session_id, **evidence):
    """A chat saved before inherited pins existed: history only, no pin anywhere."""
    session = harness.service._session(session_id)
    for key in ('selection', 'inheritedSelection', 'initialModel'):
        session.pop(key, None)
    session.update(copy.deepcopy(evidence))
    clear_inherited_selection(harness.home, session_id)
    harness.service._publish_changes(sessions={session_id})


async def bound_agent(harness, session_id, *, effects=(), scopes=()):
    """A current bound root caller, holding only the named grant (if any)."""
    if effects:
        return await authorized_admin(harness.service, session_id, effects=list(effects), scopes=list(scopes))
    source = harness.service._session(session_id)
    generation = 'bound-agent:' + session_id
    source['collaborationGeneration'] = {'id': generation, 'inputIds': ['human-input'], 'terminal': False}

    async def bridge(operation, envelope):
        return await harness.service.app_bridge(operation, {
            **envelope, '_runtimeSessionId': session_id, '_generationId': generation,
            '_inputBindings': [{'inputId': 'human-input', 'clientId': None}]}, session_id)

    return bridge


def set_default(scope, selected=PICK_B, **extra):
    return 'dispatch', {'action': 'newChat.default.set', 'args': {'scope': scope, 'selection': selected, **extra}}


@pytest.mark.asyncio
async def test_dormant_pre_upgrade_chats_keep_their_provider_through_reorder(harness, tmp_path):
    """Chats that are not resident during the reorder derive their pin from saved history."""
    reported = await create(harness)
    turned = await create(harness)
    make_pre_upgrade(harness, reported, runtimeReport={'effective_selection': {
        'id': 'provider-a', 'model': 'model-a', 'effort': 'low'}})
    make_pre_upgrade(harness, turned, previousTurnSettings={'selection': PIN_A})
    selected = await create(harness, selection=PICK_B)
    await harness.service.dispatch('session.select', {'id': selected})
    await harness.restart_service()

    def resident():
        return {row['id'] for row in harness.service.state['sessions']}

    assert not {reported, turned} & resident()
    await harness.service.dispatch('providers.reorder', B_FIRST)
    await settle(harness.service)
    assert not {reported, turned} & resident()

    # The real RuntimeManager.start sends the derived pin to a (fake) worker.
    received = tmp_path / 'received.json'
    worker = (
        "import json,sys\n"
        "for line in sys.stdin:\n"
        "    data=json.loads(line)\n"
        "    if data['op']=='start':\n"
        f"        open({str(received)!r},'w').write(json.dumps(data['session']))\n"
        "        print(json.dumps({'type':'runtime.ready'}),flush=True)\n"
        "    elif data['op']=='stop':\n"
        "        break\n")
    for session_id in (reported, turned):
        session = harness.service._session(session_id)
        assert session.get('inheritedSelection') is None
        manager = RuntimeManager(command=[sys.executable, '-u', '-c', worker])
        manager.home = harness.home

        async def emit(kind, payload):
            pass

        try:
            await manager.start(session, emit)
        finally:
            await manager.close()
        assert json.loads(received.read_text())['inheritedSelection'] == PIN_A
        assert session['inheritedSelection'] == PIN_A, 'persisted on the session record'
        assert (await harness.execute_turn(session_id))['dispatch'] == PIN_A


@pytest.mark.asyncio
async def test_warmup_derives_the_pin_before_projecting_startup_inputs(harness):
    chat = await create(harness)
    make_pre_upgrade(harness, chat, previousTurnSettings={'selection': PIN_A})
    await harness.service.dispatch('providers.reorder', B_FIRST)
    await settle(harness.service)
    # Reorder itself pinned the resident chat; return it to the dormant shape.
    make_pre_upgrade(harness, chat, previousTurnSettings={'selection': PIN_A})
    seen = []

    async def prewarm(source, emit):
        seen.append(source)

    harness.service.runtime = SimpleNamespace(prewarm=prewarm, close=_noop, workers={})
    from amplifier_web.session_warmup import SessionWarmup
    await SessionWarmup(harness.service).run(chat)
    assert seen and seen[0]['inheritedSelection'] == PIN_A


async def _noop(*args, **kwargs):
    pass


def test_history_older_than_an_explicit_choice_or_reset_never_repins(tmp_path):
    report = {'effective_selection': {'id': 'provider-a', 'model': 'model-a'}}
    turn = {'selection': PIN_A}
    assert inherited_candidate(tmp_path, {'id': 's', 'previousTurnSettings': turn}) == PIN_A
    assert inherited_candidate(tmp_path, {'id': 's', 'runtimeReport': report})['instance'] == 'provider-a'
    for session in (
        {'selection': None, 'previousTurnSettings': turn, 'runtimeReport': report},
        {'previousTurnSettings': {**turn, 'pinned': True}, 'runtimeReport': report},
        {'previousTurnSettings': turn, '_previousTurnBinding': {'pinned': True}},
        {'runtimeReport': {**report, 'selection': PIN_A}},
        {'selection': PICK_B, 'inheritedSelection': PIN_A},
        {'inheritedSelection': PIN_A, 'pendingBundleSelection': {'bundle': 'next', 'resetModel': False}},
        {'runtimeReport': report, '_inheritedTracked': True},
        {'previousTurnSettings': turn, 'sessionKind': 'worker'},
    ):
        assert inherited_candidate(tmp_path, {'id': 's', **session}) is None, session


@pytest.mark.asyncio
async def test_providers_move_saves_pins_before_priority_changes_and_aborts_if_it_cannot(
    harness, monkeypatch
):
    chat = await create(harness)
    # A queued bundle change that may still be abandoned keeps the history pin.
    make_pre_upgrade(harness, chat, previousTurnSettings={'selection': PIN_A},
                     pendingBundleSelection={'bundle': 'other', 'resetModel': False})
    before = harness.settings_path.read_bytes()
    move = {'id': 'provider-b', 'beforeId': 'provider-a'}

    from amplifier_web import new_chat
    with monkeypatch.context() as patched:
        def refuse(*args, **kwargs):
            raise OSError('disk full')
        patched.setattr(new_chat, 'save_inherited_selection', refuse)
        await harness.service.dispatch('providers.move', move)
        await settle(harness.service)
    outcome = list(harness.service.state['managementResults'].values())[-1]
    assert outcome['phase'] == 'error' and 'connection order was not changed' in outcome['error']
    assert harness.settings_path.read_bytes() == before

    observed = []
    perform = SetupManager.perform

    async def observe(manager, action, args):
        if action == 'providers.move':
            observed.append((harness.service._session(chat).get('inheritedSelection'),
                             load_inherited_selection(harness.home, chat)))
        return await perform(manager, action, args)

    monkeypatch.setattr(SetupManager, 'perform', observe)
    await harness.service.dispatch('providers.move', move)
    await settle(harness.service)
    assert observed == [(PIN_A, PIN_A)]
    assert harness.settings_path.read_bytes() != before
    await harness.restart_service()
    assert (await harness.execute_turn(chat))['dispatch'] == PIN_A


class EffortlessProvider(StubProvider):
    """Like OpenAI/Anthropic: the info defaults publish no reasoning effort."""

    def get_info(self):
        return ProviderInfo(id='stub', display_name='Stub', defaults={'model': self.default_model})

    async def complete(self, request, **kwargs):
        self.calls.append({'kwargs': kwargs, 'effort': request.reasoning_effort})


@pytest.mark.asyncio
async def test_inherited_pin_never_injects_effort_and_keeps_a_stable_route_identity():
    provider = EffortlessProvider({'default_model': 'model-a', 'reasoning_effort': 'none'})
    other = EffortlessProvider({'default_model': 'model-a'})
    coordinator = SimpleNamespace(get=lambda name: {'providers': {'provider-a': provider}}.get(name))

    def pin(model):
        loop = BundleLiveOrchestrator({})
        host_session._install_inherited_selection(
            loop, coordinator, {'instance': 'provider-a', 'model': model, 'effort': 'high'})
        return loop

    same = pin('model-a')
    assert same._select_provider({'provider-a': provider}) is provider
    await provider.complete(ChatRequest(messages=[]))
    assert provider.calls[-1] == {'kwargs': {}, 'effort': None}

    changed = pin('model-pinned')
    first = changed._select_provider({'provider-a': provider})
    second_view = changed._select_provider({'provider-a': other})
    assert first is not provider and second_view is not first
    # loop-streaming compares the selector result by identity, with views interleaved.
    assert changed._select_provider({'provider-a': provider}) is first
    assert changed._select_provider({'provider-a': other}) is second_view
    await first.complete(ChatRequest(messages=[]))
    assert provider.calls[-1] == {'kwargs': {'model': 'model-pinned'}, 'effort': None}


def worker_for(harness, monkeypatch, session_id):
    """The real worker command handler over a real RuntimeControls and live pin."""
    providers = {
        'provider-b': StubProvider({'priority': 1, 'default_model': 'model-b'}),
        'provider-a': StubProvider({'priority': 2, 'default_model': 'model-a'}),
    }
    loop = BundleLiveOrchestrator({})
    plan = {'session': {}, 'providers': []}
    coordinator = SimpleNamespace(
        config=plan, session_state={},
        get=lambda name: {'providers': providers, 'orchestrator': loop, 'context': None}.get(name),
        get_capability=lambda name: None, register_capability=lambda *args: None)
    host_session._install_inherited_selection(loop, coordinator, PIN_A)
    save_inherited_selection(harness.home, session_id, PIN_A)
    replies = []
    monkeypatch.setattr(runtime_worker, 'publish', replies.append)
    worker = runtime_worker.Worker()
    worker.session = SimpleNamespace(session_id=session_id, coordinator=coordinator, config=plan)
    worker.execution = object()  # Ready; these controls never execute a turn.
    worker.runtime = SimpleNamespace(generation=None, queued_inputs=0)
    worker.home = harness.home
    worker.controls = RuntimeControls(worker.session, worker.runtime)
    worker.shared_handle = worker.activation = object()
    worker.activation_gate = SimpleNamespace(bind=lambda activation: None, reset=lambda token: None)

    async def control(operation, arguments):
        await worker.command({'op': 'control', 'id': operation, 'operation': operation, 'arguments': arguments})
        return replies[-1]

    return worker, loop, providers, control


@pytest.mark.asyncio
async def test_failed_select_and_reset_through_worker_keep_the_inherited_pin(harness, monkeypatch):
    worker, loop, providers, control = worker_for(harness, monkeypatch, 'pinned-chat')

    def still_pinned():
        assert loop.root_provider is None
        assert loop._select_provider(providers) is providers['provider-a']
        assert load_inherited_selection(harness.home, 'pinned-chat') == PIN_A

    for arguments in ({'instance': 'provider-gone', 'model': 'x'}, {'instance': 'provider-b', 'model': ' '}):
        assert 'ProviderSelectionError' in (await control('provider.select', arguments))['error']
        still_pinned()
    worker.runtime.generation = 'busy'
    for operation, arguments in (('provider.select', PICK_B), ('provider.reset', {})):
        assert 'Wait for the current response' in (await control(operation, arguments))['error']
        still_pinned()
    worker.runtime.generation = None
    # Reset fails only after validating ordinary priority selection.
    healthy = providers['provider-b']
    broken = UnavailableProvider.__new__(UnavailableProvider)

    def unavailable():
        raise ProviderSelectionError('priority connection is unavailable')

    broken.unavailable, broken.priority = unavailable, 1
    providers['provider-b'] = broken
    assert 'priority connection is unavailable' in (await control('provider.reset', {}))['error']
    still_pinned()
    providers['provider-b'] = healthy

    assert (await control('provider.reset', {}))['result']['selection'] is None
    assert loop._select_provider(providers) is healthy
    assert load_inherited_selection(harness.home, 'pinned-chat') is None


@pytest.mark.asyncio
async def test_accepted_select_through_worker_replaces_the_inherited_pin(harness, monkeypatch):
    worker, loop, providers, control = worker_for(harness, monkeypatch, 'chosen-chat')
    assert (await control('provider.select', PICK_B))['result']['selection'] == PICK_B
    assert loop._select_provider(providers).original is providers['provider-b']
    assert not hasattr(loop, '_unified_inherited_selection')
    assert load_inherited_selection(harness.home, 'chosen-chat') is None


@pytest.mark.asyncio
async def test_undoing_a_pending_choice_restores_the_inherited_pin(harness, monkeypatch):
    from amplifier_web.turn_model_settings import binding_proof, restore
    from amplifier_web.next_message_configuration import target
    chat = await create(harness)
    session = harness.service._session(chat)
    monkeypatch.setattr('amplifier_web.provider_catalog.configured_binding', lambda *a, **kw: 'key')
    session.update(
        bundle='stub-bundle', selection=copy.deepcopy(PICK_B), pendingModelSelection=copy.deepcopy(PICK_B),
        previousTurnSettings={'selection': PIN_A, 'inputId': 'i', 'generationId': 'g', 'bundle': 'stub-bundle'})
    session.pop('inheritedSelection', None)
    session['_previousTurnBinding'] = {
        'proof': binding_proof('i', 'key'), 'pinned': False, 'sessionId': chat,
        'target': target(session), 'appliedRevision': session.get('appliedConfigurationRevision', 0)}
    restore(harness.service, session, 'i', 'g', None)
    assert session['selection'] is None
    assert session['inheritedSelection'] == PIN_A == load_inherited_selection(harness.home, chat)


@pytest.mark.asyncio
async def test_worker_saved_pin_wins_and_stale_reports_never_pin(harness):
    from amplifier_web.conversation_models import accept_report
    chat = await create(harness)
    make_pre_upgrade(harness, chat)
    session = harness.service._session(chat)
    stale = {'report': {'effective_selection': {'instance': 'provider-b', 'model': 'model-b'}},
             'configurationRevision': harness.service.state.get('configurationRevision', 0) + 1}
    accept_report(harness.service, session, stale)
    assert establish_inherited(harness.home, session) is None
    assert 'inheritedSelection' not in session
    # A bundle replacement saves a new pin beside the chat; the older record copy yields.
    session['inheritedSelection'] = copy.deepcopy(PICK_B)
    save_inherited_selection(harness.home, chat, PIN_A)
    assert establish_inherited(harness.home, session) == PIN_A == session['inheritedSelection']


def draft_key(harness):
    return json.dumps([str(harness.workspace), 'stub-bundle'], separators=(',', ':'))


@pytest.mark.asyncio
async def test_default_change_retires_in_flight_probe_and_restart_cache(harness, monkeypatch):
    args = {'bundle': 'stub-bundle', 'workspace': str(harness.workspace)}
    probed, release = asyncio.Event(), asyncio.Event()

    async def held(*a, **kw):
        result = await harness._resolve_defaults(*a, **kw)  # Computed before the change.
        probed.set()
        await release.wait()
        return result

    monkeypatch.setattr(draft_defaults, 'resolve_defaults', held)
    revision = harness.service.state.get('configurationRevision', 0)
    stale = asyncio.create_task(harness.service.management.perform('configuration.defaults', args))
    await probed.wait()
    await harness.service.dispatch('newChat.default.set', {'scope': 'app', 'selection': PICK_B})
    release.set()
    await stale
    await settle(harness.service)
    assert draft_key(harness) not in harness.service.state.get('draftDefaults', {})
    assert draft_key(harness) not in harness.service.management._load_draft_defaults_cache()
    assert harness.service.state.get('configurationRevision', 0) == revision, 'no chat was refreshed'

    # A cached result made under one default is not reused after restart under another.
    monkeypatch.setattr(draft_defaults, 'resolve_defaults', harness._resolve_defaults)
    assert (await harness.warm_draft_defaults())['effective']['instance'] == 'provider-b'
    await harness.restart_service()
    harness.service.management._seed_cached_draft_defaults()
    assert harness.service.state['draftDefaults'][draft_key(harness)]['effective']['instance'] == 'provider-b'
    await harness.service.dispatch('newChat.default.set', {'scope': 'app', 'selection': None})
    await harness.restart_service()
    harness.service.management._seed_cached_draft_defaults()
    assert draft_key(harness) not in harness.service.state.get('draftDefaults', {})


@pytest.mark.asyncio
@pytest.mark.parametrize('content', [
    '{not json', '[]', '{"workspaces": []}', '{"app": "provider-b"}',
    '{"app": {"selection": {"instance": "provider-b"}, "connectionKey": "k"}}',
    '{"app": {"selection": {"instance": "provider-b", "model": "model-b"}}}',
])
@pytest.mark.parametrize('repair', [PICK_B, None])
async def test_corrupt_defaults_fail_closed_and_are_repairable(harness, content, repair):
    path = harness.home / 'new-chat-defaults.json'
    path.write_text(content, encoding='utf-8')
    with pytest.raises(AppError, match='invalid') as refused:
        await create(harness)
    assert refused.value.status == 409
    with pytest.raises(AppError, match='invalid'):
        await harness.service.dispatch('newChat.default.get', {})
    draft = await harness.warm_draft_defaults()
    assert draft['effective'] is None and 'invalid' in draft['defaultError']
    await harness.restart_service()
    harness.service._shared_preferences_stamp = None
    harness.service._refresh_shared_preferences()
    assert 'invalid' in harness.service.state['newChatDefaults']['error']

    await harness.service.dispatch('newChat.default.set', {'scope': 'app', 'selection': repair})
    assert 'error' not in harness.service.state['newChatDefaults']
    assert harness.service.state['newChatDefaults']['effective'] == repair
    assert await create(harness)


@pytest.mark.asyncio
async def test_malformed_workspace_default_never_falls_back_to_app_default(harness):
    await harness.service.dispatch('newChat.default.set', {'scope': 'app', 'selection': PICK_B})
    path = harness.home / 'new-chat-defaults.json'
    data = json.loads(path.read_text())
    data['workspaces'][str(harness.workspace.resolve())] = {'selection': PIN_A}  # No connectionKey.
    path.write_text(json.dumps(data))
    with pytest.raises(AppError, match='workspace default has no connection identity'):
        await create(harness)
    # Another scope's repair keeps the damaged entry rather than dropping it.
    await harness.service.dispatch('newChat.default.set', {'scope': 'app', 'selection': PICK_B})
    with pytest.raises(AppError, match='connection identity'):
        await create(harness)
    await harness.service.dispatch('newChat.default.set', {
        'scope': 'workspace', 'workspace': str(harness.workspace), 'selection': None})
    created = await create(harness)
    assert harness.service._session(created)['selection'] == PICK_B


@pytest.mark.asyncio
async def test_decision_only_account_cannot_be_the_new_chat_default(harness):
    harness.settings_path.write_text(yaml.safe_dump({
        'bundle': {'active': 'stub-bundle'}, 'config': {'providers': harness.rows},
        'decision_models': {'connections': {'decider': {
            'id': 'decider', 'module': 'provider-stub-c',
            'config': {'priority': 0, 'default_model': 'model-c'}}}},
    }), encoding='utf-8')
    manager = SetupManager(harness.home)
    assert 'decider' in {row['id'] for row in manager.provider_rows(str(harness.workspace))}
    with pytest.raises(AppError, match="'decider' is unavailable") as refused:
        await harness.service.dispatch('newChat.default.set', {
            'scope': 'app', 'selection': {'instance': 'decider', 'model': 'model-c'}})
    assert refused.value.status == 409
    assert not (harness.home / 'new-chat-defaults.json').exists()


@pytest.mark.asyncio
async def test_agent_default_writes_require_exact_authority(harness, tmp_path):
    other = tmp_path / 'other-workspace'
    other.mkdir()
    chat = await create(harness)
    refused = 'Configuration authority is required for model_defaults'

    async def denied(caller, request, message):
        with pytest.raises(AppError, match=message) as error:
            await caller(*request)
        assert error.value.status == 403
        assert not (harness.home / 'new-chat-defaults.json').exists()

    await denied(await bound_agent(harness, chat), set_default('app'), refused + ' in global scope')
    wrong_effect = await create(harness)
    await denied(await bound_agent(harness, wrong_effect, effects=['bundles'], scopes=['global', 'local']),
                 set_default('app'), refused)
    local_only = await create(harness)
    caller = await bound_agent(harness, local_only, effects=['model_defaults'], scopes=['local'])
    await denied(caller, set_default('app'), refused + ' in global scope')
    await denied(caller, set_default('workspace', workspace=str(other)), 'cannot change another workspace')
    global_only = await create(harness)
    await denied(await bound_agent(harness, global_only, effects=['model_defaults'], scopes=['global']),
                 set_default('workspace'), refused + ' in local scope')


@pytest.mark.asyncio
async def test_agent_default_scope_follows_the_caller_not_the_selected_workspace(harness, tmp_path):
    from amplifier_web.service import ACTION_POLICIES
    assert ACTION_POLICIES['newChat.default.get']['access'] == 'peer_read'
    assert ACTION_POLICIES['newChat.default.set']['access'] == 'domain_authoritative'
    other = tmp_path / 'other-workspace'
    other.mkdir()
    chat = await create(harness)
    agent = await bound_agent(harness, chat, effects=['model_defaults'], scopes=['local', 'global'])
    harness.service.state['settings']['workspace'] = str(other)  # The UI is elsewhere.
    written = (await agent(*set_default('workspace')))['result']
    assert written['workspacePath'] == str(harness.workspace.resolve())
    read = await agent('dispatch', {'action': 'newChat.default.get', 'args': {}})
    assert read['result']['workspace'] == PICK_B

    managed = await create(harness, location={'kind': 'managed'}, workspace='')
    managed_session = harness.service._session(managed)
    # A workspace default never reaches a chat without a workspace.
    assert managed_session.get('selection') is None
    managed_agent = await bound_agent(harness, managed, effects=['model_defaults'], scopes=['local', 'global'])
    with pytest.raises(AppError, match='has no workspace'):
        await managed_agent(*set_default('workspace'))
    seen = (await managed_agent('dispatch', {'action': 'newChat.default.get', 'args': {}}))['result']
    assert seen['workspace'] is None and seen['effective'] is None and seen['workspacePath'] is None


@pytest.mark.asyncio
@pytest.mark.parametrize('extra,released', [
    ({}, False),
    ({'bundleReplacement': {'bundle': 'next'}}, False),
    ({'replaceSavedSelection': True}, True),
    ({'bundleReplacement': {'bundle': 'next', 'replaceSavedSelection': True}}, True),
    ({'bundleReplacement': {'bundle': 'next', 'resetModel': True}}, True),
])
async def test_worker_startup_releases_the_old_pin_for_bundle_replacement_and_reset(
    policy_worker, monkeypatch, extra, released
):
    state = policy_worker
    worker_fixtures.incoming_policy(state, monkeypatch, 'absent')
    journal = SimpleNamespace(restore=lambda: None)

    async def begin(*args, **kwargs):
        return journal, object()

    monkeypatch.setattr('amplifier_web.bundle_selection.begin_replacement', begin)

    async def stop_at_preparation(*args, **kwargs):
        state.options = kwargs
        raise worker_fixtures.PolicyBoundaryReached

    state.prepare.side_effect = stop_at_preparation
    save_inherited_selection(state.home, state.config['id'], PIN_A)
    config = {**state.config, 'inheritedSelection': PIN_A, **extra}
    with pytest.raises(worker_fixtures.PolicyBoundaryReached):
        await state.worker.start(config, raise_errors=True, recover_bundle=False)
    assert state.options['replace_saved_selection'] is released
    assert state.options['inherited_selection'] == (None if released else PIN_A)


@pytest.mark.asyncio
async def test_worker_startup_never_receives_a_pin_from_another_bundles_history(harness, tmp_path):
    received = tmp_path / 'received.json'
    worker = (
        "import json,sys\n"
        "for line in sys.stdin:\n"
        "    data=json.loads(line)\n"
        "    if data['op']=='start':\n"
        f"        open({str(received)!r},'w').write(json.dumps(data['session']))\n"
        "        print(json.dumps({'type':'runtime.ready'}),flush=True)\n"
        "    elif data['op']=='stop':\n"
        "        break\n")

    async def emit(kind, payload):
        pass

    report = {'effective_selection': PIN_A}
    for evidence, expected in (
        ({'previousTurnSettings': {'selection': PIN_A, 'bundle': 'old-bundle'}}, None),
        ({'runtimeReport': {**report, 'root_bundle': 'old-bundle'}}, None),
        ({'runtimeReport': {**report, 'bundle': 'old-bundle'}}, None),
        ({'previousTurnSettings': {'selection': PIN_A, 'bundle': 'stub-bundle'}}, PIN_A),
        ({'runtimeReport': {**report, 'root_bundle': 'bundle:stub-bundle'}}, PIN_A),
    ):
        chat = await create(harness)
        make_pre_upgrade(harness, chat, bundle='stub-bundle', **evidence)
        manager = RuntimeManager(command=[sys.executable, '-u', '-c', worker])
        manager.home = harness.home
        try:
            await manager.start(harness.service._session(chat), emit)
        finally:
            await manager.close()
        assert json.loads(received.read_text()).get('inheritedSelection') == expected, evidence


@pytest.mark.asyncio
@pytest.mark.parametrize('flag', ['replaceSavedSelection', 'resetModel'])
async def test_host_bundle_replacement_drops_the_previous_bundles_pin(harness, flag):
    chat = await create(harness)
    session = harness.service._session(chat)
    session['inheritedSelection'] = dict(PIN_A)
    save_inherited_selection(harness.home, chat, PIN_A)
    sent = []

    async def start(source, emit, **kwargs):
        establish_inherited(harness.home, source)  # RuntimeManager.start does this.
        sent.append(source)

    harness.service.runtime = SimpleNamespace(start=start, close=_noop, workers={})
    await harness.service.management.ensure_runtime(
        session, bundle_replacement={'bundle': 'next', flag: True})
    assert sent[0].get('inheritedSelection') is None


@pytest.mark.asyncio
async def test_next_message_bundle_change_does_not_carry_the_old_pin(harness, monkeypatch):
    from amplifier_web import next_message_configuration
    chat = await create(harness)
    session = harness.service._session(chat)
    session.update(bundle='stub-bundle', inheritedSelection=dict(PIN_A))
    await harness.service.dispatch('conversation.configure', {
        'sessionId': chat, 'expectedRevision': session.get('nextMessageRevision', 0),
        'bundle': 'next', 'resetModel': True})

    async def resolved(*args, **kwargs):
        return {'bundle': 'next', 'modelCompatible': True, 'selection': None, 'fingerprint': 'f'}

    monkeypatch.setattr(draft_defaults, 'resolve_defaults', resolved)
    captured = copy.deepcopy(dict(harness.service._session(chat)))
    captured['inheritedSelection'] = dict(PIN_A)
    prepared, _ = await next_message_configuration.prepare(harness.service, captured)
    assert prepared['bundleReplacement']['replaceSavedSelection'] is True
    assert 'inheritedSelection' not in prepared
    assert inherited_candidate(harness.home, {**prepared, 'pendingBundleSelection': None}) is None


@pytest.mark.parametrize('old_journal', [False, True])
def test_bundle_transaction_restores_the_pin_of_a_failed_replacement(harness, old_journal):
    from amplifier_web.bundle_selection import BundleTransaction
    save_inherited_selection(harness.home, 'switching', PIN_A)
    journal = BundleTransaction(harness.home, harness.workspace, 'switching')
    journal.begin()
    if old_journal:  # Written before the pin was journaled: leave the pin alone.
        saved = json.loads(journal.path.read_bytes())
        del saved['files']['local/inherited-selection.json']
        journal.path.write_text(json.dumps(saved))
    clear_inherited_selection(harness.home, 'switching')
    save_inherited_selection(harness.home, 'switching', PICK_B)
    assert journal.restore()
    assert load_inherited_selection(harness.home, 'switching') == (PICK_B if old_journal else PIN_A)


@pytest.mark.asyncio
@pytest.mark.parametrize('failure', ['save-raises', 'save-refuses', 'unresolved', 'unreadable'])
async def test_reorder_aborts_unless_every_resident_chat_is_durably_preserved(
    harness, monkeypatch, failure
):
    chat = await create(harness)
    make_pre_upgrade(harness, chat)
    if failure.startswith('save'):
        # Held in memory only: it must still reach disk before the order changes.
        harness.service._session(chat)['inheritedSelection'] = dict(PIN_A)
    before = harness.settings_path.read_bytes()

    def refuse(*args, **kwargs):
        if failure == 'save-raises':
            raise OSError(28, 'No space left on device')
        return None

    with monkeypatch.context() as patched:
        if failure.startswith('save'):
            patched.setattr(new_chat, 'save_inherited_selection', refuse)
        elif failure == 'unresolved':
            patched.setattr(Management, '_priority_chat_selection', lambda *args: None)
        else:
            path = new_chat.inherited_selection_path(harness.home, chat)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text('{damaged')
        await harness.service.dispatch('providers.reorder', B_FIRST)
        await settle(harness.service)
    outcome = list(harness.service.state['managementResults'].values())[-1]
    assert outcome['phase'] == 'error'
    assert {
        'save-raises': 'could not be saved (No space left on device)',
        'save-refuses': 'its provider could not be saved',
        'unresolved': 'no enabled chat connection',
        'unreadable': 'saved connection record is unreadable',
    }[failure] in outcome['error']
    assert 'connection order was not changed' in outcome['error']
    assert harness.settings_path.read_bytes() == before
    priorities = {row['id']: row['config']['priority']
                  for row in yaml.safe_load(before)['config']['providers']}
    assert priorities == {'provider-a': 1, 'provider-b': 2}

    if failure.startswith('save'):
        await harness.service.dispatch('providers.reorder', B_FIRST)
        await settle(harness.service)
        assert harness.settings_path.read_bytes() != before
        assert load_inherited_selection(harness.home, chat) == PIN_A


def break_write(patched, name):
    original = runtime_controls.write_private

    def write(path, text, **kwargs):
        if path.name == name:
            raise OSError(28, 'No space left on device')
        return original(path, text, **kwargs)

    patched.setattr(runtime_controls, 'write_private', write)


def break_pin_delete(patched):
    original = Path.unlink

    def unlink(path, *args, **kwargs):
        if path.name == 'inherited-selection.json':
            raise PermissionError(13, 'Permission denied')
        return original(path, *args, **kwargs)

    patched.setattr(Path, 'unlink', unlink)


@pytest.mark.asyncio
@pytest.mark.parametrize('failure', ['control-state.json', 'effective-configuration.json', 'pin-delete'])
@pytest.mark.parametrize('operation,arguments', [('provider.select', PICK_B), ('provider.reset', {})])
@pytest.mark.parametrize('saved_before', [False, True])
async def test_select_and_reset_are_transactional_when_saving_fails(
    harness, monkeypatch, failure, operation, arguments, saved_before
):
    worker, loop, providers, control = worker_for(harness, monkeypatch, 'pinned-chat')
    path = worker.controls.state_path()
    if saved_before:
        worker.controls.persist()
    before = path.read_bytes() if path.exists() else None

    with monkeypatch.context() as patched:
        if failure == 'pin-delete':
            break_pin_delete(patched)
        else:
            break_write(patched, failure)
        reply = await control(operation, arguments)

    assert 'Error' in reply['error'] and 'result' not in reply
    assert loop.root_provider is None
    assert loop._select_provider(providers) is providers['provider-a']
    assert worker.controls.selection is None and not worker.controls.selection_cleared
    assert worker.controls.selection_revision is None
    assert (path.read_bytes() if path.exists() else None) == before
    assert load_inherited_selection(harness.home, 'pinned-chat') == PIN_A

    assert 'result' in await control(operation, arguments)
    assert load_inherited_selection(harness.home, 'pinned-chat') is None


@pytest.mark.asyncio
async def test_host_model_choice_is_unchanged_when_the_old_pin_cannot_be_deleted(harness, monkeypatch):
    from amplifier_web.conversation_models import select
    chat = await create(harness)
    session = harness.service._session(chat)
    session['inheritedSelection'] = dict(PIN_A)
    save_inherited_selection(harness.home, chat, PIN_A)
    revision = session.get('nextMessageRevision', 0)
    with monkeypatch.context() as patched:
        break_pin_delete(patched)
        with pytest.raises(PermissionError):
            await select(harness.service.management, session, PICK_B)
    session = harness.service._session(chat)
    assert not session.get('selection') and not session.get('pendingModelSelection')
    assert session['inheritedSelection'] == PIN_A == load_inherited_selection(harness.home, chat)
    assert session.get('nextMessageRevision', 0) == revision


@pytest.mark.asyncio
@pytest.mark.parametrize('entry,field', [
    ({'selection': {**PIN_A, 'effort': 3}, 'connectionKey': 'k'}, 'selection.effort'),
    ({'selection': {**PIN_A, 'effort': '  '}, 'connectionKey': 'k'}, 'selection.effort'),
    ({'selection': {**PIN_A, 'temperature': 'hot'}, 'connectionKey': 'k'}, 'selection'),
    ({'selection': PIN_A, 'connectionKey': 'k', 'extra': True}, 'entry'),
])
async def test_malformed_optional_default_fields_fail_closed(harness, entry, field):
    path = harness.home / 'new-chat-defaults.json'
    path.write_text(json.dumps({'app': entry}), encoding='utf-8')
    message = f'app default has a malformed or unexpected field in {field}'
    with pytest.raises(new_chat.NewChatDefaultsError, match=message):
        new_chat.resolve_new_chat_default(harness.home)
    with pytest.raises(AppError, match=message) as refused:
        await create(harness)
    assert refused.value.status == 409


@pytest.mark.asyncio
@pytest.mark.parametrize('history', ['unstarted', 'started', 'pre-upgrade'])
async def test_reorder_preserves_a_chat_whose_queued_model_reset_is_then_abandoned(harness, history):
    chat = await create(harness)
    if history == 'started':
        assert (await harness.execute_turn(chat))['dispatch'] == PIN_A
    elif history == 'pre-upgrade':
        make_pre_upgrade(harness, chat, previousTurnSettings={'selection': PIN_A})
    bundle = harness.service._session(chat).get('bundle')

    async def configure(**change):
        session = harness.service._session(chat)
        await harness.service.dispatch('conversation.configure', {
            'sessionId': chat, 'expectedRevision': session.get('nextMessageRevision', 0), **change})

    await configure(bundle='next', resetModel=True)
    assert harness.service._session(chat)['pendingBundleSelection']['resetModel'] is True
    await harness.service.dispatch('providers.reorder', B_FIRST)
    await settle(harness.service)
    assert load_inherited_selection(harness.home, chat) == PIN_A

    await configure(bundle=bundle)  # Choosing the current bundle abandons the change.
    assert not harness.service._session(chat).get('pendingBundleSelection')
    await harness.restart_service()
    assert (await harness.execute_turn(chat))['dispatch'] == PIN_A


@pytest.mark.asyncio
@pytest.mark.parametrize('read_back', ['missing', 'mismatched', 'unreadable'])
async def test_reorder_aborts_unless_the_saved_pin_reads_back_from_disk(harness, monkeypatch, read_back):
    chat = await create(harness)
    make_pre_upgrade(harness, chat)
    before = harness.settings_path.read_bytes()

    def lie(home, session_id, value):
        """Report success while disk does not hold the requested pin."""
        if read_back != 'missing':
            path = new_chat.inherited_selection_path(home, session_id)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps(PICK_B) if read_back == 'mismatched' else '{damaged')
        return value

    with monkeypatch.context() as patched:
        patched.setattr(new_chat, 'save_inherited_selection', lie)
        await harness.service.dispatch('providers.reorder', B_FIRST)
        await settle(harness.service)
    outcome = list(harness.service.state['managementResults'].values())[-1]
    assert outcome['phase'] == 'error'
    assert 'its provider could not be saved' in outcome['error']
    assert 'connection order was not changed' in outcome['error']
    assert harness.settings_path.read_bytes() == before
    assert not harness.service._session(chat).get('inheritedSelection')


@pytest.mark.asyncio
@pytest.mark.parametrize('operation,arguments', [('provider.select', PICK_B), ('provider.reset', {})])
@pytest.mark.parametrize('existing', [(), ('control',), ('effective',), ('control', 'effective')])
async def test_failed_pin_delete_restores_both_files_written_by_persist(
    harness, monkeypatch, operation, arguments, existing
):
    worker, _loop, _providers, control = worker_for(harness, monkeypatch, 'pinned-chat')
    state = worker.controls.state_path()
    paths = {'control': state, 'effective': state.with_name('effective-configuration.json')}
    state.parent.mkdir(parents=True, exist_ok=True)
    before = {name: f'{{"prior": "{name}"}}'.encode() if name in existing else None for name in paths}
    for name in existing:
        paths[name].write_bytes(before[name])

    def contents():
        return {name: path.read_bytes() if path.exists() else None for name, path in paths.items()}

    written = []
    with monkeypatch.context() as patched:
        original = Path.unlink

        def unlink(path, *args, **kwargs):
            if path.name == 'inherited-selection.json':
                written.append(contents())
                raise PermissionError(13, 'Permission denied')
            return original(path, *args, **kwargs)

        patched.setattr(Path, 'unlink', unlink)
        reply = await control(operation, arguments)

    assert 'PermissionError' in reply['error']
    # persist() had replaced both files before the delete was attempted.
    assert written and all(written[0][name] not in (None, before[name]) for name in paths)
    assert contents() == before
    assert load_inherited_selection(harness.home, 'pinned-chat') == PIN_A
