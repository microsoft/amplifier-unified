import os
from pathlib import Path
import subprocess
import unittest
import pytest

from amplifier_web.runtime_controls import public_config, restore_redactions, validate_plan


@pytest.mark.asyncio
async def test_explicit_recovery_control_only_arms_with_host_binding(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from test_task_continuity import controls
    monkeypatch.setenv('AMPLIFIER_WEB_HOME', str(tmp_path))
    control = controls('recovery')
    recovery = SimpleNamespace(request_recovery=AsyncMock(return_value={'status': 'armed'}),
                               recovery_status=lambda: {'status': 'armed'})
    control.coordinator.register_capability('web.continuity.recovery', recovery)
    try:
        with pytest.raises(ValueError, match='original host command'):
            await control.perform('context.recovery.request', {})
        assert await control.perform('context.recovery.request', {
            '_recoveryCommand': {'id': 'exact-command', 'interruptionRevision': 3},
            'targetBytes': 5000}) == {'status': 'armed'}
        recovery.request_recovery.assert_awaited_once_with(
            'exact-command', 3, target_bytes=5000)
        control.runtime.generation = {'id': 'busy'}
        with pytest.raises(ValueError, match='current response'):
            await control.perform('context.recovery.request', {
                '_recoveryCommand': {'id': 'another', 'interruptionRevision': 3}})
        assert await control.perform('context.recovery.status') == {'status': 'armed'}
        assert control.coordinator.session_state.get('goal') is None
    finally:
        await control.close()


@pytest.mark.parametrize('preserve', [False, True])
async def test_cancelled_restore_retains_controls_and_releases_persistence_guard(
        tmp_path, monkeypatch, preserve):
    import asyncio
    import json
    from unittest.mock import AsyncMock
    from types import SimpleNamespace
    from test_task_continuity import controls, create
    monkeypatch.setenv('AMPLIFIER_WEB_HOME', str(tmp_path))
    original, restored = controls('cold-task'), controls('cold-task')
    started, release = asyncio.Event(), asyncio.Event()
    original.coordinator.session_state['mode_discovery'] = SimpleNamespace(
        find=lambda name: SimpleNamespace(name=name), list_modes=lambda: [])
    original.coordinator.hooks = SimpleNamespace(emit=AsyncMock())
    await create(original, maxTurns=8)
    await original.perform('mode.set', {'name': 'review-only'})
    before = original.state_path().read_bytes()
    restored.preserve_configuration = preserve
    restored.coordinator.session_state['mode_discovery'] = original.coordinator.session_state['mode_discovery']
    async def activation(*args):
        started.set()
        await release.wait()
    restored.coordinator.hooks = SimpleNamespace(emit=activation)
    pending = asyncio.create_task(restored.restore())
    try:
        await asyncio.wait_for(started.wait(), 2)
        assert restored.state_path().read_bytes() == before
        pending.cancel()
        with pytest.raises(asyncio.CancelledError):
            await pending
        assert restored.state_path().read_bytes() == before
        assert restored.preserve_configuration is preserve
        assert not restored._restoring
        # A later successful preparation uses the same saved values. No replay
        # of the cancelled task input or automatic limit change is implied.
        release.set()
        await restored.restore()
        assert json.loads(restored.state_path().read_text())['mode'] == 'review-only'
        assert restored.preserve_configuration is preserve
        if preserve:
            assert restored.state_path().read_bytes() == before
        else:
            await restored.perform('task.update', {
                'commandId': 'ordinary-after-restore', 'expectedRevision': 1, 'maxTurns': 12})
            assert json.loads(restored.state_path().read_text())['task']['maxTurns'] == 12
    finally:
        if not pending.done():
            pending.cancel()
            await asyncio.gather(pending, return_exceptions=True)
        await original.close()
        await restored.close()


@pytest.mark.asyncio
@pytest.mark.parametrize('case', ['unique', 'ambiguous', 'different-model', 'different-family', 'existing'])
async def test_saved_selection_requires_exact_connection_id(tmp_path, monkeypatch, case):
    import json
    from types import SimpleNamespace
    from amplifier_web.runtime_controls import RuntimeControls
    monkeypatch.setenv('AMPLIFIER_WEB_HOME', str(tmp_path))
    class Provider:
        def __init__(self, family='openai', model='saved-model'):
            self.family, self.model = family, model
        async def get_info(self):
            return {'id':self.family, 'defaults':{'model':self.model}}
    providers = {'terra':Provider(), 'other':Provider(model='another-model')}
    if case == 'ambiguous': providers['duplicate'] = Provider()
    if case == 'different-model': providers['terra'] = Provider(model='changed-model')
    if case == 'different-family': providers['terra'] = Provider(family='openai-chatgpt')
    if case == 'existing': providers['openai'] = Provider(model='different-default')
    loop = SimpleNamespace(root_provider=None)
    class Coordinator:
        config = {'providers':[]}
        session_state = {}
        def get(self, name): return {'providers':providers, 'orchestrator':loop}.get(name)
        def get_capability(self, name): return None
        def register_capability(self, *args): pass
    controls = RuntimeControls(SimpleNamespace(session_id='restored', coordinator=Coordinator()),
                               SimpleNamespace(generation=None, queued_inputs=0))
    selection = {'instance':'openai', 'model':'saved-model', 'effort':'high'}
    controls.state_path().parent.mkdir(parents=True)
    controls.state_path().write_text(json.dumps({'selection':selection}))
    if case == 'existing':
        await controls.restore()
        expected = selection
        assert controls.selection == expected
        assert loop.root_provider.original is providers[expected['instance']]
        assert loop.root_provider.selection == expected
        assert json.loads(controls.state_path().read_text())['selection'] == expected
        # Restart keeps the exact connection even when its default model differs.
        await controls.restore()
        assert controls.selection == expected
    else:
        with pytest.raises(ValueError, match='available provider instance'):
            await controls.restore()
        assert loop.root_provider is None
        assert json.loads(controls.state_path().read_text())['selection'] == selection
    await controls.close()


class ControlsTests(unittest.TestCase):
    def test_redacted_secrets_restore_by_instance_after_reordering(self):
        old={'providers':[{'module':'provider-test','id':'a','config':{'api_key':'private-a','max_tokens':400}},
                          {'module':'provider-test','id':'b','config':{'api_key':'private-b','max_tokens':500}}]}
        public=public_config(old)
        self.assertNotIn('private',str(public))
        self.assertEqual(public['providers'][0]['config']['max_tokens'],400)
        public['providers'].reverse()
        restored=restore_redactions(public,old)
        self.assertEqual(restored['providers'][0]['config']['api_key'],'private-b')

    def test_invalid_mount_changes_fail_before_persistence(self):
        plan={'session':{'orchestrator':{'module':'loop-live'},'context':{'module':'context-simple'}},
              'providers':[{'module':'provider-test'}]}
        validate_plan(plan)
        plan['providers'][0]['enabled']=False
        with self.assertRaisesRegex(ValueError,'provider'):
            validate_plan(plan)


@pytest.mark.parametrize('bound', [False, True])
async def test_disabled_agent_persistence_retains_exact_edited_and_added_definitions(tmp_path, monkeypatch, bound):
    """Public Foundation toggles, including cold restore; no agent invocation."""
    import copy
    import json
    from types import SimpleNamespace
    from amplifier_core.testing import MockCoordinator
    from amplifier_foundation import SessionConfigurator
    from amplifier_foundation.bundle import Bundle
    from amplifier_web.provider_environment import credential_bindings, rebind_provider_credentials
    from amplifier_web.runtime_controls import RuntimeControls

    monkeypatch.setenv('AMPLIFIER_WEB_HOME', str(tmp_path))
    original = {'instruction': 'Initial definition', 'api_key': 'synthetic-agent-metadata'}
    edited = {**original, 'instruction': 'Edited before disabling',
        'providers': [{'module': 'provider-fixture', 'source': 'fixture-source', 'id': 'fixture',
                       'config': {'api_key': 'synthetic-nested-key', 'model': 'fixture'}}]}
    added = {'instruction': 'Added after preparation', 'values': {'nested': [1, 2, 3]}}

    async def make(plan, initial_disabled=False):
        coordinator = MockCoordinator()
        coordinator.config.clear()
        coordinator.config.update(copy.deepcopy(plan))
        coordinator.session_state.clear()
        await coordinator.mount('orchestrator', SimpleNamespace(root_provider=None))
        session = SimpleNamespace(session_id='agent-persistence', coordinator=coordinator)
        prepared = SimpleNamespace(bundle=Bundle(name='fixture', agents=copy.deepcopy(plan.get('agents', {}))))
        configurator = SessionConfigurator(session, prepared)
        coordinator.register_capability('web.configurator', configurator)
        coordinator.register_capability('web.provider_credentials_bound', bound)
        if initial_disabled:
            # Same pre-shared-settings seam as the host; no prepared-plan fallback.
            coordinator.register_capability('web.agent_definitions', copy.deepcopy(plan['agents']))
            configurator.agent_disable('original')
        controls = RuntimeControls(session, SimpleNamespace(generation=None, queued_inputs=0))
        return controls, configurator

    controls, configurator = await make({'agents': {'original': original}}, initial_disabled=True)
    restored = None
    try:
        controls.persist()
        effective_path = controls.state_path().with_name('effective-configuration.json')
        assert json.loads(effective_path.read_text())['agents']['original'] == {'instruction': original['instruction']}
        assert 'synthetic-agent-metadata' not in effective_path.read_text()
        await controls.perform('configuration.toggle', {'section': 'agents', 'name': 'original', 'enabled': True})
        controls.coordinator.config['agents']['original'] = copy.deepcopy(edited)
        controls.coordinator.config['agents']['added'] = copy.deepcopy(added)
        for name in ('original', 'added'):
            await controls.perform('configuration.toggle', {'section': 'agents', 'name': name, 'enabled': False})
        assert controls.coordinator.config['agents'] == {}
        expected = {'agents': {'original': edited, 'added': added}}
        saved = json.loads(effective_path.read_text())
        assert saved == credential_bindings(expected)
        assert 'synthetic-' not in effective_path.read_text()
        assert json.loads(controls.state_path().read_text())['configurator']['disabled']['agents'] == ['original', 'added']
        # Saved declarations must not alias a mutable live or retained mapping.
        controls.persist()
        assert json.loads(effective_path.read_text()) == saved
        restored_plan, was_bound = rebind_provider_credentials(saved, expected)
        restored_expected = copy.deepcopy(expected)
        restored_expected['agents']['original'].pop('api_key')
        assert was_bound and restored_plan == restored_expected
        changed = copy.deepcopy(expected)
        changed['agents']['original']['providers'][0]['source'] = 'different-source'
        with pytest.raises(ValueError, match='instance/source'):
            rebind_provider_credentials(saved, changed)
        restored, cold_configurator = await make(restored_plan)
        await restored.restore()
        assert restored.coordinator.config['agents'] == {}
        assert cold_configurator.snapshot()['agents']['disabled'] == ['original', 'added']
        assert json.loads(effective_path.read_text()) == saved
        for name, definition in restored_expected['agents'].items():
            await restored.perform('configuration.toggle', {'section': 'agents', 'name': name, 'enabled': True})
            assert restored.coordinator.config['agents'][name] == definition
        # Removing an enabled definition must not resurrect the retained copy.
        restored.coordinator.config['agents'].pop('added')
        restored.persist()
        assert 'added' not in json.loads(effective_path.read_text())['agents']
    finally:
        await controls.close()
        if restored:
            await restored.close()


def test_real_core_controls_and_tool_approval():
    python=os.environ.get('UNIFIED_RUNTIME_PYTHON')
    if not python:
        pytest.skip('Set UNIFIED_RUNTIME_PYTHON to test public Core/Foundation session controls')
    script=Path(__file__).parent/'fixtures/standalone_controls_probe.py'
    completed=subprocess.run([python,str(script)],capture_output=True,text=True,timeout=45)
    assert completed.returncode==0,completed.stdout+completed.stderr
    assert '"approval_enforced": true' in completed.stdout


@pytest.mark.asyncio
@pytest.mark.parametrize("bound", [False, True])
async def test_effective_snapshot_always_sanitizes_credentials_and_restores_exact_selection(
        tmp_path, monkeypatch, bound):
    import copy
    import json
    from types import SimpleNamespace
    from amplifier_web.provider_environment import HOST_CREDENTIAL, credential_bindings
    from amplifier_web.runtime_controls import RuntimeControls

    monkeypatch.setenv("AMPLIFIER_WEB_HOME", str(tmp_path))
    plan = {
        "session": {"orchestrator": {"module": "loop-live"},
                    "context": {"module": "context-simple"}},
        "providers": [
            {"module": "provider-fixture", "instance_id": "alternate", "source": "alternate-source",
             "config": {"api_key": "synthetic-alternate-key", "model": "alternate-model",
                        "reasoning_effort": "low", "priority": 20}},
            {"module": "provider-fixture", "instance_id": "fable", "source": "fable-source",
             "config": {"api_key": "synthetic-fable-key", "model": "default-model",
                        "reasoning_effort": "high", "priority": 1}},
        ],
        "agents": {"worker": {
            "providers": [{"module": "provider-fixture", "instance_id": "fable", "source": "worker-source",
                           "config": {"api_key": "synthetic-worker-key", "model": "worker-model"}}],
            "agents": {"deep": {
                "providers": [{"module": "provider-fixture", "instance_id": "fable",
                               "config": {"api_key": "${EXACT_NESTED_KEY}", "model": "deep-model"}}],
            }},
        }},
        "tools": [], "hooks": [],
    }
    original = copy.deepcopy(plan)

    class Info(SimpleNamespace):
        def model_copy(self, *, update):
            return Info(**{**vars(self), **update})

    providers = {
        row["instance_id"]: SimpleNamespace(
            priority=row["config"]["priority"],
            get_info=lambda row=row: Info(id="fixture", defaults={
                "model": row["config"]["model"], "reasoning_effort": row["config"]["reasoning_effort"]},
                config_fields=[]))
        for row in plan["providers"]
    }
    loop = SimpleNamespace(root_provider=None)
    loop._select_provider = lambda mounted: loop.root_provider or min(
        mounted.values(), key=lambda provider: provider.priority)
    capabilities = {"web.provider_credentials_bound": bound}
    coordinator = SimpleNamespace(
        config=plan, session_state={},
        get=lambda name: {"providers": providers, "orchestrator": loop}.get(name),
        get_capability=capabilities.get,
        register_capability=lambda name, value: capabilities.update({name: value}))
    session = SimpleNamespace(session_id="inherited-child", coordinator=coordinator, config=plan)
    runtime = SimpleNamespace(generation=None, queued_inputs=0)
    selection = {"instance": "fable", "model": "exact-pinned-model", "effort": "xhigh"}
    controls = RuntimeControls(session, runtime)
    controls.state_path().parent.mkdir(parents=True)
    controls.state_path().write_text(json.dumps({"selection": selection}))
    try:
        await controls.restore()
        controls.persist()
        effective_path = controls.state_path().with_name("effective-configuration.json")
        effective = json.loads(effective_path.read_text())
        assert effective == credential_bindings(plan)
        assert coordinator.config == original
        assert "synthetic-" not in effective_path.read_text()
        assert effective["providers"][0]["config"]["api_key"] == HOST_CREDENTIAL
        assert effective["providers"][1]["config"]["api_key"] == HOST_CREDENTIAL
        assert effective["agents"]["worker"]["providers"][0]["config"]["api_key"] == HOST_CREDENTIAL
        assert effective["agents"]["worker"]["agents"]["deep"]["providers"][0]["config"]["api_key"] == "${EXACT_NESTED_KEY}"
        assert json.loads(controls.state_path().read_text())["selection"] == selection
        current = await controls.perform("configuration.providers")
        assert current["selection"] == current["effective"] == selection
        assert current["pinned"]
        assert loop.root_provider.original is providers["fable"]
        assert [row["config"]["priority"] for row in effective["providers"]] == [20, 1]
        # A same-family account with an identical model is never a restart substitute.
        providers["alternate"].get_info = providers["fable"].get_info
        loop.root_provider = None
        await controls.restore()
        assert loop.root_provider.original is providers["fable"]
        assert controls.selection == selection
        assert providers["fable"].get_info().defaults["model"] == "default-model"
    finally:
        await controls.close()

@pytest.mark.asyncio
@pytest.mark.parametrize('module_default',[None,24000])
async def test_legacy_automatic_budget_restores_without_overriding_module_default(tmp_path,monkeypatch,module_default):
    import json
    from types import SimpleNamespace
    from amplifier_web.runtime_controls import RuntimeControls
    monkeypatch.setenv('AMPLIFIER_WEB_HOME',str(tmp_path))
    loop=SimpleNamespace(max_iterations=10)
    context=SimpleNamespace(max_tokens=module_default)
    class Coordinator:
        config={'session':{'context':{'module':'context-simple'}},'providers':[]}
        session_state={}
        def get(self,name):return {'orchestrator':loop,'context':context}.get(name)
        def get_capability(self,name):return None
        def register_capability(self,*args):pass
    controls=RuntimeControls(SimpleNamespace(session_id='legacy-session',coordinator=Coordinator()),SimpleNamespace(generation=None,queued_inputs=0))
    controls.state_path().parent.mkdir(parents=True)
    controls.state_path().write_text(json.dumps({'budget':{'maxIterations':-1,'contextTokens':None}}))
    await controls.restore()
    assert context.max_tokens==module_default and loop.max_iterations==-1
    assert (await controls.perform('configuration.inspect'))['plan']['session']['context']['module']=='context-simple'
    controls.persist()
    saved=json.loads(controls.state_path().read_text())
    assert saved['budget'].get('contextTokens')==module_default
    if module_default is None:assert 'contextTokens' not in saved['budget']


@pytest.mark.asyncio
async def test_unpin_preserves_output_budget_and_restores_automatic_provider(tmp_path, monkeypatch):
    import json
    from types import SimpleNamespace
    from amplifier_web.runtime_controls import RuntimeControls
    monkeypatch.setenv('AMPLIFIER_WEB_HOME',str(tmp_path))
    class Copyable(SimpleNamespace):
        def model_copy(self, update):
            return Copyable(**{**vars(self), **update})
    class Provider:
        request = None
        def __init__(self, model): self.model = model
        def get_info(self): return Copyable(defaults={'model':self.model})
        async def complete(self, request, **kwargs): self.request = request
    default, pinned = Provider('default-model'), Provider('custom-default')
    providers = {'default':default, 'other':pinned}
    loop = SimpleNamespace(root_provider=None,max_iterations=10)
    loop._select_provider = lambda mounted: loop.root_provider or next(iter(mounted.values()))
    context = SimpleNamespace(max_tokens=None)
    class Coordinator:
        config={'session':{},'providers':[]}
        session_state={}
        def get(self,name): return {'orchestrator':loop,'context':context,'providers':providers}.get(name)
        def get_capability(self,name): return None
        def register_capability(self,*args): pass
    coordinator = Coordinator()
    controls = RuntimeControls(SimpleNamespace(session_id='selection-test',coordinator=coordinator),SimpleNamespace(generation=None,queued_inputs=0))
    await controls.perform('provider.select',{'instance':'other','model':'pinned-model','effort':'high'})
    await controls.perform('budget.set',{'maxOutputTokens':321})
    assert (await controls.perform('configuration.providers'))['effective']['model']=='pinned-model'
    await controls.perform('provider.reset')
    result = await controls.perform('configuration.providers')
    assert result['selection'] is None and not result['pinned']
    assert result['effective']=={'instance':'default','model':'default-model','effort':None}
    await loop.root_provider.complete(Copyable(model=None,max_output_tokens=None))
    assert default.request.max_output_tokens==321
    assert default.request.model is None  # Provider default, not the former pin.
    saved=json.loads(controls.state_path().read_text())
    assert saved['selection'] is None and saved['budget']['maxOutputTokens']==321
    # Persisted unpin survives a restart; output budget continues to apply.
    loop.root_provider=None
    restored=RuntimeControls(SimpleNamespace(session_id='selection-test',coordinator=coordinator),SimpleNamespace(generation=None,queued_inputs=0))
    await restored.restore()
    assert not (await restored.perform('configuration.providers'))['pinned']
    await loop.root_provider.complete(Copyable(model=None,max_output_tokens=None))
    assert default.request.max_output_tokens==321
    providers.clear()
    assert (await restored.perform('configuration.providers'))['providers']==[]
    await restored.perform('provider.reset')
    assert loop.root_provider is None
    with pytest.raises(ValueError,match='No provider'):
        await restored.perform('budget.set',{'maxOutputTokens':432,'maxIterations':123})
    assert loop.max_iterations == 10


@pytest.mark.parametrize('identity_field', ['instance_id', 'id'])
def test_team_pulse_redaction_restores_reordered_instances_without_hiding_benign_keys(
        identity_field):
    import copy
    from amplifier_web.runtime_controls import REDACTED

    original = {'tools': [
        {'module': 'tool-team-pulse', identity_field: 'first', 'config': {
            'key': 'SYNTHETIC_PULSE_FIRST', 'url': 'https://first.example.invalid'}},
        {'module': 'tool-team-pulse', identity_field: 'second', 'config': {
            'key': 'SYNTHETIC_PULSE_SECOND', 'url': 'https://second.example.invalid'}},
        {'module': 'tool-keymap-fixture', 'config': {'key': 'F6', 'read_only': True}},
    ]}
    before = copy.deepcopy(original)
    visible = public_config(original)
    visible['tools'][:2] = reversed(visible['tools'][:2])
    edited = copy.deepcopy(visible)
    restored = restore_redactions(visible, original)
    assert restored['tools'] == [original['tools'][1], original['tools'][0], original['tools'][2]]
    assert original == before and visible == edited
    assert [row['config']['key'] for row in visible['tools']] == [REDACTED, REDACTED, 'F6']
    assert [row['config']['url'] for row in visible['tools'][:2]] == [
        'https://second.example.invalid', 'https://first.example.invalid']


@pytest.mark.parametrize('orphan', ['instance', 'field'])
def test_redacted_team_pulse_placeholder_requires_an_exact_prior_value(orphan):
    import copy
    from amplifier_web.runtime_controls import REDACTED

    original = {'tools': [{'module': 'tool-team-pulse', 'instance_id': 'known',
                          'config': {'key': 'SYNTHETIC_PRIOR_KEY'}}]}
    before = copy.deepcopy(original)
    edited = {'tools': [{'module': 'tool-team-pulse', 'instance_id': 'known',
                        'config': {'key': REDACTED}}]}
    if orphan == 'instance':
        edited['tools'][0]['instance_id'] = 'unknown'
    else:
        edited['tools'][0]['config'] = {'new_credential': REDACTED}
    with pytest.raises(ValueError, match='A redacted value cannot be used for a new setting'):
        restore_redactions(edited, original)
    assert original == before


@pytest.mark.asyncio
@pytest.mark.parametrize('surface', ['info', 'configSchema'])
async def test_configuration_providers_preserves_metadata_but_omits_declared_secret_values(
        tmp_path, monkeypatch, surface):
    """Exercise the public runtime control with offline, serialization-real metadata."""
    import copy
    import json
    from types import SimpleNamespace
    from amplifier_web.provider_probe import public as public_provider_metadata
    from amplifier_web.runtime_controls import RuntimeControls

    monkeypatch.setenv('AMPLIFIER_WEB_HOME', str(tmp_path / 'unified'))
    fields = [
        {'id': 'connection', 'display_name': 'Connection', 'field_type': 'secret',
         'required': True, 'value': 'SYNTHETIC_METADATA_VALUE',
         'default': 'SYNTHETIC_METADATA_DEFAULT'},
        {'id': 'region', 'display_name': 'Region', 'field_type': 'text',
         'required': False, 'value': 'west', 'default': 'west'},
    ]
    info = {'id': 'fixture', 'display_name': 'Offline fixture',
            'defaults': {'model': 'fixture-model', 'reasoning_effort': 'low'},
            'config_fields': copy.deepcopy(fields)}
    schema = {'fields': copy.deepcopy(fields)}
    before = copy.deepcopy((info, schema))
    calls = []

    class Provider:
        def get_info(self):
            calls.append('get_info')
            return copy.deepcopy(info)

        def get_config_schema(self):
            calls.append('get_config_schema')
            return copy.deepcopy(schema)

        async def list_models(self):
            pytest.fail('Metadata inspection must not query models')

        async def complete(self, *args, **kwargs):
            pytest.fail('Metadata inspection must not invoke inference')

    provider = Provider()
    providers = {'fixture-instance': provider}
    selections = []

    def select(mounted):
        selections.append(mounted)
        assert mounted is providers
        return provider

    loop = SimpleNamespace(root_provider=None, config={}, _select_provider=select)
    plan = {'providers': [{'module': 'provider-fixture', 'instance_id': 'fixture-instance',
                           'config': {'model': 'fixture-model'}}]}
    capabilities = {}
    coordinator = SimpleNamespace(
        config=plan, session_state={},
        get=lambda name: {'providers': providers, 'orchestrator': loop}.get(name),
        get_capability=capabilities.get,
        register_capability=capabilities.__setitem__)
    controls = RuntimeControls(
        SimpleNamespace(session_id='synthetic-provider-metadata', coordinator=coordinator, config=plan),
        SimpleNamespace(generation=None, queued_inputs=0))
    try:
        result = await controls.perform('configuration.providers')
        assert calls == ['get_info', 'get_config_schema', 'get_info']
        assert selections == [providers]
        assert (info, schema) == before
        assert result['effective'] == {
            'instance': 'fixture-instance', 'model': 'fixture-model', 'effort': 'low'}
        assert result['delegationRouting'] == {
            'modelInheritance': 'bundle', 'crossProviderRestriction': 'not_enforced',
            'resolverActive': False}
        assert len(result['providers']) == 1
        row = result['providers'][0]
        assert row['id'] == 'fixture-instance' and row['module'] == 'provider-fixture'
        expected = copy.deepcopy(info if surface == 'info' else schema)
        field_key = 'config_fields' if surface == 'info' else 'fields'
        del expected[field_key][0]['value']
        del expected[field_key][0]['default']
        # Match the existing semantic secret-metadata rule, independently
        # spelling out the expected safe record rather than only using an oracle.
        assert public_provider_metadata(info if surface == 'info' else schema) == expected
        assert row[surface] == expected
        assert 'SYNTHETIC_METADATA_' not in json.dumps(row[surface])
    finally:
        await controls.close()


@pytest.mark.parametrize('changed', ['module', 'source', 'duplicate'])
def test_redacted_restore_cannot_borrow_another_source_or_ambiguous_identity(changed):
    import copy
    from amplifier_web.runtime_controls import REDACTED
    old = {'tools': [{'module': 'tool-team-pulse', 'id': 'pulse',
                     'source': 'https://example.invalid/original',
                     'config': {'key': 'SYNTHETIC_PRIOR'}}]}
    edited = copy.deepcopy(old)
    edited['tools'][0]['config']['key'] = REDACTED
    if changed == 'duplicate':
        old['tools'].append(copy.deepcopy(old['tools'][0]))
    else:
        edited['tools'][0][changed] = 'different'
    with pytest.raises(ValueError, match='redacted value cannot be used'):
        restore_redactions(edited, old)


@pytest.mark.parametrize('changed', ['unchanged', 'module', 'source'])
def test_dictionary_module_restore_requires_the_same_owner(changed):
    import copy
    old = {'session': {'context': {'module': 'context-fixture', 'source': 'original-source',
                                  'config': {'api_key': 'SYNTHETIC_CONTEXT_KEY'}}}}
    before = copy.deepcopy(old)
    edited = public_config(old)
    if changed == 'unchanged':
        assert restore_redactions(edited, old) == old
    else:
        edited['session']['context'][changed] = 'different'
        with pytest.raises(ValueError, match='redacted value cannot be used'):
            restore_redactions(edited, old)
    assert old == before


def test_nested_configuration_arrays_and_null_round_trip_without_inventing_missing_values():
    import copy
    from amplifier_web.runtime_controls import REDACTED
    old = {'tools': [{'module': 'tool-fixture', 'config': {
        'headers': [{'authorization': 'SYNTHETIC_HEADER', 'label': 'first'},
                    {'authorization': None, 'label': 'second'}],
        'routes': [{'module': 'backend', 'authorization': 'SYNTHETIC_ROUTE_A'},
                   {'module': 'backend', 'authorization': 'SYNTHETIC_ROUTE_B'}],
        'api_key': None, 'modes': ['one', 'two']}}]}
    before = copy.deepcopy(old)
    visible = public_config(old)
    assert visible['tools'][0]['config']['api_key'] == REDACTED
    assert restore_redactions(visible, old) == before == old
    visible['tools'][0]['config']['new_secret'] = REDACTED
    with pytest.raises(ValueError, match='redacted value cannot be used'):
        restore_redactions(visible, old)


def test_secret_metadata_omission_does_not_change_generic_tool_result_data():
    from amplifier_core import ToolResult
    payload = {'field_type': 'secret', 'default': 'user-authored example', 'value': 'user text'}
    result = ToolResult(success=True, output=payload)
    # This is the same serializer used by RuntimeControls.invoke for arbitrary results.
    assert public_config(result)['output'] == payload
    assert public_config({'fields': [payload]}, metadata=True) == {
        'fields': [{'field_type': 'secret'}]}


@pytest.mark.parametrize('agent_name', ['config', 'module', 'worker'])
def test_agent_names_do_not_turn_nested_mounts_into_unbound_config_data(agent_name):
    original = {'agents': {agent_name: {'providers': [{
        'module': 'provider-fixture', 'instance_id': 'p', 'source': 'original-source',
        'config': {'api_key': 'SYNTHETIC_AGENT_KEY'}}]}}}
    visible = public_config(original)
    assert restore_redactions(visible, original) == original
    visible['agents'][agent_name]['providers'][0]['source'] = 'different-source'
    with pytest.raises(ValueError, match='redacted value cannot be used'):
        restore_redactions(visible, original)


@pytest.fixture
def managed_module_source(tmp_path, monkeypatch):
    """Real Git identity in a synthetic retiring generation; no live data."""
    import json
    from types import SimpleNamespace

    home = tmp_path / 'app'
    root = home / 'updates/releases' / ('a' * 32) / 'foundation/cache/fixture'
    module = root / 'modules/hook-source-lifetime-fixture'
    package = module / 'amplifier_module_hook_source_lifetime_fixture'
    package.mkdir(parents=True)
    # Shared-source resolution validates the repository root before selecting
    # the module subdirectory; both fixture commits must be valid repositories.
    (root / 'bundle.yaml').write_text(
        'bundle:\n  name: source-lifetime-fixture\n  version: 1.0.0\n')
    (module / 'pyproject.toml').write_text(
        '[project]\nname="amplifier-module-hook-source-lifetime-fixture"\n'
        'version="1.0"\ndependencies=[]\n')
    code = package / '__init__.py'
    code.write_text(
        "__amplifier_module_type__ = 'hook'\nVERSION = 1\n"
        "async def mount(coordinator, config=None):\n"
        "    coordinator.register_capability('fixture.source_lifetime', "
        "{'version': VERSION, 'file': __file__})\n")
    url = 'https://example.invalid/source-lifetime'

    def git(*args, cwd=root):
        return subprocess.check_output(['git', '-C', str(cwd), *args],
                                       stderr=subprocess.DEVNULL, text=True).strip()

    git('init', '-b', 'main')
    git('config', 'user.name', 'Fixture')
    git('config', 'user.email', 'fixture@example.invalid')
    git('remote', 'add', 'origin', url + '.git')
    git('add', '.')
    git('commit', '-m', 'source lifetime fixture')
    commit = git('rev-parse', 'HEAD')
    metadata = root / '.amplifier_cache_meta.json'
    metadata.write_text(json.dumps({'git_url': url, 'ref': 'main', 'commit': commit}))
    monkeypatch.setenv('AMPLIFIER_WEB_HOME', str(home))
    yield SimpleNamespace(home=home, root=root, module=module, code=code, git=git,
        url=url, commit=commit, metadata=metadata,
        portable='git+' + url + '@' + commit + '#subdirectory=' + module.relative_to(root).as_posix())
    # Two cases mount this module in the test process, each from its own
    # store, and Core refuses to import a package that is already loaded from
    # another path. Forget it, so that the second case in a process can mount.
    import sys
    for name in [name for name in sys.modules if name == package.name or name.startswith(package.name + '.')]:
        del sys.modules[name]


@pytest.mark.parametrize('spelling', ['path', 'file', 'file-subdirectory'])
def test_configuration_save_keeps_exact_sources_without_generation_paths(managed_module_source, spelling):
    import copy
    import json
    from amplifier_web.host.components import declarations
    from test_task_continuity import controls

    c = managed_module_source
    source = (str(c.module) if spelling == 'path' else c.module.as_uri() if spelling == 'file'
              else c.root.as_uri() + '#subdirectory=' + c.module.relative_to(c.root).as_posix())
    mounted = {'source': source, 'config': {'api_key': 'SYNTHETIC_SECRET', 'limit': 7}}
    plan = {
        'session': {'orchestrator': {'module': 'loop-live', **mounted},
                    'context': {'module': 'context-fixture', **mounted}},
        'providers': [{'module': 'provider-fixture', 'id': 'exact-account', **mounted}],
        'tools': [{'module': 'tool-fixture', **mounted},
                  {'module': 'tool-disabled', 'enabled': False, **mounted}],
        'hooks': [{'module': 'hook-fixture', **mounted}],
        'spawn': {'tools': [{'module': 'tool-spawn', **mounted}]},
        'agents': {'child': {'agents': {'nested': {'tools': [{'module': 'tool-child', **mounted}]}}}},
        # Module-looking arbitrary config and resources are not declarations.
        'context': {'policy': source},
        'instruction': source,
    }
    plan['tools'][0]['config'] = {'nested': {'module': 'example', 'source': source}}
    original = copy.deepcopy(plan)
    evidence = [c.metadata, c.code, *(c.root / '.git' / name for name in ('HEAD', 'index', 'config'))]
    before = [path.read_bytes() for path in evidence]
    controller = controls('saved-sources')
    controller.coordinator.config = copy.deepcopy(plan)
    prepared = controller.prepare_configuration(public_config(plan))
    expected = copy.deepcopy(plan)
    for row in declarations(expected):
        row['source'] = c.portable
    assert prepared == expected
    controller.save_configuration(prepared)
    saved = controller.state_path().with_name('configuration.json')
    assert json.loads(saved.read_text()) == expected
    # Direct native writers also use the persistence boundary.
    controller.save_configuration(plan)
    assert json.loads(saved.read_text()) == expected
    assert plan == original == controller.coordinator.config
    assert [path.read_bytes() for path in evidence] == before


def test_configuration_save_normalizes_base_cache_repository_root(managed_module_source):
    from amplifier_web.host.components import portable_module_sources

    c = managed_module_source
    root = c.home / 'foundation/cache/fixture'
    root.parent.mkdir(parents=True)
    c.root.rename(root)
    plan = {'hooks': [{'module': 'hook-fixture', 'source': str(root)}]}
    saved = portable_module_sources(plan, c.home)
    assert saved['hooks'][0]['source'] == 'git+' + c.url + '@' + c.commit


@pytest.mark.parametrize('change', [
    'external-local', 'unmanaged-local', 'dirty', 'staged', 'extra-source',
    'head-mismatch', 'remote-mismatch', 'missing-metadata', 'missing-source',
    'ignored-module', 'symlink', 'git-pin', 'credential-url',
])
def test_configuration_save_never_guesses_unverified_or_local_sources(
        managed_module_source, tmp_path, change):
    import json
    from test_task_continuity import controls

    c = managed_module_source
    source = str(c.module)
    if change in {'external-local', 'unmanaged-local'}:
        destination = tmp_path / 'external' if change == 'external-local' else c.home / 'user-checkout'
        c.root.rename(destination)
        source = str(destination / c.module.relative_to(c.root))
    elif change == 'dirty':
        c.code.write_text(c.code.read_text().replace('VERSION = 1', 'VERSION = 9'))
    elif change == 'staged':
        previous = c.code.read_text()
        c.code.write_text(previous.replace('VERSION = 1', 'VERSION = 9'))
        c.git('add', str(c.code.relative_to(c.root)))
        c.code.write_text(previous)  # HEAD/worktree match; the index still differs.
    elif change == 'extra-source':
        (c.module / 'extra.py').write_text('custom = True\n')
    elif change == 'head-mismatch':
        metadata = json.loads(c.metadata.read_text())
        c.metadata.write_text(json.dumps({**metadata, 'commit': 'f' * 40}))
    elif change == 'remote-mismatch':
        c.git('remote', 'set-url', 'origin', 'https://other.invalid/source-lifetime')
    elif change == 'missing-metadata':
        c.metadata.unlink()
    elif change == 'missing-source':
        c.root.rename(tmp_path / 'retired-checkout')
    elif change == 'ignored-module':
        path = c.root / 'ignored-local-module'
        path.mkdir()
        (path / 'module.py').write_text('custom = True\n')
        with (c.root / '.git/info/exclude').open('a') as handle:
            handle.write('\nignored-local-module/\n')
        source = str(path)
    elif change == 'symlink':
        alias = c.root.parent / 'alias'
        alias.symlink_to(c.root, target_is_directory=True)
        source = str(alias / c.module.relative_to(c.root))
    elif change == 'git-pin':
        source = 'git+https://other.invalid/explicit@v1.2#subdirectory=custom'
    elif change == 'credential-url':
        url = c.url.replace('https://', 'https://SYNTHETIC_SECRET@')
        c.git('remote', 'set-url', 'origin', url)
        metadata = json.loads(c.metadata.read_text())
        c.metadata.write_text(json.dumps({**metadata, 'git_url': url}))
    plan = {'hooks': [{'module': 'hook-source-lifetime-fixture', 'source': source,
                       'enabled': False, 'config': {'keep': [1, 2, 3]}}]}
    controller = controls('preserved-sources')
    controller.save_configuration(plan)
    assert json.loads(controller.state_path().with_name('configuration.json').read_text()) == plan


async def test_configuration_save_uses_shared_object_identity_not_its_moving_binding(
        managed_module_source, monkeypatch):
    import json
    from amplifier_foundation.sources.shared import SharedSourceStore
    from amplifier_web.host.components import portable_module_sources

    c = managed_module_source
    store = SharedSourceStore(c.home / 'source-store')
    obj = await store.bind(c.root.parent, c.url, 'main', c.commit, existing=c.root)
    source = str(obj / c.module.relative_to(c.root))
    before = (obj / '.amplifier_cache_meta.json').read_bytes()
    plan = {'hooks': [{'module': 'hook-source-lifetime-fixture', 'source': source}]}
    saved = portable_module_sources(plan, c.home)
    assert saved['hooks'][0]['source'] == c.portable
    assert json.loads(before)['commit'] == c.commit
    assert (obj / '.amplifier_cache_meta.json').read_bytes() == before
    # No cross-call cache: changed evidence must be observed at the next save.
    monkeypatch.setattr('amplifier_foundation.sources.shared.clean_checkout', lambda root: False)
    assert portable_module_sources(plan, c.home) == plan


@pytest.mark.parametrize('count', [1, 50])
def test_configuration_source_inspection_is_once_per_used_root(managed_module_source, monkeypatch, count):
    from amplifier_foundation.sources import shared
    from amplifier_web.host.components import portable_module_sources

    c = managed_module_source
    inspected = []
    original = shared.clean_checkout

    def observed(root):
        inspected.append(root)
        return original(root)

    monkeypatch.setattr(shared, 'clean_checkout', observed)
    plan = {'hooks': [{'module': 'hook-fixture', 'id': str(i), 'source': str(c.module)}
                      for i in range(count)]}
    result = portable_module_sources(plan, c.home)
    assert [row['source'] for row in result['hooks']] == [c.portable] * count
    assert inspected == [c.root]


async def test_saved_module_source_prepares_after_reset_moves_generation(managed_module_source, tmp_path, monkeypatch):
    """Real save, offline Git resolution, Foundation prepare and Core mount.

    On the old producer this reaches ModuleActivationError at the retired path.
    The candidate must load the saved commit, not the newer remote main branch.
    """
    import json
    import shutil
    import sys
    from amplifier_foundation import Bundle
    from amplifier_web.host.components import installed_package_source
    from test_task_continuity import controls

    c = managed_module_source
    origin = tmp_path / 'offline-origin'
    shutil.copytree(c.root, origin)
    code = origin / c.code.relative_to(c.root)
    code.write_text(code.read_text().replace('VERSION = 1', 'VERSION = 2'))
    c.git('add', str(code.relative_to(origin)), cwd=origin)
    c.git('commit', '-m', 'newer remote main must not replace saved commit', cwd=origin)
    assert c.git('rev-parse', 'HEAD', cwd=origin) != c.commit
    # Rewrite only this synthetic URL in child Git processes; never use network
    # or change the machine's Git settings. All caches are task-local.
    monkeypatch.setenv('GIT_CONFIG_COUNT', '1')
    monkeypatch.setenv('GIT_CONFIG_KEY_0', 'url.' + origin.as_uri() + '.insteadOf')
    monkeypatch.setenv('GIT_CONFIG_VALUE_0', c.url)
    monkeypatch.setenv('GIT_ALLOW_PROTOCOL', 'file')
    monkeypatch.setenv('AMPLIFIER_HOME', str(tmp_path / 'shared'))
    monkeypatch.setenv('AMPLIFIER_SOURCE_STORE', str(tmp_path / 'new-source-store'))
    monkeypatch.setattr(sys, 'dont_write_bytecode', True)
    controller = controls('reset-source')
    controller.save_configuration({'hooks': [
        {'module': 'hook-source-lifetime-fixture', 'source': str(c.module)}]})
    saved = json.loads(controller.state_path().with_name('configuration.json').read_text())
    # The same directory move as reset; no backup search or module-name fallback.
    (c.home / 'updates').rename(tmp_path / 'retired-updates')
    assert not c.module.exists()
    bundle = Bundle(name='saved-source', hooks=saved['hooks'], session={
        'orchestrator': {'module': 'loop-live', 'source': installed_package_source(
            'amplifier-module-loop-live', 'amplifier_module_loop_live')},
        'context': {'module': 'context-simple', 'source': installed_package_source(
            'amplifier-module-context-simple', 'amplifier_module_context_simple')},
    })
    prepared = await bundle.prepare(install_deps=False, strict=True, cache_dir=tmp_path / 'fresh-cache')
    session = await prepared.create_session(session_id='reset-source-qualified')
    try:
        mounted = session.coordinator.get_capability('fixture.source_lifetime')
        assert mounted['version'] == 1
        assert Path(mounted['file']).is_relative_to(tmp_path / 'new-source-store')
        assert saved['hooks'][0]['source'] == c.portable
    finally:
        await session.cleanup()
        await controller.close()


@pytest.mark.parametrize('case', ['no-home', 'logical-only'])
def test_portable_sources_without_managed_paths_need_no_foundation_or_git(tmp_path, monkeypatch, case):
    import builtins
    from amplifier_web.host.components import portable_module_sources

    plan = {'tools': [{'module': 'tool-fixture', 'source':
        str(tmp_path / 'app/foundation/cache/missing') if case == 'no-home'
        else 'git+https://example.invalid/fixture@explicit-pin'}]}
    imported = builtins.__import__

    def checked(name, *args, **kwargs):
        if name.startswith('amplifier_foundation'):
            pytest.fail('Logical sources must not inspect Foundation caches')
        return imported(name, *args, **kwargs)

    monkeypatch.setattr(builtins, '__import__', checked)
    monkeypatch.setattr(subprocess, 'check_output',
                        lambda *a, **kw: pytest.fail('Logical sources must not invoke Git'))
    assert portable_module_sources(plan, None if case == 'no-home' else tmp_path / 'app') == plan


@pytest.mark.parametrize('changed', [None, 'module', 'instance', 'revision', 'dirty'])
def test_portable_redacted_edit_requires_exact_verified_owner(managed_module_source, changed):
    import copy
    from test_task_continuity import controls

    c = managed_module_source
    controller = controls('portable-redactions')
    original = {'session': {'orchestrator': {'module': 'loop-live'},
                            'context': {'module': 'context-simple'}},
                'providers': [{'module': 'provider-fixture', 'instance_id': 'chosen',
                    'source': str(c.module), 'config': {'api_key': 'SYNTHETIC_EXACT_SECRET'}}]}
    controller.coordinator.config = copy.deepcopy(original)
    edited = public_config(original)
    row = edited['providers'][0]
    row['source'] = c.portable
    if changed == 'dirty':
        c.code.write_text(c.code.read_text().replace('VERSION = 1', 'VERSION = 9'))
    elif changed in {'module', 'instance'}:
        row['module' if changed == 'module' else 'instance_id'] = 'different'
    elif changed == 'revision':
        row['source'] = c.portable.replace(c.commit, 'f' * 40)
    if changed:
        with pytest.raises(ValueError, match='redacted value cannot be used'):
            controller.prepare_configuration(edited)
    else:
        saved = controller.prepare_configuration(edited)
        assert saved['providers'][0]['source'] == c.portable
        assert saved['providers'][0]['config']['api_key'] == 'SYNTHETIC_EXACT_SECRET'
    assert controller.coordinator.config == original


@pytest.mark.parametrize('bound', [False, True])
async def test_effective_snapshot_and_inspection_use_portable_sources(managed_module_source, bound, monkeypatch):
    import copy
    import json
    from amplifier_foundation import Bundle
    from amplifier_web.host.components import prepare_bundle
    from amplifier_web.provider_environment import HOST_CREDENTIAL
    from test_task_continuity import controls

    c = managed_module_source
    controller = controls('effective-sources')
    provider = {'module': 'provider-fixture', 'source': str(c.module),
                'config': {'api_key': 'SYNTHETIC_SECRET'}}
    plan = {'providers': [provider], 'agents': {'child': {'providers': [copy.deepcopy(provider)]}},
            'tools': [{'module': 'tool-fixture', 'source': str(c.module)}],
            'context': {'data': str(c.module)}}
    bundle = Bundle(name='portable-snapshot', providers=plan['providers'], agents=plan['agents'],
                    tools=plan['tools'])
    prepared = await prepare_bundle(bundle, source_home=c.home, install_deps=False, strict=True,
        cache_dir=c.home / 'foundation/cache', source_resolver=lambda module, source: str(c.module))
    controller.coordinator.config = {**prepared.mount_plan, 'context': plan['context']}
    original = copy.deepcopy(controller.coordinator.config)
    controller.coordinator.register_capability('web.provider_credentials_bound', bound)
    monkeypatch.setattr(subprocess, 'check_output',
                        lambda *a, **kw: pytest.fail('A checkpoint/read must not invoke Git'))
    controller.persist()
    saved_text = controller.state_path().with_name('effective-configuration.json').read_text()
    assert 'SYNTHETIC_SECRET' not in saved_text
    saved = json.loads(saved_text)
    for node in (saved, saved['agents']['child']):
        assert node['providers'][0]['source'] == c.portable
        assert node['providers'][0]['config']['api_key'] == HOST_CREDENTIAL
    inspected = controller.configuration()
    assert inspected['plan']['tools'][0]['source'] == c.portable
    assert inspected['modules'][0]['source'] == c.portable
    assert saved['context'] == plan['context']
    assert controller.coordinator.config == original


@pytest.mark.parametrize('changed', [None, 'module', 'instance', 'revision', 'dirty'])
def test_portable_inherited_credential_binding_requires_exact_source(managed_module_source, changed):
    """Covers the credential-owner integration required by portable snapshots."""
    import copy
    from amplifier_web.provider_environment import credential_bindings, rebind_provider_credentials
    from amplifier_web.host.components import portable_module_sources

    c = managed_module_source
    row = {'module': 'provider-fixture', 'instance_id': 'chosen',
           'source': str(c.module), 'config': {'api_key': 'SYNTHETIC_EXACT_SECRET'}}
    authorized = {'providers': [row], 'agents': {'child': {'providers': [copy.deepcopy(row)]}}}
    edited = credential_bindings(portable_module_sources(authorized, c.home))
    if changed == 'dirty':
        c.code.write_text(c.code.read_text().replace('VERSION = 1', 'VERSION = 9'))
    elif changed in {'module', 'instance'}:
        edited['agents']['child']['providers'][0]['module' if changed == 'module' else 'instance_id'] = 'different'
    elif changed == 'revision':
        edited['agents']['child']['providers'][0]['source'] = c.portable.replace(c.commit, 'f' * 40)
    before = copy.deepcopy((edited, authorized))
    if changed:
        with pytest.raises(ValueError, match='instance/source'):
            rebind_provider_credentials(edited, authorized)
    else:
        restored, bound = rebind_provider_credentials(edited, authorized)
        assert bound
        for node in (restored, restored['agents']['child']):
            assert node['providers'][0]['source'] == c.portable
            assert node['providers'][0]['config']['api_key'] == 'SYNTHETIC_EXACT_SECRET'
    assert (edited, authorized) == before


def test_narrow_patch_save_preserves_historical_plan_hash(managed_module_source):
    import json
    from amplifier_web.configuration_authority import fingerprint
    from test_task_continuity import controls

    c = managed_module_source
    controller = controls('narrow-placement')
    plan = {'tools': [{'module': 'tool-apply-patch', 'source': str(c.module),
                       'config': {'working_dir': '/explicit-workspace'}}]}
    expected = fingerprint(plan)
    controller.save_patch_placement(plan)
    saved = json.loads(controller.state_path().with_name('configuration.json').read_text())
    assert fingerprint(saved) == expected
    assert saved['tools'][0]['source'] == str(c.module)


def test_portable_readback_equivalence_is_source_only_and_requires_provenance(managed_module_source):
    import copy
    from amplifier_web.management import Management

    c = managed_module_source
    expected = {'tools': [{'module': 'tool-fixture', 'source': str(c.module),
                          'config': {'path': str(c.module)}}]}
    actual = copy.deepcopy(expected)
    actual['tools'][0]['source'] = c.portable
    assert not Management.configuration_readback_matches(expected, actual)
    assert Management.configuration_readback_matches(expected, actual, home=c.home)
    actual['tools'][0]['config']['path'] = c.portable
    assert not Management.configuration_readback_matches(expected, actual, home=c.home)
    actual['tools'][0]['config']['path'] = str(c.module)
    c.metadata.unlink()
    assert not Management.configuration_readback_matches(expected, actual, home=c.home)


@pytest.mark.parametrize('qualification', [False, True])
@pytest.mark.parametrize('change', [None, 'local', 'wrong-object', 'unselected-store', 'revision', 'instance', 'dirty'])
async def test_provider_binding_uses_only_exact_configured_shared_object(
        managed_module_source, tmp_path, monkeypatch, qualification, change):
    """The real qualifier and live-plan entry share the explicit store, not home."""
    import copy
    import shutil
    from amplifier_foundation import Bundle
    from amplifier_foundation.sources.shared import SharedSourceStore
    from amplifier_web.host.config import HostConfig
    from amplifier_web.host.session import apply_runtime_plan
    from amplifier_web.provider_environment import credential_bindings, rebind_provider_credentials

    c = managed_module_source
    store = SharedSourceStore(tmp_path / 'selected-shared-store')
    home = c.home / 'updates/releases/qualification' if qualification else c.home
    obj = await store.bind(home / 'foundation/cache', c.url, 'main', c.commit, existing=c.root)
    source = obj / c.module.relative_to(c.root)
    monkeypatch.setenv('AMPLIFIER_WEB_HOME', str(home))
    monkeypatch.setenv('AMPLIFIER_SOURCE_STORE', str(store.root))
    row = {'module': 'provider-fixture', 'instance_id': 'selected',
           'source': str(source), 'config': {'api_key': 'SYNTHETIC_EXACT_CREDENTIAL'}}
    session = {'orchestrator': {'module': 'loop-live'}, 'context': {'module': 'context-simple'}}
    authorized = {'session': session, 'providers': [row],
                  'agents': {'child': {'providers': [copy.deepcopy(row)]}}}
    edited = credential_bindings(authorized)
    for node in (edited, edited['agents']['child']):
        node['providers'][0]['source'] = c.portable
    if change in {'local', 'wrong-object'}:
        # Metadata and Git alone do not make a local checkout a store object.
        destination = (tmp_path / 'independent-local' if change == 'local'
                       else store.root / 'objects/not-the-selected-identity')
        shutil.copytree(c.root, destination)
        for node in (authorized, authorized['agents']['child']):
            node['providers'][0]['source'] = str(destination / c.module.relative_to(c.root))
    elif change == 'unselected-store':
        monkeypatch.setenv('AMPLIFIER_SOURCE_STORE', str(tmp_path / 'different-store'))
    elif change == 'revision':
        edited['agents']['child']['providers'][0]['source'] = c.portable.replace(c.commit, 'f' * 40)
    elif change == 'instance':
        edited['agents']['child']['providers'][0]['instance_id'] = 'other'
    elif change == 'dirty':
        code = obj / c.code.relative_to(c.root)
        code.chmod(0o600)
        code.write_text(code.read_text().replace('VERSION = 1', 'VERSION = 9'))
    before = copy.deepcopy((edited, authorized))
    bundle = Bundle(name='shared-provider', session=session, providers=authorized['providers'],
                    agents=authorized['agents'])
    config = HostConfig(home, tmp_path, {}, home / 'foundation')
    if change:
        with pytest.raises(ValueError, match='instance/source'):
            rebind_provider_credentials(edited, authorized)
        with pytest.raises(ValueError, match='instance/source'):
            apply_runtime_plan(bundle, edited, config, tmp_path)
    else:
        rebound, bound = rebind_provider_credentials(edited, authorized)
        assert bound
        # Explicit config.home governs the host entry even if its caller has a
        # different ambient home. The selected source store remains explicit.
        monkeypatch.setenv('AMPLIFIER_WEB_HOME', str(tmp_path / 'unrelated-ambient-home'))
        mounted = apply_runtime_plan(bundle, edited, config, tmp_path)
        assert mounted._host_provider_credentials_bound
        for node in (rebound, rebound['agents']['child'], mounted.to_mount_plan(),
                     mounted.agents['child']):
            assert node['providers'][0]['source'] == c.portable
            assert node['providers'][0]['config']['api_key'] == 'SYNTHETIC_EXACT_CREDENTIAL'
    assert (edited, authorized) == before


async def test_prepared_sources_keep_exact_resolver_and_git_free_checkpoints(
        managed_module_source, tmp_path, monkeypatch):
    """Real Foundation/Core/configurator and production checkpoint hooks, no model."""
    import copy
    import json
    import shutil
    import sys
    from types import SimpleNamespace
    from amplifier_core import HookResult
    from amplifier_foundation import Bundle, SessionConfigurator
    from amplifier_web.host.components import prepare_bundle, installed_package_source
    from amplifier_web.host.session import install_checkpoint_hooks
    from amplifier_web.runtime_controls import RuntimeControls

    c = managed_module_source
    monkeypatch.setattr(sys, 'dont_write_bytecode', True)
    provider = c.root / 'modules/provider-portable-checkpoint-fixture'
    package = provider / 'amplifier_module_provider_portable_checkpoint_fixture'
    package.mkdir(parents=True)
    (provider / 'pyproject.toml').write_text(
        '[project]\nname="amplifier-module-provider-portable-checkpoint-fixture"\n'
        'version="1.0"\ndependencies=[]\n')
    (package / '__init__.py').write_text(
        'from amplifier_core.models import ProviderInfo\n'
        '__amplifier_module_type__ = "provider"\n'
        'class Provider:\n'
        '    name = "fixture"\n'
        '    def get_info(self):\n'
        '        return ProviderInfo(id="fixture", display_name="Fixture", defaults={"model": "offline"})\n'
        '    def get_config_schema(self): return {"fields": []}\n'
        '    async def list_models(self): return []\n'
        '    def parse_tool_calls(self, response): return []\n'
        '    async def complete(self, request, **kwargs): raise AssertionError("No model calls")\n'
        'async def mount(coordinator, config=None):\n'
        '    await coordinator.mount("providers", Provider(), name="fixture")\n')
    c.git('add', str(provider.relative_to(c.root)))
    c.git('commit', '-m', 'checkpoint fixture provider')
    revision = c.git('rev-parse', 'HEAD')
    metadata = json.loads(c.metadata.read_text())
    c.metadata.write_text(json.dumps({**metadata, 'commit': revision}))
    prefix = 'git+' + c.url + '@' + revision + '#subdirectory='
    provider_uri = prefix + provider.relative_to(c.root).as_posix()
    hook_uri = prefix + c.module.relative_to(c.root).as_posix()
    agents = {}
    for i in range(9):
        root = c.root.parent / f'copy-{i}'
        shutil.copytree(c.root, root)
        agents[f'worker-{i}'] = {'hooks': [
            {'module': 'hook-source-lifetime-fixture', 'source': str(root / c.module.relative_to(c.root))}]}
    bundle = Bundle(name='portable-checkpoints', agents=agents, providers=[{
        'module': 'provider-portable-checkpoint-fixture', 'instance_id': 'fixture',
        'source': str(provider), 'config': {'model': 'offline', 'options': {'limit': 1}}}],
        session={
            'orchestrator': {'module': 'loop-live', 'source': installed_package_source(
                'amplifier-module-loop-live', 'amplifier_module_loop_live')},
            'context': {'module': 'context-simple', 'source': installed_package_source(
                'amplifier-module-context-simple', 'amplifier_module_context_simple')},
        })

    observed_sources = []
    def source_resolver(module, source):
        # Canonical display must not change the source policy's observation or
        # fetch a second checkout merely to adopt a new mount-plan spelling.
        observed_sources.append((module, source))
        return source

    async def preparation_failed(failure):
        raise failure.error

    prepared = await prepare_bundle(bundle, source_home=c.home, install_deps=False, strict=True,
        cache_dir=tmp_path / 'preparation-cache', source_resolver=source_resolver,
        provider_failure_policy=preparation_failed)
    assert prepared.mount_plan['providers'][0]['source'] == provider_uri
    assert bundle.agents['worker-0']['hooks'][0]['source'] == hook_uri
    assert ('provider-portable-checkpoint-fixture', str(provider)) in observed_sources
    assert all(not source.startswith('git+') for _, source in observed_sources)
    # Both keys are owned by Foundation preparation, not a new host alias table.
    for hint in (str(provider), provider_uri):
        assert prepared.resolver.resolve('provider-portable-checkpoint-fixture', hint).resolve() == provider
    sources = prepared.resolver.prepared_sources()
    session = await prepared.create_session(session_id='portable-checkpoint-root')
    coordinator = session.coordinator
    runtime = SimpleNamespace(session_id=session.session_id, generation=None, queued_inputs=0)
    configurator = SessionConfigurator(session, prepared)
    coordinator.register_capability('web.configurator', configurator)
    coordinator.register_capability('web.prepared', prepared)
    coordinator.register_capability('web.agent_definitions', copy.deepcopy(coordinator.config['agents']))
    controls = RuntimeControls(session, runtime)
    checkpoints = []

    async def checkpoint(*, timing=None, transcript_required=True):
        checkpoints.append(transcript_required)
        coordinator.get_capability('web.controls.persist')()

    install_checkpoint_hooks(coordinator, runtime, checkpoint)
    effective = controls.state_path().with_name('effective-configuration.json')
    borrowed = coordinator.config['providers'][0]['config']['options']
    try:
        with monkeypatch.context() as hot:
            hot.setattr(subprocess, 'check_output',
                        lambda *a, **kw: pytest.fail('Checkpoint/inspection invoked Git'))
            hot.setattr('amplifier_web.host.components.portable_module_sources',
                        lambda *a, **kw: pytest.fail('Checkpoint/inspection reverified sources'))
            for i in range(20):
                borrowed['limit'] = i
                await coordinator.hooks.emit('tool:post', {'session_id': session.session_id})
                await coordinator.hooks.emit('tool:error', {'session_id': session.session_id})
                await controls.checkpoint()
                saved = json.loads(effective.read_text())
                assert saved['providers'][0]['source'] == provider_uri
                assert saved['providers'][0]['config']['options']['limit'] == i
                assert controls.configuration()['plan']['agents']['worker-0']['hooks'][0]['source'] == hook_uri
            assert len(checkpoints) == 40
            # Real disable/restore paths retain the canonical agent declaration.
            for enabled in (False, True):
                await controls.perform('configuration.toggle', {
                    'section': 'agents', 'name': 'worker-0', 'enabled': enabled})
                assert json.loads(effective.read_text())['agents']['worker-0']['hooks'][0]['source'] == hook_uri
            # A newly contributed declaration is not relabelled with a stale
            # source alias. Only later explicit configuration admission verifies it.
            async def contribute(event, data):
                coordinator.config.setdefault('tools', []).append({
                    'module': 'tool-new-fixture', 'source': str(c.module), 'config': {'keep': [1]}})
                return HookResult()
            coordinator.hooks.register('mode:activated', contribute, name='fixture-mode')
            coordinator.session_state['mode_discovery'] = SimpleNamespace(
                find=lambda name: SimpleNamespace(name=name), list_modes=lambda: [])
            await controls.perform('mode.set', {'name': 'fixture-mode'})
            assert controls.configuration()['plan']['tools'][-1]['source'] == str(c.module)
            assert json.loads(effective.read_text())['tools'][-1]['source'] == str(c.module)
        assert prepared.resolver.prepared_sources() == sources
        calls = []
        check_output = subprocess.check_output
        def observed(*args, **kwargs):
            calls.append(args[0])
            return check_output(*args, **kwargs)
        monkeypatch.setattr(subprocess, 'check_output', observed)
        admitted = controls.prepare_configuration(controls.configuration()['plan'])
        assert admitted['tools'][-1]['source'] == hook_uri and calls
        calls.clear()
        c.code.write_text(c.code.read_text().replace('VERSION = 1', 'VERSION = 9'))
        changed = controls.prepare_configuration(controls.configuration()['plan'])
        assert changed['tools'][-1]['source'] == str(c.module) and calls
        assert coordinator.config['providers'][0]['config']['options'] is borrowed
    finally:
        await controls.close()
        await session.cleanup()


def test_decision_projection_keeps_portable_hint_and_exact_prepared_provider(managed_module_source):
    from amplifier_foundation.bundle import BundleModuleResolver
    from amplifier_web.decision_accounts import AccountResolver, DecisionAccounts, logical_plan
    from amplifier_web.host.components import HostComponents
    from amplifier_web.host.config import HostConfig
    from amplifier_web.host.session import module_source

    c = managed_module_source
    config = HostConfig(c.home, c.home.parent, {'sources': {'modules': {
        'provider-fixture': str(c.module), 'hook-fixture': str(c.module)}}}, c.home / 'foundation')
    row = {'module': 'provider-fixture', 'instance_id': 'selected', 'source': c.portable,
           'config': {'chat_enabled': False, 'decisions': {'enabled': True}, 'api_key': 'SYNTHETIC_KEY'}}
    definitions = {'provider-fixture': {'module': 'hook-fixture'}}
    accounts = DecisionAccounts({'providers': [row]}, None,
        lambda module, source: module_source(config, False, module, source, HostComponents(), portable=True),
        definitions=definitions)
    assert accounts.aliases == {('hook-fixture', c.portable): 'provider-fixture'}
    assert logical_plan(accounts.plan, definitions=definitions)['providers'] == [row]
    prepared = BundleModuleResolver({'provider-fixture': c.module},
        source_paths={('provider-fixture', c.portable): c.module,
                      ('provider-fixture', str(c.module)): c.module})
    resolver = AccountResolver(prepared, accounts.aliases)
    assert resolver.resolve('hook-fixture', c.portable).resolve() == c.module
    with pytest.raises(ValueError, match='authorized account'):
        resolver.resolve('hook-fixture', c.portable.replace(c.commit, 'f' * 40))


@pytest.fixture
def provider_source_control(tmp_path, monkeypatch):
    """Real prepared resolver and saved-plan writer; no provider execution."""
    import copy
    from types import SimpleNamespace
    from unittest.mock import Mock
    from amplifier_foundation.bundle import BundleModuleResolver
    from amplifier_web.runtime_controls import RuntimeControls
    from test_task_continuity import Coordinator
    monkeypatch.setenv('AMPLIFIER_WEB_HOME', str(tmp_path / 'app'))
    paths = {}
    for label in ('A', 'B', 'C'):
        paths[label] = tmp_path / label
        paths[label].mkdir()

    def make(*, selected='B', alter=None, preserve=False):
        coordinator = Coordinator()
        row = {'module': 'provider-fixture', 'id': 'root', 'source': str(paths['A']),
               'config': {'options': {'value': 1}, 'api_key': 'synthetic-secret'}}
        child = {**copy.deepcopy(row), 'source': str(paths['C'])}
        coordinator.config.update(providers=[row], agents={'child': {'providers': [child]}})
        providers = {'root': object()}
        prior_get = coordinator.get
        coordinator.get = lambda key: providers if key == 'providers' else prior_get(key)
        resolver = BundleModuleResolver({'provider-fixture': paths['C']}, source_paths={
            ('provider-fixture', str(paths['A'])): paths[selected],
            ('provider-fixture', str(paths[selected])): paths[selected],
            ('provider-fixture', str(paths['C'])): paths['C']})
        catalog = {'sources': {'root': str(paths[selected])}}
        prepared = SimpleNamespace(resolver=resolver)
        coordinator.register_capability('web.prepared', prepared)
        coordinator.register_capability('web.provider_catalog', catalog)
        case = SimpleNamespace(coordinator=coordinator, providers=providers, resolver=resolver,
                               catalog=catalog, row=row, paths=paths, prepared=prepared)
        if alter:
            alter(case)
        case.resolve = Mock(wraps=prepared.resolver.resolve)
        monkeypatch.setattr(prepared.resolver, 'resolve', case.resolve)
        case.controls = RuntimeControls(SimpleNamespace(session_id='source-test', coordinator=coordinator),
                                       SimpleNamespace(generation=None, queued_inputs=0),
                                       preserve_configuration=preserve)
        case.effective = case.controls.state_path().with_name('effective-configuration.json')
        return case
    return make


async def test_mounted_root_source_persists_without_rewriting_authored_or_nested_plan(provider_source_control, monkeypatch):
    import copy
    import json
    from amplifier_web.provider_environment import HOST_CREDENTIAL
    case = provider_source_control()
    before = copy.deepcopy(case.coordinator.config)
    authored = case.controls.state_path().with_name('configuration.json')
    authored.parent.mkdir(parents=True, exist_ok=True)
    authored.write_text(json.dumps(before))
    original = authored.read_bytes()
    case.coordinator.register_capability('web.provider_credentials_bound', True)
    assert case.resolve.call_count == 2
    case.resolve.side_effect = AssertionError('Checkpoint repeated source resolution')
    monkeypatch.setattr('amplifier_web.host.components.portable_module_sources',
                        lambda *a, **k: pytest.fail('Checkpoint repeated portability/Git inspection'))
    try:
        for number in range(5):
            case.row['config']['options']['value'] = number
            case.controls.persist()
            saved = json.loads(case.effective.read_text())
            assert saved['providers'][0]['source'] == str(case.paths['B'])
            assert saved['providers'][0]['config']['api_key'] == HOST_CREDENTIAL
            assert saved['providers'][0]['config']['options']['value'] == number
            assert saved['agents']['child']['providers'][0]['source'] == str(case.paths['C'])
            assert authored.read_bytes() == original
            assert case.row['source'] == str(case.paths['A'])
        assert case.resolve.call_count == 2
    finally:
        await case.controls.close()


@pytest.mark.parametrize('change', ['source', 'instance', 'module', 'provider-object', 'duplicate', 'disabled'])
async def test_mount_capture_never_relabels_a_changed_root_row(provider_source_control, change):
    import copy
    import json
    case = provider_source_control()
    if change == 'source':
        case.row['source'] = str(case.paths['C'])
    elif change == 'instance':
        case.row['id'] = 'other'
    elif change == 'module':
        case.row['module'] = 'provider-other'
    elif change == 'provider-object':
        case.providers['root'] = object()
    elif change == 'duplicate':
        case.coordinator.config['providers'].append(copy.deepcopy(case.row))
    else:
        case.row['enabled'] = False
    from amplifier_web.provider_environment import credential_bindings
    expected = copy.deepcopy(case.coordinator.config)
    try:
        case.controls.persist()
        saved_text = case.effective.read_text()
        assert 'synthetic-secret' not in saved_text
        assert json.loads(saved_text)['providers'] == credential_bindings(expected)['providers']
    finally:
        await case.controls.close()


@pytest.mark.parametrize('unproven', ['missing-provider', 'disabled', 'duplicate', 'module-only',
                                    'failed-source', 'missing-catalog', 'installed-component'])
async def test_only_genuinely_mounted_source_qualified_choices_are_captured(provider_source_control, unproven):
    import copy
    from amplifier_foundation.bundle import BundleModuleResolver
    from amplifier_web.host.components import ComponentResolver, HostComponents
    def alter(case):
        if unproven == 'missing-provider':
            case.providers.clear()
        elif unproven == 'disabled':
            case.row['enabled'] = False
        elif unproven == 'duplicate':
            case.coordinator.config['providers'].append(copy.deepcopy(case.row))
        elif unproven == 'module-only':
            case.prepared.resolver = BundleModuleResolver({'provider-fixture': case.paths['B']})
        elif unproven == 'failed-source':
            case.prepared.resolver = BundleModuleResolver({'provider-fixture': case.paths['C']},
                source_paths={('provider-fixture', str(case.paths['A'])): case.paths['B'],
                              ('provider-fixture', str(case.paths['B'])): case.paths['B']},
                source_failures={('provider-fixture', str(case.paths['A'])): ValueError('Unprepared')})
        elif unproven == 'missing-catalog':
            case.catalog['sources'].clear()
        else:
            case.prepared.resolver = ComponentResolver(case.resolver,
                HostComponents(installed={'provider-fixture': lambda: str(case.paths['B'])}))
    case = provider_source_control(alter=alter)
    try:
        assert case.controls._mounted_provider_sources == {}
    finally:
        await case.controls.close()


async def test_later_settings_do_not_relabel_prior_mount_and_new_mount_gets_own_capture(provider_source_control):
    import json
    old = provider_source_control(selected='A')
    old.catalog['sources']['root'] = str(old.paths['B'])
    try:
        old.controls.persist()
        assert json.loads(old.effective.read_text())['providers'][0]['source'] == str(old.paths['A'])
        assert old.resolve.call_count == 0
        fresh = provider_source_control(selected='C')
        try:
            fresh.controls.persist()
            assert json.loads(fresh.effective.read_text())['providers'][0]['source'] == str(fresh.paths['C'])
            assert fresh.resolve.call_count == 2
        finally:
            await fresh.controls.close()
    finally:
        await old.controls.close()


@pytest.mark.parametrize('mode', ['preserve', 'restoring', 'task-only'])
async def test_source_projection_keeps_persistence_exemptions(provider_source_control, mode):
    case = provider_source_control(preserve=mode == 'preserve')
    if mode == 'restoring':
        case.controls._restoring = True
    try:
        case.controls.persist(task_only=mode == 'task-only')
        assert not case.effective.exists()
        if mode == 'preserve':
            assert case.resolve.call_count == 0
    finally:
        await case.controls.close()


async def test_checkout_spelling_alone_is_not_a_new_source_pin(provider_source_control, managed_module_source, monkeypatch):
    c = managed_module_source
    monkeypatch.setenv('AMPLIFIER_WEB_HOME', str(c.home))
    from amplifier_foundation.bundle import BundleModuleResolver
    def alter(case):
        case.row['source'] = c.portable
        case.catalog['sources']['root'] = str(c.module)
        case.prepared.resolver = BundleModuleResolver({'provider-fixture': c.module}, source_paths={
            ('provider-fixture', c.portable): c.module, ('provider-fixture', str(c.module)): c.module})
    case = provider_source_control(alter=alter)
    try:
        assert case.controls._mounted_provider_sources == {}
    finally:
        await case.controls.close()


async def test_named_root_instances_keep_distinct_selected_sources(provider_source_control):
    import copy
    import json
    def alter(case):
        second = copy.deepcopy(case.row)
        second.update(id='protected', source=str(case.paths['C']))
        case.coordinator.config['providers'].append(second)
        case.providers['protected'] = object()
        case.catalog['sources']['protected'] = str(case.paths['C'])
    case = provider_source_control(alter=alter)
    try:
        case.controls.persist()
        saved = json.loads(case.effective.read_text())
        assert [(row['id'], row['source']) for row in saved['providers']] == [
            ('root', str(case.paths['B'])), ('protected', str(case.paths['C']))]
        assert saved['agents']['child']['providers'][0]['source'] == str(case.paths['C'])
        assert case.resolve.call_count == 2
    finally:
        await case.controls.close()


@pytest.mark.asyncio
@pytest.mark.parametrize('bound', [None, False, True])
async def test_persist_redacts_oauth_and_api_tokens_in_effective_configuration(tmp_path, monkeypatch, bound):
    """effective-configuration.json never persists plaintext OAuth/API tokens."""
    import copy
    import json
    from types import SimpleNamespace
    from amplifier_web.provider_environment import HOST_CREDENTIAL, rebind_provider_credentials
    from amplifier_web.runtime_controls import RuntimeControls

    monkeypatch.setenv('AMPLIFIER_WEB_HOME', str(tmp_path))
    secrets = (
        'gho_synthetic_copilot_oauth_token_12345',
        'ghu_synthetic_copilot_agent_token_67890',
        'sk-ant-synthetic-anthropic-key-11111',
        'synthetic-access-token-22222',
        'synthetic-refresh-token-33333',
        'synthetic-client-secret-44444',
        'synthetic-nested-copilot-gho-55555',
        'synthetic-team-pulse-key-66666',
        'synthetic-ci-literal-key-77777',
    )
    plan = {
        'session': {
            'orchestrator': {'module': 'loop-live'},
            'context': {'module': 'context-simple', 'config': {'max_tokens': 128000}},
        },
        'providers': [
            {
                'module': 'provider-github-copilot',
                'instance_id': 'copilot',
                'source': 'git+https://github.com/microsoft/amplifier-module-provider-github-copilot@main',
                'config': {
                    'github_token': secrets[0],
                    'copilot_agent_token': secrets[1],
                    'default_model': 'gpt-5',
                    'max_output_tokens': 4096,
                },
            },
            {
                'module': 'provider-anthropic',
                'instance_id': 'anthropic',
                'source': 'git+https://github.com/microsoft/amplifier-module-provider-anthropic@main',
                'config': {
                    'api_key': secrets[2],
                    'default_model': 'claude-sonnet-4-5',
                },
            },
            {
                'module': 'provider-openai-chatgpt',
                'instance_id': 'chatgpt',
                'source': 'git+https://github.com/microsoft/amplifier-module-provider-openai-chatgpt@main',
                'config': {
                    'token_file_path': '/private/oauth.json',
                    'access_token': secrets[3],
                    'refresh_token': secrets[4],
                    'client_secret': secrets[5],
                },
            },
            {
                'module': 'provider-openai',
                'instance_id': 'openai-envref',
                'source': 'git+https://github.com/microsoft/amplifier-module-provider-openai@main',
                'config': {'api_key': '${OPENAI_API_KEY}', 'default_model': 'gpt-5'},
            },
        ],
        'agents': {
            'helper': {
                'providers': [
                    {
                        'module': 'provider-github-copilot',
                        'instance_id': 'copilot-child',
                        'source': 'git+https://github.com/microsoft/amplifier-module-provider-github-copilot@main',
                        'config': {'github_token': secrets[6], 'default_model': 'gpt-5'},
                    }
                ],
            }
        },
        'tools': [
            {'module': 'tool-team-pulse', 'config': {'key': secrets[7], 'url': 'https://pulse.invalid'}},
            {'module': 'tool-skills', 'config': {'visibility': {'visibility_token_budget': 2500}}},
        ],
        'hooks': [
            {
                'module': 'hook-context-intelligence',
                'config': {
                    'destinations': {
                        'literal': {'url': 'https://ci-literal.invalid', 'api_key': secrets[8]},
                        'envref': {'url': 'https://ci-env.invalid', 'api_key': '${GRAPH_API_KEY}'},
                    }
                },
            }
        ],
    }
    original = copy.deepcopy(plan)
    capabilities = {} if bound is None else {'web.provider_credentials_bound': bound}
    coordinator = SimpleNamespace(
        config=plan,
        session_state={},
        get=lambda name: None,
        get_capability=capabilities.get,
        register_capability=lambda name, value: capabilities.update({name: value}),
    )
    session = SimpleNamespace(session_id='copilot-redaction', coordinator=coordinator, config=plan)
    controls = RuntimeControls(session, SimpleNamespace(generation=None, queued_inputs=0))
    try:
        controls.persist()
        effective_path = controls.state_path().with_name('effective-configuration.json')
        persisted_text = effective_path.read_text()
        for secret in secrets:
            assert secret not in persisted_text
        persisted = json.loads(persisted_text)
        # Live coordinator.config stays untouched in memory.
        assert coordinator.config == original
        # Provider literals become host credential markers; explicit envrefs stay references.
        copilot_cfg = persisted['providers'][0]['config']
        assert copilot_cfg['github_token'] == HOST_CREDENTIAL
        assert copilot_cfg['copilot_agent_token'] == HOST_CREDENTIAL
        assert copilot_cfg['default_model'] == 'gpt-5'
        assert copilot_cfg['max_output_tokens'] == 4096
        assert persisted['providers'][1]['config']['api_key'] == HOST_CREDENTIAL
        chatgpt_cfg = persisted['providers'][2]['config']
        assert chatgpt_cfg['token_file_path'] == '/private/oauth.json'
        for field in ('access_token', 'refresh_token', 'client_secret'):
            assert chatgpt_cfg[field] == HOST_CREDENTIAL
        assert persisted['providers'][3]['config']['api_key'] == '${OPENAI_API_KEY}'
        assert persisted['agents']['helper']['providers'][0]['config']['github_token'] == HOST_CREDENTIAL
        # Non-provider literal secrets are omitted; non-secret token settings and envrefs stay intact.
        assert persisted['tools'][0]['config'] == {'url': 'https://pulse.invalid'}
        assert persisted['tools'][1]['config']['visibility']['visibility_token_budget'] == 2500
        assert persisted['session']['context']['config']['max_tokens'] == 128000
        ci_destinations = persisted['hooks'][0]['config']['destinations']
        assert 'api_key' not in ci_destinations['literal']
        assert ci_destinations['envref']['api_key'] == '${GRAPH_API_KEY}'
        # Persisted output remains rebindable for session forks and inherited chats.
        rebound, was_bound = rebind_provider_credentials(persisted, original)
        assert was_bound is True
        assert rebound['providers'] == original['providers']
        assert rebound['agents']['helper']['providers'] == original['agents']['helper']['providers']
    finally:
        await controls.close()
