"""Native resume/admission tests use real storage and no provider calls."""
import asyncio
import copy
import json
import os
from pathlib import Path
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from amplifier_foundation import Bundle

from amplifier_web.host import session as host
from amplifier_web.host.session import compose_configured_bundle
from amplifier_web.host.storage import SessionStore


@pytest.fixture
def mounted_host(tmp_path, monkeypatch):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    home = tmp_path / "app"
    monkeypatch.setenv("AMPLIFIER_WEB_HOME", str(home))
    monkeypatch.chdir(workspace)  # Also restore cwd after prepare_manager changes it.
    config = SimpleNamespace(workspace=workspace, home=home, registry_home=home,
        resolve_source=lambda value: value, registrations={}, active_bundle="anchors",
        app_bundles=[], settings={}, module_sources={}, config_home=None, settings_file=home/"settings.yaml",
        image_intent_sources=())
    monkeypatch.setattr(host, "load_config", lambda _, **kwargs: config)
    runtime = SimpleNamespace(session_id="native-root", observer=None)
    context = SimpleNamespace(messages=[])
    async def set_messages(messages):
        context.messages = copy.deepcopy(messages)
    async def get_messages():
        return copy.deepcopy(context.messages)
    context.set_messages, context.get_messages = set_messages, get_messages
    provider = SimpleNamespace(get_info=lambda: SimpleNamespace(id="fixture", defaults={"model": "offline"}))
    loop = SimpleNamespace(_select_provider=lambda _: provider, load_failures=[])
    capabilities = {}
    mounted_config = {}
    coordinator = SimpleNamespace(session_id=runtime.session_id, session_state={},
        get=lambda key: {"context": context, "orchestrator": loop,
        "providers": {"fixture": provider}, "tools": {}}.get(key), get_capability=capabilities.get,
        register_capability=lambda key, value: capabilities.update({key: value}),
        hooks=SimpleNamespace(register=Mock()), register_cleanup=Mock(), config=mounted_config)
    session = SimpleNamespace(session_id=runtime.session_id, coordinator=coordinator,
        config=mounted_config, cleanup=AsyncMock(), execute=AsyncMock())
    prepared = SimpleNamespace(mount_plan={"session": {"orchestrator": {"module": "loop-live"}}},
                               create_session=AsyncMock(return_value=session))
    loaded = Bundle(name="resume-fixture")
    loaded.to_mount_plan = lambda: copy.deepcopy(prepared.mount_plan)
    loaded.prepare = AsyncMock(return_value=prepared)
    registry = SimpleNamespace(list_registered=lambda: {}, find=lambda _: None, register=Mock(), save=Mock(),
                               load=AsyncMock(return_value=loaded))
    configurator = SimpleNamespace(apply_saved_settings=AsyncMock(), take_snapshot=Mock())
    import amplifier_foundation
    monkeypatch.setattr(amplifier_foundation, "BundleRegistry",
        lambda *, persist=True, read_persisted=True, **_: registry)
    monkeypatch.setattr(amplifier_foundation, "SessionConfigurator", lambda *_: configurator)
    monkeypatch.setitem(sys.modules, "amplifier_module_loop_live.runtime", SimpleNamespace(Runtime=lambda: runtime))
    monkeypatch.setitem(sys.modules, "amplifier_module_loop_live.job_store", SimpleNamespace(
        JobStore=lambda _: SimpleNamespace(rows=[], close=Mock())))
    monkeypatch.setitem(sys.modules, "amplifier_web.host.children", SimpleNamespace(
        install_children=AsyncMock(), StandaloneHostAdapter=lambda: object()))
    monkeypatch.setattr(host, "compose_configured_bundle", AsyncMock(return_value=loaded))
    monkeypatch.setattr(host, "is_snapshot", lambda _: False)
    monkeypatch.setattr(host, "materialize_bundle_providers", AsyncMock())
    monkeypatch.setattr(host, "apply_provider_environment", lambda _: None)
    store = SessionStore.for_app(home, workspace)
    checkpoint = tmp_path / "common.json"
    writes = []
    def write(messages, **kwargs):
        payload = {"messages": copy.deepcopy(messages), **kwargs}
        writes.append(payload)
        checkpoint.write_text(json.dumps(payload))
    held = SimpleNamespace(write=write, check=Mock(), read=Mock(return_value=None))
    async def prepare(snapshot=None, **kwargs):
        return await host.prepare_manager(workspace, runtime=runtime, resume=True,
            shared_handle=held, shared_snapshot=snapshot, **kwargs)
    return SimpleNamespace(prepare=prepare, store=store, held=held, checkpoint=checkpoint,
        writes=writes, runtime=runtime, session=session, prepared=prepared, registry=registry,
        context=context, capabilities=capabilities, home=home, config=config, loaded=loaded,
        configurator=configurator,
        path=store.directory(runtime.session_id) / "transcript.jsonl")


def snapshot(messages):
    return {"messages": copy.deepcopy(messages), "metadata": {}, "bundle": "anchors"}


@pytest.fixture
async def constructing_host(mounted_host):
    """Use real Core construction when exercising before_initialize policies."""
    from amplifier_core import AmplifierSession
    # Load the real media boundary regardless of the surrounding collection.
    from amplifier_foundation.session.media_host import SessionMediaBinding

    h = mounted_host
    loop = h.session.coordinator.get("orchestrator")
    provider = h.session.coordinator.get("providers")["fixture"]
    loop.execute = AsyncMock(side_effect=AssertionError("Initialization must not execute"))
    provider.complete = AsyncMock(side_effect=AssertionError("Initialization must not call a provider"))
    provider.parse_tool_calls = lambda response: []
    h.prepared.mount_plan = {
        "session": {"orchestrator": {"module": "loop-live"},
                    "context": {"module": "context-fixture"}},
        "providers": [{"module": "provider-fixture"}],
    }

    class Loader:
        async def load(self, module_id, config, **kwargs):
            async def mount(coordinator):
                point, module, name = {
                    "loop-live": ("orchestrator", loop, None),
                    "context-fixture": ("context", h.context, None),
                    "provider-fixture": ("providers", provider, "fixture"),
                }[module_id]
                await coordinator.mount(point, module, name=name)
            return mount

        def get_on_session_ready_queue(self):
            return []

        def clear_on_session_ready_queue(self):
            pass

    h.session = AmplifierSession(copy.deepcopy(h.prepared.mount_plan),
                                session_id=h.runtime.session_id, is_resumed=True)
    h.session.coordinator.loader = Loader()
    h.cleanup = AsyncMock()
    h.session.coordinator.register_cleanup(h.cleanup)
    h.executed, h.provider_called = loop.execute, provider.complete
    h.media_binding_type = SessionMediaBinding
    try:
        yield h
    finally:
        await h.session.cleanup()


async def test_host_retains_agent_definitions_before_saved_settings_disable_them(mounted_host):
    h = mounted_host
    definition = {'instruction': 'Synthetic agent', 'metadata': {'values': ['original']}}
    expected = {'fixture': copy.deepcopy(definition)}
    h.session.config['agents'] = {'fixture': definition}
    assert h.session.coordinator.config is h.session.config
    settings = {'disabled': {'agents': ['fixture']}}
    h.config.settings['configurator'] = settings

    async def disable(saved):
        assert saved == settings
        assert h.capabilities['web.agent_definitions'] == expected
        h.session.coordinator.config['agents'].pop('fixture')
        definition['metadata']['values'].append('later mutation')

    h.configurator.apply_saved_settings.side_effect = disable
    await h.prepare()
    h.configurator.apply_saved_settings.assert_awaited_once_with(settings)
    assert h.session.config['agents'] == {}
    assert h.capabilities['web.agent_definitions'] == expected


async def test_checkpoints_persist_tools_without_republishing_unchanged_message_anchors(mounted_host):
    h = mounted_host
    h.runtime.generation = {'id': 'generation-one', 'input_ids': ['input-one']}
    h.runtime.emit = AsyncMock()
    rows = [
        {'role': 'user', 'content': 'Synthetic input',
         'metadata': {'amplifier_input': {'id': 'input-one'}}},
        {'role': 'assistant', 'content': 'Inspecting the local files.'},
    ]
    await h.prepare(snapshot(rows))
    checkpoint = h.capabilities['live.checkpoint']
    assert h.runtime.emit.await_count == 1
    first = h.runtime.emit.call_args.kwargs['messageAnchors']
    # Parallel tools and repeated native checkpoints do not add assistant
    # anchors, but their transcript results must still be saved exactly.
    for number in range(6):
        h.context.messages.append({'role': 'tool', 'tool_call_id': f'tool-{number}',
                                   'content': f'Synthetic result {number}'})
        await checkpoint()
        saved = [json.loads(line) for line in h.path.read_text().splitlines()]
        assert saved[-1]['content'] == f'Synthetic result {number}'
    assert h.runtime.emit.await_count == 1
    h.context.messages.append({'role': 'assistant', 'content': 'Inspection completed.'})
    await checkpoint()
    assert h.runtime.emit.await_count == 2
    assert len(h.runtime.emit.call_args.kwargs['messageAnchors']) == len(first) + 1
    # Generation identity is authority even when the transcript is unchanged.
    h.runtime.generation['id'] = 'generation-two'
    await checkpoint()
    assert h.runtime.emit.await_count == 3
    assert h.runtime.emit.call_args.kwargs['generation_id'] == 'generation-two'
    # Reopening the native history establishes a fresh notification, even when
    # this process's previous mount had published the same exact references.
    await h.prepare()
    assert h.runtime.emit.await_count == 4


async def test_discarded_checkpoint_history_stays_inside_synchronous_visit(mounted_host):
    h = mounted_host
    h.runtime.generation = {'id': 'generation-one', 'input_ids': ['input-one']}
    borrowing = False
    visits = []
    def visit(consumer):
        nonlocal borrowing
        borrowing = True
        visits.append(len(h.context.messages))
        try:
            assert consumer(h.context.messages) is None
        finally:
            borrowing = False
    h.capabilities['context.history.visit'] = visit
    h.context.get_messages = AsyncMock(wraps=h.context.get_messages)
    async def emit(*args, **kwargs):
        assert not borrowing  # No borrowed transcript survives a possible yield.
        assert all(set(row) == {'messageId', 'nativeIndex', 'generationId'}
                   for row in kwargs['messageAnchors'])
        await asyncio.sleep(0)
    h.runtime.emit = AsyncMock(side_effect=emit)
    rows = [
        {'role': 'user', 'content': 'Input', 'metadata': {'amplifier_input': {'id': 'input-one'}}},
        {'role': 'assistant', 'content': 'Response', 'metadata': {'nested': ['original']}},
    ]
    await h.prepare(snapshot(rows))
    h.context.get_messages.assert_not_awaited()
    assert visits == [2]
    before = h.path.read_bytes()
    h.context.messages[-1]['metadata']['nested'][0] = 'later edit'
    assert h.path.read_bytes() == before
    hook = next(call.args[1] for call in h.session.coordinator.hooks.register.call_args_list
                if call.kwargs.get('name') == 'unified-checkpoint-tool:post')
    await hook('tool:post', {'session_id': h.runtime.session_id})
    h.context.get_messages.assert_not_awaited()
    assert visits == [2, 2]
    assert json.loads(h.path.read_text().splitlines()[-1])['metadata']['nested'] == ['later edit']

    # Request preservation discards the checkpoint result too, but must still
    # persist nested edits and publish changed anchors after releasing the borrow.
    before = h.path.read_bytes()
    h.context.messages[-1]['metadata']['nested'][0] = 'preserved edit'
    h.runtime.generation['id'] = 'generation-two'
    assert h.path.read_bytes() == before
    references = await h.capabilities['context.preserve_evidence'](copy.deepcopy(h.context.messages))
    assert references == []  # These ordinary messages need no large-output references.
    h.context.get_messages.assert_not_awaited()
    assert visits == [2, 2, 2]
    assert json.loads(h.path.read_text().splitlines()[-1])['metadata']['nested'] == ['preserved edit']
    assert h.runtime.emit.call_args.kwargs['generation_id'] == 'generation-two'

    returned = await h.capabilities['live.checkpoint']()
    h.context.get_messages.assert_awaited_once()
    assert visits == [2, 2, 2]  # Ordinary/full-result callers still get detached rows.
    returned[-1]['metadata']['nested'][0] = 'caller edit'
    assert h.context.messages[-1]['metadata']['nested'] == ['preserved edit']


@pytest.mark.parametrize('fault', ['async-visitor', 'async-result', 'no-visit'])
async def test_invalid_history_visitor_never_retries_through_a_snapshot(mounted_host, fault):
    h = mounted_host
    await h.prepare(snapshot([{'role': 'user', 'content': 'preserved'}]))
    h.context.get_messages = AsyncMock(wraps=h.context.get_messages)
    before = h.path.read_bytes()
    entered = []
    async def later():
        entered.append('awaited')
    async def async_visit(consumer):
        entered.append('awaited')
        consumer(h.context.messages)
    def visit(consumer):
        if fault == 'async-result':
            consumer(h.context.messages)
            return later()
    h.capabilities['context.history.visit'] = async_visit if fault == 'async-visitor' else visit
    with pytest.raises(RuntimeError, match='synchronous|did not provide'):
        await h.capabilities['live.checkpoint'](capture_messages=False)
    assert entered == []
    assert h.path.read_bytes() == before
    h.context.get_messages.assert_not_awaited()


@pytest.mark.parametrize('visit_history', [False, True])
async def test_checkpoint_hook_timing_retains_recovery_writer_guard(mounted_host, monkeypatch, visit_history):
    from amplifier_web import performance_diagnostics
    h = mounted_host
    writer = Mock()
    emit = Mock()
    h.runtime.generation = {'id': 'timed-generation'}
    monkeypatch.setattr(performance_diagnostics, 'TIMING_ENABLED', True)
    h.capabilities['web.performance.emit'] = emit
    if visit_history:
        h.capabilities['context.history.visit'] = lambda consumer: consumer(h.context.messages)
    await h.prepare(write_guard=writer)
    adapter = h.capabilities['web.continuity.recovery']
    writer.reset_mock()
    h.held.check.reset_mock()
    adapter._check_writer()
    writer.assert_called_once_with()
    h.held.check.assert_called_once_with()
    hook = next(call.args[1] for call in h.session.coordinator.hooks.register.call_args_list
                if call.args[0] == 'tool:post'
                and call.kwargs.get('name') == 'unified-checkpoint-tool:post')
    h.context.messages.append({'role': 'tool', 'tool_call_id': 'timed-tool',
                               'content': 'Completed once; preserve this result.'})
    await hook('tool:post', {'session_id': h.runtime.session_id, 'tool_call_id': 'timed-tool'})
    emit.assert_called_once()
    assert 'Completed once; preserve this result.' in h.path.read_text()
    saved = h.path.read_bytes()
    writer.side_effect = RuntimeError('Writer released')
    with pytest.raises(RuntimeError, match='Writer released'):
        adapter._check_writer()
    assert h.path.read_bytes() == saved


@pytest.mark.parametrize('failure', [RuntimeError('pipe failed'), asyncio.CancelledError()])
@pytest.mark.parametrize('capture_messages', [True, False])
async def test_failed_anchor_notification_is_retried_on_next_checkpoint(mounted_host, failure, capture_messages):
    h = mounted_host
    h.capabilities['context.history.visit'] = lambda consumer: consumer(h.context.messages)
    await h.prepare()
    h.runtime.generation = {'id': 'generation-one', 'input_ids': ['input-one']}
    async def emit(*args, **kwargs):
        if h.runtime.emit.await_count == 1:
            raise failure
    h.runtime.emit = AsyncMock(side_effect=emit)
    h.context.messages = [
        {'role': 'user', 'content': 'Synthetic input',
         'metadata': {'amplifier_input': {'id': 'input-one'}}},
        {'role': 'assistant', 'content': 'Saved response.'},
    ]
    checkpoint = h.capabilities['live.checkpoint']
    with pytest.raises(type(failure)):
        await checkpoint(capture_messages=capture_messages)
    assert 'Saved response.' in h.path.read_text()
    await checkpoint(capture_messages=capture_messages)
    assert h.runtime.emit.await_count == 2
    await checkpoint(capture_messages=capture_messages)
    assert h.runtime.emit.await_count == 2


@pytest.mark.parametrize('connected', [False, True])
async def test_root_preparation_advertises_only_existing_human_transport(mounted_host, connected):
    ask = AsyncMock() if connected else None
    h = mounted_host
    await h.prepare(ask=ask)
    assert h.capabilities['approval.interactive'] is connected
    adapter = h.prepared.create_session.call_args.kwargs['approval_system']
    assert adapter.interactive is connected
    if connected:
        ask.assert_not_called()


@pytest.mark.parametrize('frozen', [False, True])
async def test_host_binds_instruction_paths_after_overrides_except_frozen_snapshots(mounted_host, monkeypatch, frozen):
    h = mounted_host
    observed = []
    class Root(Bundle):
        def __init__(self):
            super().__init__(name='instruction-fixture', instruction='Original root.')
        def to_mount_plan(self):
            return {**copy.deepcopy(h.prepared.mount_plan), 'instruction': self.instruction}
        async def prepare(self, **kwargs):
            observed.append((self.instruction, dict(getattr(self, 'context', {}))))
            return h.prepared
    root = Root()
    h.registry.load.return_value = root
    host.compose_configured_bundle.return_value = root
    monkeypatch.setattr(host, 'is_snapshot', lambda _: frozen)
    from amplifier_web.runtime_controls import override_path
    path = override_path(h.runtime.session_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({'session': {**h.prepared.mount_plan['session'], 'context': {'module': 'context-simple'}},
                               'providers': [{'module': 'provider-fixture'}],
                               'instruction': 'Edited root.'}))
    monkeypatch.setattr(host, '_apply_host_policy', lambda bundle, *args, **kwargs: bundle)
    await h.prepare()
    assert len(observed) == 1
    assert observed[0][0] == 'Edited root.'
    if frozen:
        assert observed[0][1] == {}
    else:
        assert list(observed[0][1].values()) == [
            h.config.settings_file.parent / 'AGENTS.md',
            h.config.workspace / '.amplifier/AGENTS.md',
            h.config.workspace / 'AGENTS.md',
        ]
    # The source object is not given the host's context paths.
    assert root.instruction == 'Edited root.'
    assert root.context == {}


async def test_prepared_new_chat_selection_reaches_public_controls_and_first_request(mounted_host):
    from amplifier_web.runtime_controls import RuntimeControls
    h = mounted_host
    coordinator = h.session.coordinator
    coordinator.session_state = {}
    loop = coordinator.get('orchestrator')
    provider = coordinator.get('providers')['fixture']
    class Info(SimpleNamespace):
        def model_copy(self, *, update):
            return Info(**{**vars(self), **update})
    provider.get_info = lambda: Info(id='fixture', defaults={'model': 'bundle-model', 'reasoning_effort': 'high'})
    provider.complete = AsyncMock(return_value='done')
    loop._select_provider = lambda mounted: getattr(loop, 'root_provider', None) or provider
    selection = {'instance': 'fixture', 'model': 'selected-model', 'effort': 'xhigh'}
    session, runtime, report = await h.prepare(selection=selection)
    session.session_id = runtime.session_id
    coordinator.get_capability('web.configurator').snapshot = lambda: {}
    controls = RuntimeControls(session, runtime)
    await controls.restore()
    controls.persist()
    current = await controls.perform('configuration.providers')
    assert current['selection'] == current['effective'] == report['selection'] == selection
    assert current['pinned']
    request = Info(model=None, reasoning_effort=None)
    await loop.root_provider.complete(request)
    actual = provider.complete.call_args
    assert actual.args[0].model == 'selected-model' and actual.args[0].reasoning_effort == 'xhigh'
    assert actual.kwargs == {'model': 'selected-model', 'reasoning_effort': 'xhigh'}
    assert request.model is None and request.reasoning_effort is None
    assert provider.get_info().defaults == {'model': 'bundle-model', 'reasoning_effort': 'high'}
    await controls.close()


async def test_module_preparation_uses_active_registry_cache_not_shared_history_home(mounted_host):
    h = mounted_host
    h.config.registry_home = h.home / "updates/releases/validated/foundation"
    shared = os.environ["AMPLIFIER_HOME"]
    await h.prepare()
    assert h.loaded.prepare.call_args.kwargs["cache_dir"] == h.config.registry_home / "cache"
    assert os.environ["AMPLIFIER_HOME"] == shared


async def test_app_recording_policy_reaches_root_preparation_and_installs_redaction(mounted_host):
    h = mounted_host
    path = h.home / 'diagnostics' / 'config.json'
    path.parent.mkdir(parents=True)
    path.write_text('{"providerRequests":true}')
    h.prepared.mount_plan['providers'] = [{'module':'provider-openai'}]
    h.prepared.mount_plan['agents'] = {'private': {'providers':[
        {'module':'provider-anthropic','config':{'raw':False}}]}}
    class Root:
        hooks = []
        def to_mount_plan(self):
            return copy.deepcopy({**h.prepared.mount_plan,
                'providers': getattr(self, 'providers', h.prepared.mount_plan['providers']),
                'agents': getattr(self, 'agents', h.prepared.mount_plan['agents'])})
        async def prepare(self, **kwargs):
            assert self.providers[0]['config']['raw'] is True
            assert self.agents['private']['providers'][0]['config']['raw'] is False
            return h.prepared
    h.registry.load.return_value = Root()
    host.compose_configured_bundle.return_value = h.registry.load.return_value
    await h.prepare()
    assert h.capabilities['web.provider_request_redaction'] is True
    registrations = h.session.coordinator.hooks.register.call_args_list
    assert any(call.args[0] == 'llm:request' and call.kwargs.get('priority') == -100 for call in registrations)


async def test_missing_saved_connection_publishes_choices_without_changing_history(mounted_host):
    from amplifier_web.host.model_selection import ProviderSelectionError
    from amplifier_web.provider_recovery import catalog
    h = mounted_host
    messages = [{'role': 'user', 'content': 'Already accepted work'}]
    h.store.save('native-root', messages, {'bundle': 'anchors'})
    before = h.path.read_bytes()
    wanted = {'instance': 'deleted', 'model': 'saved-model', 'effort': 'high'}
    with pytest.raises(ProviderSelectionError):
        await h.prepare(selection=wanted)
    result = catalog(h.home, {'id': 'native-root', 'workspace': str(h.config.workspace),
                             'status': 'error', 'failure': {'category': 'provider_selection'}})
    assert result['selection'] == wanted
    assert [row['id'] for row in result['providers']] == ['fixture']
    assert h.path.read_bytes() == before
    h.session.execute.assert_not_called()
    h.session.cleanup.assert_awaited_once()


@pytest.mark.parametrize("failure", [RuntimeError, asyncio.CancelledError])
async def test_initialization_failure_keeps_cleanup_ownership_before_session_returns(constructing_host, failure):
    h = constructing_host
    h.store.save("native-root", [{"role": "user", "content": "Retained work"}], {"bundle": "anchors"})
    before = h.path.read_bytes()
    async def create(**kwargs):
        await kwargs["before_initialize"](h.session)
        binding = h.session.coordinator.get_capability("web.media.construction")
        assert isinstance(binding, h.media_binding_type)
        assert not h.session.initialized
        raise failure("Later account failed during initialization")
    h.prepared.create_session.side_effect = create
    with pytest.raises(failure, match="Later account failed during initialization"):
        await h.prepare()
    h.cleanup.assert_awaited_once()
    h.executed.assert_not_called()
    h.provider_called.assert_not_called()
    assert h.path.read_bytes() == before


async def test_root_routing_observes_isolated_decision_accounts_before_mount(constructing_host, monkeypatch):
    from amplifier_web import decision_accounts, provider_isolation
    from amplifier_web.host import model_selection

    h = constructing_host
    phases = []
    async def isolate(session):
        assert session is h.session
        binding = session.coordinator.get_capability("web.media.construction")
        assert isinstance(binding, h.media_binding_type)
        assert not session.initialized and session.coordinator.get("orchestrator") is None
        phases.append("isolated")
    async def accounts_ready(session):
        assert session is h.session and phases == ["isolated"]
        phases.append("accounts")
    async def route(session, *, automatic):
        assert session is h.session and automatic is True
        assert phases == ["isolated", "accounts"]
        phases.append("routed")
    adapter = SimpleNamespace(plan=h.prepared.mount_plan, aliases={}, records=["account"], failures=[],
                              before_initialize=accounts_ready, require_complete=Mock())
    monkeypatch.setattr(decision_accounts, "DecisionAccounts", lambda *args: adapter)
    monkeypatch.setattr(provider_isolation.ProviderIsolation, "before_initialize", lambda self, session: isolate(session))
    monkeypatch.setattr(model_selection, "prepare_default_routing", route)
    h.loaded.hooks = [{"module": "hooks-routing"}]
    h.loaded._host_automatic_routing = True
    async def create(**kwargs):
        await kwargs["before_initialize"](h.session)
        assert phases == ["isolated", "accounts", "routed"]
        adapter.require_complete.assert_not_called()
        await h.session.initialize()
        return h.session
    h.prepared.create_session.side_effect = create

    await h.prepare()
    adapter.require_complete.assert_called_once_with()
    assert h.session.initialized
    h.executed.assert_not_called()
    h.provider_called.assert_not_called()


@pytest.mark.parametrize("failure", ["refusal", "import"])
async def test_optional_media_refusal_is_reported_without_failing_session_start(constructing_host, monkeypatch, failure):
    from amplifier_foundation.session.media import MediaRefusal

    h = constructing_host

    def unavailable(*args, **kwargs):
        if failure == "import":
            raise ImportError("Retained worker lacks compatible media")
        raise MediaRefusal("Unsupported filesystem")

    monkeypatch.setattr(SessionStore, "media", unavailable)

    async def create(**kwargs):
        await kwargs["before_initialize"](h.session)
        await h.session.initialize()
        return h.session

    h.prepared.create_session.side_effect = create
    _, _, report = await h.prepare()
    reason = "media-import-unavailable" if failure == "import" else "media-store-refused"
    assert report["tool_image_unavailable"] == reason
    assert h.session.initialized
    assert h.session.coordinator.get_capability("experimental.media.v1") is None
    assert h.session.coordinator.get("providers")
    h.executed.assert_not_called()
    h.provider_called.assert_not_called()


async def test_native_only_resume_keeps_complete_history_and_repairs_receipt_without_replay(mounted_host, monkeypatch):
    h = mounted_host
    rows = [{"role": "user", "content": "first"}, {"role": "assistant", "content": "answer"},
            {"role": "user", "content": "second"},
            {"role": "tool", "tool_call_id": "call-1", "content": json.dumps(
                {"status": "queued", "job_id": "job-1", "call_id": "call-1"})}]
    h.store.save("native-root", rows, {"bundle": "anchors"})
    original_load = SessionStore.load
    loads = []
    def load(store, identity, **kwargs):
        loads.append((identity, kwargs))
        return original_load(store, identity, **kwargs)
    monkeypatch.setattr(SessionStore, 'load', load)
    _, _, report = await h.prepare()
    assert loads == [('native-root', {'prepare_index': True})]
    assert h.context.messages[:3] == rows[:3]
    receipt = json.loads(h.context.messages[3]["content"])
    assert receipt["status"] == "interrupted" and receipt["effects"] == "not_rolled_back"
    assert h.writes == []
    h.held.check.assert_called()
    assert h.store.load("native-root")[0] == h.context.messages
    assert report["resumed"] and report["history_source"] == "native"
    assert h.prepared.create_session.call_args.kwargs["session_id"] == "native-root"
    h.session.execute.assert_not_called()


async def test_suspended_mount_keeps_exact_history_and_does_not_recover_paused_jobs(mounted_host, monkeypatch):
    h = mounted_host
    rows = [
        {'role': 'system', 'content': 'Exact native context'},
        {'role': 'user', 'content': 'Continue the original work'},
        {'role': 'assistant', 'content': '', 'tool_calls': [
            {'id': 'call', 'type': 'function', 'function': {'name': 'delegate', 'arguments': '{}'}}]},
        {'role': 'tool', 'tool_call_id': 'call', 'content': json.dumps(
            {'status': 'queued', 'job_id': 'job-1', 'call_id': 'call'})},
    ]
    h.store.save('native-root', rows, {'bundle': 'anchors'}, preserve_system=True)
    jobs = SimpleNamespace(rows=[{'job_id': 'job-1', 'status': 'paused'}], close=Mock(),
                           recover=Mock(side_effect=AssertionError('Paused jobs must not be relabeled interrupted')))
    monkeypatch.setitem(sys.modules, 'amplifier_module_loop_live.job_store', SimpleNamespace(JobStore=lambda _: jobs))
    _, _, report = await h.prepare(suspended_execution={'session_id': 'native-root', 'epoch': 'pause'})
    assert report['resumed'] and report['history_source'] == 'native'
    assert h.context.messages == rows
    assert h.store.load('native-root')[0] == rows
    assert not jobs.recover.called and not h.session.execute.called


async def test_resume_prepares_index_after_legacy_migration(mounted_host, monkeypatch):
    h = mounted_host
    private = SessionStore(h.home / 'sessions')
    directory = private.directory('native-root')
    directory.mkdir()
    rows = [{'role': 'user', 'content': 'Resume the legacy saved history'}]
    checkpoint = directory / 'checkpoint.json'
    checkpoint.write_text(json.dumps({'version': 1, 'messages': rows, 'metadata': {'bundle': 'anchors'}}))
    original_bytes = checkpoint.read_bytes()
    original_load = SessionStore.load
    loads = []
    def load(store, identity, **kwargs):
        loads.append((store.shared, kwargs))
        return original_load(store, identity, **kwargs)
    monkeypatch.setattr(SessionStore, 'load', load)
    _, _, report = await h.prepare()
    assert loads == [(True, {'prepare_index': True}), (False, {}), (True, {'prepare_index': True})]
    assert h.context.messages == rows and report['resumed']
    assert checkpoint.read_bytes() == original_bytes
    h.session.execute.assert_not_called()


async def test_native_history_wins_over_stale_checkpoint_and_repairs_receipts(mounted_host):
    h = mounted_host
    rows = [{"role": "user", "content": "native"}, {"role": "assistant", "content": "CLI answer"}]
    h.store.save("native-root", rows, {})
    await h.prepare(snapshot([{"role": "user", "content": "stale"}]))
    assert h.context.messages == rows
    assert h.writes == []
    assert h.store.load("native-root")[0] == rows
    h.session.execute.assert_not_called()


async def test_discovered_native_bundle_wins_over_current_app_default(mounted_host):
    h = mounted_host
    rows = [{"role": "user", "content": "native conversation"}]
    h.store.save("native-root", rows, {"bundle": "native-recorded-bundle"})
    await h.prepare(bundle="native-recorded-bundle")
    h.registry.load.assert_awaited_once_with("native-recorded-bundle")
    assert h.store.load("native-root")[1]["bundle"] == "native-recorded-bundle"
    assert h.context.messages == rows


async def test_native_history_does_not_even_read_corrupt_common_checkpoint(mounted_host):
    h = mounted_host
    newer = [{"role": "user", "content": "first"}, {"role": "assistant", "content": "CLI answer"}]
    h.store.save("native-root", newer, {"bundle": "anchors"})
    h.held.read.side_effect = ValueError("corrupt legacy checkpoint")
    await h.prepare()
    assert h.context.messages == newer and h.writes == []
    h.held.read.assert_not_called()


async def test_preparing_saved_chat_does_not_change_recency_until_actual_context_changes(mounted_host):
    from amplifier_web.native_history import NativeHistory
    h=mounted_host
    workspace=h.home.parent/'workspace'
    rows=[{'role':'user','content':'Saved question'},{'role':'assistant','content':'Saved answer'}]
    h.store.save('native-root',rows,{'working_dir':str(workspace),'bundle':'anchors','turn_count':1})
    os.utime(h.path,(100,100))
    index=NativeHistory(known_workspaces=[workspace])
    assert index.scan()['sessions'][0]['recentActivityAt']==100
    await h.prepare()
    assert h.path.stat().st_mtime==100
    assert index.scan()['sessions'][0]['recentActivityAt']==100
    # A real tool/model turn changes the context and must still update the
    # canonical transcript, its backup and its navigation activity time.
    h.context.messages.append({'role':'user','content':'A new question'})
    await h.capabilities['live.checkpoint']('in_progress')
    assert index.scan()['sessions'][0]['recentActivityAt']>100


@pytest.mark.parametrize("mutation", ["append", "delete", "replace", "symlink"])
@pytest.mark.parametrize('capture_messages', [True, False])
async def test_out_of_band_native_change_blocks_later_checkpoint(mounted_host, mutation, capture_messages):
    from amplifier_foundation.session.transcript_guard import NativeTranscriptConflict
    h = mounted_host
    h.capabilities['context.history.visit'] = lambda consumer: consumer(h.context.messages)
    rows = [{"role": "user", "content": "first"}]
    h.store.save("native-root", rows, {})
    await h.prepare(snapshot(rows))
    assert not h.checkpoint.exists()
    original_metadata = (h.path.parent / "metadata.json").read_bytes()
    if mutation == "append":
        with h.path.open("a") as stream:
            stream.write('{"role":"assistant","content":"from CLI"}\n')
    elif mutation == "replace":
        replacement = h.path.with_suffix(".replacement")
        replacement.write_bytes(h.path.read_bytes())
        replacement.replace(h.path)
    elif mutation == "delete":
        h.path.unlink()
    else:
        target = h.path.with_suffix(".outside")
        target.write_bytes(h.path.read_bytes())
        h.path.unlink()
        h.path.symlink_to(target)
    native_after = h.path.read_bytes() if h.path.exists() else None
    h.context.messages.append({"role": "assistant", "content": "stale in-memory answer"})
    with pytest.raises(NativeTranscriptConflict):
        await h.capabilities["live.checkpoint"]("completed", capture_messages=capture_messages)
    assert (h.path.read_bytes() if h.path.exists() else None) == native_after
    assert not h.checkpoint.exists()
    assert (h.path.parent / "metadata.json").read_bytes() == original_metadata
    assert h.writes == []


async def test_missing_native_projection_uses_common_checkpoint_without_private_migration(mounted_host):
    h = mounted_host
    private = SessionStore(h.home / "sessions")
    private.directory("native-root").mkdir()
    (private.directory("native-root") / "checkpoint.json").write_text(json.dumps({
        "version": 1, "messages": [{"role": "user", "content": "stale private copy"}], "metadata": {}}))
    old_private = (private.directory("native-root") / "checkpoint.json").read_bytes()
    rows = [{"role": "user", "content": "authoritative common checkpoint"}]
    await h.prepare(snapshot(rows))
    assert h.context.messages == rows and h.store.load("native-root")[0] == rows
    assert (private.directory("native-root") / "checkpoint.json").read_bytes() == old_private


async def test_corrupt_native_transcript_never_becomes_empty_history(mounted_host):
    h = mounted_host
    h.path.parent.mkdir(parents=True)
    h.path.write_text('{"role":"user"\n')
    original = h.path.read_bytes()
    with pytest.raises(ValueError):
        await h.prepare(snapshot([]))
    assert h.path.read_bytes() == original
    assert not h.writes
    h.registry.load.assert_not_called()


async def test_native_backup_recovery_preserves_provider_fields_without_replay(mounted_host):
    h = mounted_host
    rows = [{"role": "user", "content": "first"}, {"role": "assistant", "content": [],
             "provider_state": {"encrypted_reasoning": "opaque-fixture", "namespace": "tools"}}]
    h.store.save("native-root", rows, {"bundle": "recorded-bundle", "unknown": {"keep": True}})
    h.path.with_name('transcript.jsonl.backup').write_bytes(h.path.read_bytes())
    h.path.write_text('{partial')
    await h.prepare(snapshot([]))
    assert h.context.messages == rows
    assert h.store.load('native-root')[1]['unknown'] == {'keep': True}
    h.registry.load.assert_awaited_once_with('recorded-bundle')
    assert h.writes == []


async def test_manual_rename_during_active_turn_survives_next_native_save(mounted_host):
    from amplifier_web.naming import persist
    h = mounted_host
    h.store.save('native-root', [{'role': 'user', 'content': 'fixture'}], {'bundle': 'anchors'})
    await h.prepare()
    persist(h.home, {'id': 'native-root', 'workspace': str(h.home.parent / 'workspace'),
                     'title': 'Manual name during work', 'titleSource': 'manual'}, shared_rename=True)
    await h.capabilities['live.checkpoint']('completed')
    assert h.store.load('native-root')[1]['name'] == 'Manual name during work'
    assert h.store.load('native-root')[1]['name_source'] == 'manual'
    assert h.writes == []


async def test_execution_checkout_keeps_native_history_home(mounted_host, tmp_path):
    h = mounted_host
    checkout = tmp_path / 'execution-checkout'; checkout.mkdir()
    messages = [{'role': 'user', 'content': 'Retain my saved source'}, {'role': 'assistant', 'content': 'Original evidence'}]
    h.store.save('native-root', messages, {'bundle': 'anchors'})
    original = h.path.read_bytes()
    _, _, report = await h.prepare(execution_workspace=checkout)
    assert h.prepared.create_session.call_args.kwargs['session_cwd'] == checkout
    assert Path.cwd() == checkout
    assert h.path.read_bytes() == original
    assert h.context.messages == messages
    assert report['execution_workspace'] == str(checkout)
    assert report['workspace'] != str(checkout)
    assert h.capabilities['web.history_workspace'] == report['workspace']
    h.session.execute.assert_not_called()


@pytest.mark.parametrize('route', ['direct', 'resolved', 'override'])
async def test_execution_write_policy_follows_checkout_on_all_prepare_routes(mounted_host, tmp_path, monkeypatch, route):
    h = mounted_host
    checkout = tmp_path / 'execution-checkout'; checkout.mkdir()
    h.config.providers = []
    h.config.settings = {'overrides': {'tool-filesystem': {'config': {'denied_write_paths': ['private']}}}}
    h.loaded.providers = [{'module': 'provider-fixture'}]
    h.loaded.tools = [{'module': 'tool-filesystem'}]
    h.loaded.hooks = [{'module': 'hook-context-intelligence'}]
    h.loaded.agents = {}
    h.loaded.session = {'orchestrator': {'module': 'loop-live'}, 'context': {'module': 'context-simple'}}
    h.loaded.to_mount_plan = lambda: copy.deepcopy({key: getattr(h.loaded, key)
        for key in ('providers', 'tools', 'hooks', 'agents', 'session')})
    monkeypatch.setattr(host, 'compose_configured_bundle', compose_configured_bundle)
    kwargs = {}
    if route == 'resolved':
        root = await host.load_root_bundle(h.config, 'anchors', execution_workspace=checkout)
        kwargs['resolved_root'] = host.ResolvedRoot(h.config, 'anchors', root, execution_workspace=checkout)
        h.registry.load.reset_mock()
    if route == 'override':
        from amplifier_web.runtime_controls import override_path
        path = override_path(h.runtime.session_id)
        path.parent.mkdir(parents=True, exist_ok=True)
        edited = h.loaded.to_mount_plan()
        edited['tools'][0]['config'] = {'denied_write_paths': ['edited-private']}
        path.write_text(json.dumps(edited))
    messages = [{'role': 'user', 'content': 'Preserve original history'}]
    h.store.save('native-root', messages, {'bundle': 'anchors'})
    original = h.path.read_bytes()
    _, _, report = await h.prepare(execution_workspace=checkout, **kwargs)
    policy = h.loaded.tools[0]['config']
    assert policy['allowed_write_paths'] == [str(checkout)]
    assert str(checkout / 'private') in policy['denied_write_paths']
    if route == 'override':
        assert str(checkout / 'edited-private') in policy['denied_write_paths']
    if route == 'resolved':
        h.registry.load.assert_not_called()
    assert report['workspace'] == str(h.config.workspace) != str(checkout)
    assert report['execution_workspace'] == str(checkout)
    assert h.path.read_bytes() == original
    h.session.execute.assert_not_called()


@pytest.mark.parametrize('route', ['dependencies', 'manager', 'saved'])
@pytest.mark.parametrize('local_source', [False, True])
async def test_saved_module_sources_survive_preparation_and_mount(mounted_host, tmp_path, monkeypatch, route, local_source):
    from amplifier_web.host.components import HostComponents, declarations
    from amplifier_web.runtime_controls import override_path
    h = mounted_host
    old = 'git+https://github.com/example/tools@main#subdirectory=tool'
    chosen = str(tmp_path / 'repair') if local_source else old.replace('@main', '@reviewed')
    child = old.replace('@main', '@child-pin')
    h.config.providers = []
    h.config.module_sources = {'tool-fixture': old.replace('@main', '@global-default')}
    h.loaded.providers = [{'module': 'provider-fixture'}]
    h.loaded.tools = [{'module': 'tool-fixture', 'source': old}]
    h.loaded.hooks = [{'module': 'hooks-session-naming', 'source': old}]
    h.loaded.agents = {}
    h.loaded.session = {'orchestrator': {'module': 'loop-live'}, 'context': {'module': 'context-simple'}}
    h.loaded.to_mount_plan = lambda: copy.deepcopy({key: getattr(h.loaded, key)
        for key in ('providers', 'tools', 'hooks', 'agents', 'session')})
    # Composition has already chosen defaults. The saved conversation then
    # chooses a different source, including a distinct instance in its child.
    h.loaded._host_components = HostComponents({'tool-fixture': old})
    edited = h.loaded.to_mount_plan()
    edited['tools'][0]['source'] = chosen
    edited['agents'] = {'child': {'tools': [{'module': 'tool-fixture', 'source': child}]}}
    monkeypatch.setattr(host, 'installed_loop_source', lambda: '/installed/loop-live')
    monkeypatch.setattr(host, 'installed_naming_source', lambda: '/installed/session-naming')
    captured = {}
    async def prepare_bundle(**kwargs):
        captured['plan'] = h.loaded.to_mount_plan()
        captured['sources'] = [(row['module'], kwargs['source_resolver'](row['module'], row.get('source')))
                               for row in declarations(captured['plan'])]
        h.prepared.mount_plan = copy.deepcopy(captured['plan'])
        return h.prepared
    h.loaded.prepare.side_effect = prepare_bundle
    messages = [{'role': 'user', 'content': 'Do not replay completed work'}]
    h.store.save('native-root', messages, {'bundle': 'anchors'})
    original = h.path.read_bytes()
    if route == 'dependencies':
        await host.prepare_dependencies(h.config.workspace, runtime_plan=edited)
        h.prepared.create_session.assert_not_awaited()
    elif route == 'manager':
        await h.prepare(runtime_plan=edited)
    else:
        path = override_path(h.runtime.session_id)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(edited))
        await h.prepare()
    assert captured['plan']['tools'][0]['source'] == chosen
    assert captured['plan']['agents']['child']['tools'][0]['source'] == child
    assert [value for module, value in captured['sources'] if module == 'tool-fixture'] == [chosen, child]
    assert ('loop-live', '/installed/loop-live') in captured['sources']
    assert ('hooks-session-naming', '/installed/session-naming') in captured['sources']
    assert h.path.read_bytes() == original
    h.session.execute.assert_not_called()


@pytest.fixture
def inherited_provider_plan(tmp_path):
    from amplifier_foundation import Bundle
    from amplifier_web.host.config import HostConfig
    from amplifier_web.provider_environment import HOST_CREDENTIAL
    row = {'module': 'provider-fixture', 'id': 'root', 'source': 'source-A',
           'config': {'api_key': 'synthetic-root-secret', 'default_model': 'offline'}}
    config = HostConfig(tmp_path, tmp_path, {'sources': {'modules': {'provider-fixture': 'source-B'}}}, tmp_path)
    bundle = Bundle(name='source-fixture', providers=[copy.deepcopy(row)], session={
        'orchestrator': {'module': 'loop-live'}, 'context': {'module': 'context-simple'}})
    edited = copy.deepcopy(bundle.to_mount_plan())
    edited['providers'][0].update(source='source-B', config={'api_key': HOST_CREDENTIAL, 'default_model': 'offline'})
    return bundle, edited, config


def test_inherited_source_credential_roundtrip_uses_current_same_instance_selection(inherited_provider_plan):
    bundle, edited, config = inherited_provider_plan
    before, saved = copy.deepcopy(bundle.to_mount_plan()), copy.deepcopy(edited)
    authorized = host._inherited_provider_authorization(bundle, edited, config)
    assert authorized['providers'][0]['source'] == 'source-B'
    assert bundle.to_mount_plan() == before and edited == saved
    loaded = host.apply_runtime_plan(bundle, edited, config, config.workspace)
    assert loaded.providers[0]['source'] == 'source-B'
    assert loaded.providers[0]['config']['api_key'] == 'synthetic-root-secret'
    assert loaded._host_provider_credentials_bound is True
    assert loaded._host_components.resolved_plan is True
    assert host.module_source(config, False, 'provider-fixture', 'source-B', loaded._host_components) == 'source-B'
    assert edited == saved


def test_exact_instance_and_child_source_precede_ambient_module_choice(inherited_provider_plan):
    from amplifier_web.provider_environment import HOST_CREDENTIAL
    bundle, edited, config = inherited_provider_plan
    bundle.providers[0]['source'] = edited['providers'][0]['source'] = 'source-C'
    child = {'module': 'provider-fixture', 'instance_id': 'child-account', 'source': 'source-child',
             'config': {'api_key': 'synthetic-child-secret'}}
    second = {**copy.deepcopy(child), 'instance_id': 'second-root', 'source': 'source-second'}
    bundle.providers.append(second)
    bundle.agents = {'child': {'providers': [child]}}
    edited['providers'].append({**copy.deepcopy(second), 'config': {'api_key': HOST_CREDENTIAL}})
    edited['agents'] = {'child': {'providers': [{**copy.deepcopy(child), 'config': {'api_key': HOST_CREDENTIAL}}]}}
    original = copy.deepcopy(bundle.to_mount_plan())
    authorized = host._inherited_provider_authorization(bundle, edited, config)
    assert authorized == original
    loaded = host.apply_runtime_plan(bundle, edited, config, config.workspace)
    assert [row['source'] for row in loaded.providers] == ['source-C', 'source-second']
    assert loaded.agents['child']['providers'][0] == child
    assert loaded.providers[0]['config']['api_key'] == 'synthetic-root-secret'
    assert loaded.providers[1]['config']['api_key'] == 'synthetic-child-secret'


@pytest.mark.parametrize('depth', [1, 2], ids=['child', 'nested-child'])
def test_root_source_normalization_does_not_authorize_mismatched_child(inherited_provider_plan, depth):
    from amplifier_web.provider_environment import HOST_CREDENTIAL
    bundle, edited, config = inherited_provider_plan
    child = {'module': 'provider-fixture', 'instance_id': 'child-account', 'source': 'source-A',
             'config': {'api_key': 'synthetic-child-secret'}}
    authorized_child = {'providers': [child]}
    inherited_child = {'providers': [{**copy.deepcopy(child), 'source': 'source-B',
                                    'config': {'api_key': HOST_CREDENTIAL}}]}
    for _ in range(depth):
        authorized_child = {'agents': {'child': authorized_child}}
        inherited_child = {'agents': {'child': inherited_child}}
    bundle.agents = authorized_child['agents']
    edited['agents'] = inherited_child['agents']
    before, saved = copy.deepcopy(bundle.to_mount_plan()), copy.deepcopy(edited)
    # Root A -> B is the approved normalization; the same ambient B must not
    # authorize a mismatched child, even at the same child/module/instance.
    with pytest.raises(ValueError, match='provider instance/source'):
        host.apply_runtime_plan(bundle, edited, config, config.workspace)
    assert bundle.to_mount_plan() == before and edited == saved
    authorized = host._inherited_provider_authorization(bundle, edited, config)
    assert authorized['providers'][0]['source'] == 'source-B'
    assert authorized['agents'] == before['agents']


@pytest.mark.parametrize('fault', ['wrong-source', 'wrong-instance', 'wrong-module', 'duplicate',
                                 'disabled', 'missing-field', 'cross-scope', 'revoked',
                                 'snapshot', 'resolved-plan'])
def test_inherited_credential_normalization_never_borrows_foreign_authority(inherited_provider_plan, fault):
    from amplifier_web.host.components import HostComponents
    from amplifier_web.bundles import SNAPSHOT_VERSION
    bundle, edited, config = inherited_provider_plan
    if fault == 'wrong-source':
        edited['providers'][0]['source'] = 'source-D'
    elif fault == 'wrong-instance':
        edited['providers'][0]['id'] = 'foreign-account'
    elif fault == 'wrong-module':
        edited['providers'][0]['module'] = 'provider-foreign'
    elif fault == 'duplicate':
        other = copy.deepcopy(bundle.providers[0])
        other['source'] = 'source-other'
        bundle.providers.append(other)
    elif fault == 'disabled':
        bundle.providers[0]['enabled'] = False
    elif fault == 'missing-field':
        bundle.providers[0]['config'].pop('api_key')
    elif fault == 'cross-scope':
        bundle.agents = {'child': {'providers': bundle.providers}}
        bundle.providers = []
    elif fault == 'revoked':
        config.settings['sources']['modules']['provider-fixture'] = 'source-C'
    elif fault == 'snapshot':
        bundle.version = SNAPSHOT_VERSION
    else:
        bundle._host_components = HostComponents(resolved_plan=True)
    before, saved = copy.deepcopy(bundle.to_mount_plan()), copy.deepcopy(edited)
    with pytest.raises(ValueError, match='provider|credential'):
        host.apply_runtime_plan(bundle, edited, config, config.workspace)
    assert bundle.to_mount_plan() == before and edited == saved


def nested_checkpoint_scope(h):
    from amplifier_web.coordination_delivery import WORK_NESTED
    coordinator = h.session.coordinator
    coordinator.session_id = h.runtime.session_id
    parent = {'tool_call_id': 'parent'}
    source = {'session_id': h.runtime.session_id, 'run_id': 'run',
              'parent_tool_call_id': 'parent', 'tool_call_id': 'nested', 'tool_name': 'read'}
    data = {'session_id': h.runtime.session_id, 'dispatch_source': source,
            'parent_tool_call_id': 'parent', 'tool_call_id': 'nested', 'tool_name': 'read', 'tool_input': {}}
    lease = SimpleNamespace(closed=False, scope=SimpleNamespace(active=True,
        run=SimpleNamespace(active=True, coordinator=coordinator, identity='run')))
    token = WORK_NESTED.set({'active': True, 'verified': True, 'lease': lease,
        'parent': parent, 'callId': 'nested', 'name': 'read', 'arguments': {}})
    return token, data, lease


async def test_nested_checkpoint_avoids_full_history_work_and_retains_all_guards(mounted_host, monkeypatch):
    from amplifier_web.coordination_delivery import WORK_NESTED
    h = mounted_host
    writer, controls = Mock(), Mock()
    rows = [{'role': 'user', 'content': f'historical-{n}'} for n in range(36_000)]
    await h.prepare(snapshot(rows), write_guard=writer)
    h.capabilities['web.controls.persist'] = controls
    h.context.get_messages = AsyncMock(wraps=h.context.get_messages)
    store_save = Mock(wraps=SessionStore.save)
    monkeypatch.setattr(SessionStore, 'save', lambda *a, **k: store_save(*a, **k))
    continuity = h.capabilities['web.continuity.recovery']
    continuity.save = Mock(wraps=continuity.save)
    writer.reset_mock(); h.held.check.reset_mock()
    hook = next(call.args[1] for call in h.session.coordinator.hooks.register.call_args_list
                if call.kwargs.get('name') == 'unified-checkpoint-tool:post')
    token, data, lease = nested_checkpoint_scope(h)
    try:
        for _ in range(7):
            await hook('tool:post', data)
        h.context.get_messages.assert_not_awaited()
        store_save.assert_not_called()
        continuity.save.assert_not_called()
        assert writer.call_count == controls.call_count == h.held.check.call_count == 7
        # Mutations during the batch must reach the existing enclosing save.
        h.context.messages[-1]['content'] = 'changed within nested transaction'
        await hook('tool:post', {'session_id': h.runtime.session_id, 'tool_call_id': 'parent'})
        assert 'changed within nested transaction' in h.path.read_text()
        assert store_save.call_count == continuity.save.call_count == 1
        writer.side_effect = RuntimeError('Writer released')
        with pytest.raises(RuntimeError, match='Writer released'):
            await hook('tool:post', data)
        writer.side_effect = None
        h.held.check.side_effect = RuntimeError('Native owner changed')
        with pytest.raises(RuntimeError, match='Native owner changed'):
            await hook('tool:post', data)
    finally:
        WORK_NESTED.reset(token)


@pytest.mark.parametrize('fault', ['absent_scope', 'closed_lease', 'inactive_run', 'wrong_coordinator',
    'wrong_parent', 'wrong_call', 'changed_arguments', 'malformed_source', 'unverified', 'inactive_scope', 'inactive_lease', 'compaction', 'complete'])
async def test_untrusted_or_non_tool_boundary_still_saves_full_transcript(mounted_host, fault):
    from amplifier_web.coordination_delivery import WORK_NESTED
    h = mounted_host
    await h.prepare()
    hook = next(call.args[1] for call in h.session.coordinator.hooks.register.call_args_list
                if call.kwargs.get('name') == 'unified-checkpoint-tool:post')
    token, data, lease = nested_checkpoint_scope(h)
    event = 'tool:post'
    if fault == 'absent_scope': WORK_NESTED.set(None)
    elif fault == 'closed_lease': lease.closed = True
    elif fault == 'inactive_run': lease.scope.run.active = False
    elif fault == 'wrong_coordinator': lease.scope.run.coordinator = object()
    elif fault == 'wrong_parent': data['parent_tool_call_id'] = 'other'
    elif fault == 'wrong_call': data['tool_call_id'] = 'other'
    elif fault == 'changed_arguments': data['tool_input'] = {'changed': True}
    elif fault == 'malformed_source': data['dispatch_source'] = 'untrusted'
    elif fault == 'unverified': WORK_NESTED.get()['verified'] = False
    elif fault == 'inactive_scope': WORK_NESTED.get()['active'] = False
    elif fault == 'inactive_lease': lease.scope.active = False
    elif fault == 'compaction': event = 'context:compaction_finished'
    elif fault == 'complete': event = 'orchestrator:complete'
    h.context.messages.append({'role': 'tool', 'content': fault})
    try:
        await hook(event, data)
        assert fault in h.path.read_text()
    finally:
        WORK_NESTED.reset(token)


async def test_nested_checkpoint_still_rejects_changed_native_transcript(mounted_host):
    from amplifier_web.coordination_delivery import WORK_NESTED
    h = mounted_host
    await h.prepare()
    hook = next(call.args[1] for call in h.session.coordinator.hooks.register.call_args_list
                if call.kwargs.get('name') == 'unified-checkpoint-tool:post')
    token, data, _ = nested_checkpoint_scope(h)
    h.path.write_text(h.path.read_text() + '{"role":"user","content":"other writer"}\n')
    before = h.path.read_bytes()
    try:
        with pytest.raises(Exception, match='changed|ownership|writer'):
            await hook('tool:post', data)
        assert h.path.read_bytes() == before
    finally:
        WORK_NESTED.reset(token)
