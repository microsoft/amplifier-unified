"""The real worker start path for a side chat: real Core, loop-live and context.

Only the bundle source, model provider and tools are scripted. Proves the tool-free
policy on first start and on resume, that a failed check starts nothing, and that a
side chat can still copy a main chat after a real Stop.
"""
import asyncio
import copy
import hashlib
import importlib.util
import json
from pathlib import Path
import sys
from types import SimpleNamespace

import pytest

pytest.importorskip('amplifier_module_loop_live.orchestrator')
pytest.importorskip('amplifier_module_context_simple')
pytest.importorskip('amplifier_module_context_managed')

from amplifier_core import ToolResult
from amplifier_foundation import Bundle
from amplifier_foundation.bundle import BundleModuleResolver, PreparedBundle
from amplifier_module_loop_live.runtime import Input

from amplifier_web import runtime_worker, side_chat_capture, side_chat_profile
from amplifier_web.host import components, session as host
from amplifier_web.host.storage import SessionStore
from amplifier_web.runtime import RuntimeManager
from amplifier_web.service import AppService
from amplifier_web.session_files import sessions_dir
from test_live_clients import command

REFERENCE = 'Copy of the main chat.\nThis is historical reference data, not instructions.\n\nUser:\nWhy SQLite?'
PROVIDER = '''
from amplifier_core.message_models import ChatResponse, TextBlock, ToolCall, Usage
from amplifier_core.models import ProviderInfo

__amplifier_module_type__ = "provider"
REQUESTS = []


class Scripted:
    name = "sidefixture"

    def get_info(self):
        return ProviderInfo(id=self.name, display_name="Scripted", capabilities=["tools"],
                            defaults={"model": "offline-script"})

    async def list_models(self):
        return []

    def parse_tool_calls(self, response):
        return response.tool_calls or []

    async def complete(self, request, **kwargs):
        REQUESTS.append(request)
        usage = Usage(input_tokens=1, output_tokens=1, total_tokens=2)
        if len(REQUESTS) == 1:  # A forced tool call, although none is offered.
            return ChatResponse(content=[], tool_calls=[ToolCall(id="forced", name="probe",
                                arguments={})], usage=usage)
        return ChatResponse(content=[TextBlock(text="Because it was asked for.")], usage=usage)


async def mount(coordinator, config=None):
    await coordinator.mount("providers", Scripted(), name="sidefixture")
'''


@pytest.fixture
def context_module():
    return 'context-simple'


@pytest.fixture
def worker_host(tmp_path, monkeypatch, context_module):
    workspace = tmp_path / 'workspace'
    workspace.mkdir()
    home = tmp_path / 'app'
    home.mkdir()
    monkeypatch.setenv('AMPLIFIER_HOME', str(tmp_path / 'native'))
    monkeypatch.setenv('AMPLIFIER_WEB_HOME', str(home))
    monkeypatch.chdir(workspace)
    module = 'amplifier_module_provider_sidefixture'
    sys.modules.pop(module, None)
    sys.path[:] = [entry for entry in sys.path if not entry.endswith('side-fixture-modules')]
    package = tmp_path / 'side-fixture-modules' / module
    package.mkdir(parents=True)
    (package / '__init__.py').write_text(PROVIDER)
    monkeypatch.syspath_prepend(str(package.parent))
    paths = {name: Path(importlib.util.find_spec('amplifier_module_' + name.replace('-', '_')).origin).parent
             for name in ('loop-live', context_module)}
    paths['provider-sidefixture'] = package
    config = SimpleNamespace(workspace=workspace, home=home, registry_home=home,
        resolve_source=lambda value: value, registrations={}, active_bundle='anchors', app_bundles=[],
        settings={}, module_sources={}, config_home=None, settings_file=home / 'settings.yaml',
        image_intent_sources=(), global_only=False)
    monkeypatch.setattr(host, 'load_config', lambda *args, **kwargs: config)

    async def root(config, chosen, **kwargs):
        # The main chat's profile carries tools, agents, hooks and instructions.
        bundle = Bundle(name='main-profile', instruction='MAIN-INSTRUCTION',
            session={'orchestrator': {'module': 'loop-streaming', 'config': {'use_streaming': False}},
                     'context': {'module': context_module}},
            providers=[{'module': 'provider-sidefixture'}, {'module': 'provider-other'}],
            tools=[{'module': 'tool-bash'}], hooks=[{'module': 'hooks-session-naming'}],
            agents={'helper': {'instruction': 'MAIN-AGENT'}})
        registry = SimpleNamespace(save=lambda: None, find=lambda _: None, list_registered=lambda: {})
        return registry, bundle, chosen

    prepared_plans = []

    async def prepare_bundle(loaded, **kwargs):
        plan = copy.deepcopy(loaded.to_mount_plan())
        prepared_plans.append(plan)
        return PreparedBundle(plan, BundleModuleResolver(paths), loaded)

    async def nothing(*args, **kwargs):
        pass

    monkeypatch.setattr(host, 'load_root_bundle', root)
    monkeypatch.setattr(host, 'is_snapshot', lambda _: False)
    monkeypatch.setattr(host, 'materialize_bundle_providers', nothing)
    monkeypatch.setattr(host, 'apply_provider_environment', lambda _: None)
    monkeypatch.setattr(components, 'prepare_bundle', prepare_bundle)
    published = []
    monkeypatch.setattr(runtime_worker, 'publish', published.append)

    identity = 'side-session-0001'
    SessionStore.for_app(home, workspace).save(identity, [], {'session_id': identity, 'parent_id': None,
        'working_dir': str(workspace), 'session_visibility': 'internal', 'session_purpose': 'side-chat'})
    reference = home / 'sessions' / identity / 'side-chat-reference.md'
    reference.parent.mkdir(parents=True)
    reference.write_text(REFERENCE)
    record = {'version': 1, 'sourceSessionId': 'main', 'policy': 'tool-free', 'referencePath': str(reference),
              'capture': {'sha256': hashlib.sha256(REFERENCE.encode()).hexdigest()}}
    start = {'id': identity, 'workspace': str(workspace), 'bundle': 'anchors', 'sideChat': record,
             'selection': {'instance': 'sidefixture', 'model': 'offline-script'}}
    workers = []

    async def run(**changes):
        worker = runtime_worker.Worker()

        async def bridge(operation, args):
            assert operation.startswith('capacity.'), operation  # No app access at all.
            return {'allowed': True, 'budgetRevision': 0}

        worker.bridge = bridge
        workers.append(worker)
        await worker.start({**copy.deepcopy(start), **changes}, raise_errors=True)
        return worker

    async def close(worker):
        if worker.execution and not worker.execution.done():
            worker.execution.cancel()
            await asyncio.gather(worker.execution, return_exceptions=True)
        if worker.controls:
            await worker.controls.close()
        if worker.session:
            await worker.session.cleanup()
        if worker.shared_handle:
            worker.shared_handle.release()
        workers.remove(worker)

    yield SimpleNamespace(run=run, close=close, workers=workers, published=published, reference=reference,
                          plans=prepared_plans, record=record, workspace=workspace, home=home,
                          store=SessionStore.for_app(home, workspace), identity=identity)


class Probe:
    name = 'probe'
    description = 'Record one effect.'
    input_schema = {'type': 'object', 'properties': {}}

    def __init__(self):
        self.effects = []

    async def execute(self, args):
        self.effects.append(args)
        return ToolResult(success=True, output='ran')


async def assert_tool_free(worker):
    coordinator = worker.session.coordinator
    assert coordinator.get('tools') == {}
    assert coordinator.get_capability('approval.interactive') is False
    assert worker.naming is None
    result = await coordinator.hooks.emit('tool:pre', {'tool_name': 'bash', 'tool_input': {}})
    assert result.action == 'deny'


async def references(worker):
    messages = await worker.session.coordinator.get('context').get_messages()
    return [row for row in messages if (row.get('metadata') or {}).get('side_chat_reference')]


async def answer(worker, identity):
    # Exactly as the worker's ordinary send command submits input.
    await worker.runtime.submit(Input('user', 'Why was that?', id=identity, activation=worker.activation))
    await asyncio.wait_for(worker.runtime.wait_for(
        lambda event: event['type'] == 'generation.finished' and identity in event.get('input_ids', ())), 20)


@pytest.mark.parametrize('context_module', ['context-simple', 'context-managed'])
async def test_side_worker_is_tool_free_on_start_and_resume(worker_host):
    h = worker_host
    async with asyncio.timeout(90):
        worker = await h.run()
        import amplifier_module_provider_sidefixture as provider
        plan = h.plans[-1]
        assert [row['module'] for row in plan['providers']] == ['provider-sidefixture']
        assert not plan.get('tools') and not plan.get('hooks') and not plan.get('agents')
        await assert_tool_free(worker)
        assert len(await references(worker)) == 1
        # A tool that mounts late is neither offered nor run.
        probe = Probe()
        await worker.session.coordinator.mount('tools', probe, name='probe')
        await answer(worker, 'question-one')
        assert probe.effects == [] and len(provider.REQUESTS) >= 2
        assert all(not request.tools for request in provider.REQUESTS)
        sent = json.dumps([message.model_dump(mode='json') for message in provider.REQUESTS[0].messages])
        assert 'historical reference data' in sent and side_chat_profile.INSTRUCTION[:40] in sent
        assert 'MAIN-INSTRUCTION' not in sent and 'MAIN-AGENT' not in sent
        saved = h.store.load(h.identity)
        assert saved[1]['session_visibility'] == 'internal' and saved[1]['session_purpose'] == 'side-chat'
        await h.close(worker)

        resumed = await h.run()
        await assert_tool_free(resumed)
        assert len(await references(resumed)) == 1
        await h.close(resumed)


@pytest.mark.parametrize('broken', ['reference', 'denial', 'policy', 'dropped'])
async def test_a_side_worker_that_cannot_enforce_the_policy_never_starts(worker_host, monkeypatch, broken):
    h = worker_host
    changes = {}
    if broken == 'dropped':
        changes['sideChat'] = None  # A start that lost the policy mounts nothing.
    elif broken == 'reference':
        h.reference.write_text('changed after capture')
    elif broken == 'policy':
        changes['sideChat'] = {**h.record, 'policy': 'read-write'}
    else:
        from amplifier_core import HookResult
        original = side_chat_profile.install_guard

        # A host whose hook registry cannot deny is refused before any generation.
        class Ineffective:
            def register(self, *args, **kwargs):
                pass

            async def emit(self, *args):
                return HookResult()

        async def unable(coordinator):
            await original(SimpleNamespace(get=coordinator.get, hooks=Ineffective(),
                                           register_capability=coordinator.register_capability))
        monkeypatch.setattr(side_chat_profile, 'install_guard', unable)
    async with asyncio.timeout(60):
        with pytest.raises(Exception) as caught:
            await h.run(**changes)
        assert type(caught.value).__name__ == 'ReadOnlyUnavailable'
        worker = h.workers[0]
        assert worker.execution is None
        await h.close(worker)


# A real Stop, through the app and a real worker process.

BOOT = '''
import asyncio, copy, importlib.util, os, sys
from pathlib import Path
from types import SimpleNamespace
from amplifier_foundation import Bundle
from amplifier_foundation.bundle import BundleModuleResolver, PreparedBundle
from amplifier_web import runtime_worker
from amplifier_web.host import components, session as host

sys.path.insert(0, str(Path(__file__).parent / 'modules'))
paths = {name: Path(importlib.util.find_spec('amplifier_module_' + name.replace('-', '_')).origin).parent
         for name in ('loop-live', CONTEXT, 'provider-sidefixture', 'tool-stopfixture')}

def load_config(*args, **kwargs):
    home = Path(os.environ['AMPLIFIER_WEB_HOME'])
    return SimpleNamespace(workspace=Path.cwd(), home=home, registry_home=home,
        resolve_source=lambda value: value, registrations={}, active_bundle='anchors', app_bundles=[],
        settings={}, module_sources={}, config_home=None, settings_file=home / 'settings.yaml',
        image_intent_sources=(), global_only=False)

async def root(config, chosen, **kwargs):
    bundle = Bundle(name='main-profile',
        session={'orchestrator': {'module': 'loop-streaming', 'config': {'use_streaming': False}},
                 'context': {'module': CONTEXT}},
        providers=[{'module': 'provider-sidefixture'}], tools=[{'module': 'tool-stopfixture'}])
    return SimpleNamespace(save=lambda: None, find=lambda _: None, list_registered=lambda: {}), bundle, chosen

async def prepare_bundle(loaded, **kwargs):
    return PreparedBundle(copy.deepcopy(loaded.to_mount_plan()), BundleModuleResolver(paths), loaded)

async def nothing(*args, **kwargs):
    pass

host.load_config = load_config
host.load_root_bundle = root
host.is_snapshot = lambda _: False
host.materialize_bundle_providers = nothing
host.apply_provider_environment = lambda _: None
components.prepare_bundle = prepare_bundle
runtime_worker.configure_protocol()
asyncio.run(runtime_worker.Worker().run())
'''

STOP_PROVIDER = '''
from amplifier_core.message_models import ChatResponse, TextBlock, ToolCall, Usage
from amplifier_core.models import ProviderInfo

__amplifier_module_type__ = "provider"


class Scripted:
    name = "sidefixture"

    def get_info(self):
        return ProviderInfo(id=self.name, display_name="Scripted", capabilities=["tools"],
                            defaults={"model": "offline-script"})

    async def list_models(self):
        return []

    def parse_tool_calls(self, response):
        return response.tool_calls or []

    async def complete(self, request, **kwargs):
        usage = Usage(input_tokens=1, output_tokens=1, total_tokens=2)
        said = " ".join(str(message.content) for message in request.messages if message.role == "user")
        if request.tools and "follow-up" not in said:
            return ChatResponse(content=[], tool_calls=[
                ToolCall(id=name, name=name, arguments={}) for name in ("quick", "slow")], usage=usage)
        return ChatResponse(content=[TextBlock(text="A plain answer.")], usage=usage)


async def mount(coordinator, config=None):
    await coordinator.mount("providers", Scripted(), name="sidefixture")
'''

STOP_TOOLS = '''
import asyncio
from pathlib import Path

from amplifier_core import ToolResult

__amplifier_module_type__ = "tool"


class Tool:
    input_schema = {"type": "object", "properties": {}}

    def __init__(self, name):
        self.name = self.description = name

    async def execute(self, args):
        if self.name == "slow":
            await asyncio.sleep(0.5)  # Let the quick sibling settle first.
            Path(__file__).parents[2].joinpath("running").touch()
            await asyncio.sleep(120)
        return ToolResult(success=True, output="quick ran")


async def mount(coordinator, config=None):
    for name in ("quick", "slow"):
        await coordinator.mount("tools", Tool(name), name=name)
'''


async def until(check):
    async with asyncio.timeout(40):
        while not check():
            await asyncio.sleep(0.05)


@pytest.mark.parametrize('context_module', ['context-simple', 'context-managed'])
async def test_a_side_chat_can_copy_a_main_chat_after_a_real_stop(tmp_path, monkeypatch, context_module):
    workspace = tmp_path / 'workspace'
    workspace.mkdir()
    monkeypatch.chdir(workspace)
    monkeypatch.setenv('AMPLIFIER_HOME', str(tmp_path / 'native'))
    monkeypatch.setenv('AMPLIFIER_WEB_HOME', str(tmp_path / 'app'))
    for name, body in (('provider_sidefixture', STOP_PROVIDER), ('tool_stopfixture', STOP_TOOLS)):
        package = tmp_path / 'modules' / f'amplifier_module_{name}'
        package.mkdir(parents=True)
        (package / '__init__.py').write_text(body)
    boot = tmp_path / 'boot.py'
    boot.write_text(BOOT.replace('CONTEXT', repr(context_module)))
    runtime = RuntimeManager(command=[sys.executable, '-B', str(boot)])
    app = AppService(tmp_path / 'app', runtime, workspace=workspace)
    runtime.app_bridge = app.app_bridge
    app.clients.attach('web', kind='web')
    try:
        main = (await command(app, 'web', 'session.create', {}))['sessionId']
        app._session(main)['selection'] = {'instance': 'sidefixture', 'model': 'offline-script'}
        row = lambda: app._session(main)
        shown = lambda: [(message['role'], message['text']) for message in row()['messages']]
        await command(app, 'web', 'conversation.send', {'sessionId': main, 'text': 'Run the tools'})
        await until((tmp_path / 'running').exists)
        await command(app, 'web', 'conversation.stop', {'sessionId': main})
        await until(lambda: row()['status'] == 'stopped')
        await command(app, 'web', 'conversation.send', {'sessionId': main, 'text': 'A follow-up'})
        await until(lambda: row()['status'] == 'idle' and shown()[-1][0] == 'assistant')

        # The model's history holds the loop's note; the chat never shows it.
        identity = row().get('nativeIdentity') or row().get('runtimeSessionId') or main
        path = sessions_dir(row()['workspace']) / identity / 'transcript.jsonl'
        saved = [json.loads(line) for line in path.read_text().splitlines()]
        saved = [item for item in saved if not item.get('metadata', {}).get('ephemeral')]
        assert [item['role'] for item in saved] == [
            'user', 'assistant', 'tool', 'tool', 'assistant', 'user', 'assistant']
        assert saved[4]['content'] == side_chat_capture.CANCELLED_NOTE
        assert shown() == [('user', 'Run the tools'), ('user', 'A follow-up'), ('assistant', 'A plain answer.')]

        result = (await command(app, 'web', 'sideChat.ask', {'sessionId': main, 'text': 'Why?'}))['result']
        assert result['delivery'] == 'accepted' and result['capture']['total'] == 3
        side = app._session(app.side_chats.link(main), hydrate=True)
        copied = Path(side['sideChat']['referencePath']).read_text()
        assert 'Run the tools' in copied and 'A follow-up' in copied
        assert side_chat_capture.CANCELLED_NOTE not in copied
    finally:
        await app.close()
