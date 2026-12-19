"""Offline real worker preparation and two fresh scheduled executions.

Only the provider is fake. The scheduler, creation/task receipts, worker processes,
Core/Foundation, loop, context and configuration persistence are production code.
No existing schedules, accounts or homes are used.
"""
import asyncio
import copy
from collections import Counter
import hashlib
import importlib.metadata
import json
import os
from pathlib import Path
import sys

import pytest

from amplifier_web.builtin_behaviors import DEFAULT_BEHAVIORS
from amplifier_web.management import Management
from amplifier_web.runtime import RuntimeManager
from amplifier_web.service import AppService
from amplifier_web.session_creation import configuration_changes, template
from amplifier_web.shared_settings import settings_paths, update_settings
from test_schedules import config


OBSERVER = '''import contextvars, functools, hashlib, inspect, json, os, time, uuid
from pathlib import Path
from amplifier_core import HookResult

INVOCATION = contextvars.ContextVar('schedule_fixture_producer', default=None)
VALIDATION = contextvars.ContextVar('schedule_fixture_validation', default=None)

def record(kind, **values):
    row = {'kind':kind, 'at':time.time(), **values}
    with Path(os.environ['SCHEDULE_FIXTURE_OBSERVATIONS']).open('a') as stream:
        stream.write(json.dumps(row)+'\\n')
    return row

def binding(coordinator):
    runtime = coordinator.get_capability('live.runtime')
    generation = getattr(runtime, 'generation', None) or {}
    return {'sessionId':coordinator.session_id, 'generationId':generation.get('id'),
            'inputIds':list(generation.get('input_ids', []))}

def wrap(cls, method):
    original = getattr(cls, method)
    signature = inspect.signature(original)
    source_hash = hashlib.sha256(inspect.getsource(original).encode()).hexdigest()
    @functools.wraps(original)
    async def observed(self, *args, **kwargs):
        coordinator = signature.bind(self, *args, **kwargs).arguments['coordinator']
        invocation = {'id':str(uuid.uuid4()), 'producer':method,
                      'sourceSha256':source_hash, **binding(coordinator)}
        active = {**invocation, 'resolutions':[]}
        token = INVOCATION.set(active)
        record('producer', **invocation, phase='started')
        try:
            result = await original(self, *args, **kwargs)
            evidence = {}
            if method == '_evaluate_goal':
                evidence['satisfied'] = result[0]
            if method == '_execute_one_turn':
                evidence['returnedMarker'] = result == 'SCHEDULE_ADMISSION_CONTROL'
            record('producer', **invocation, phase='completed', **evidence)
            return result
        except BaseException as exc:
            record('producer', **invocation, phase='failed', errorType=type(exc).__name__)
            raise
        finally:
            INVOCATION.reset(token)
    setattr(cls, method, observed)

def install():
    from amplifier_module_loop_streaming import StreamingOrchestrator
    for method in ('_execute_one_turn', '_evaluate_goal', '_summarize_goal_run', '_judge_stall'):
        wrap(StreamingOrchestrator, method)
    from amplifier_core.validation.provider import ProviderValidator
    original = ProviderValidator._check_protocol_compliance
    source_hash = hashlib.sha256(inspect.getsource(original).encode()).hexdigest()
    @functools.wraps(original)
    async def validate(self, *args, **kwargs):
        token = VALIDATION.set({'id':str(uuid.uuid4()),
            'producer':'ProviderValidator._check_protocol_compliance', 'sourceSha256':source_hash})
        try:
            return await original(self, *args, **kwargs)
        finally:
            VALIDATION.reset(token)
    ProviderValidator._check_protocol_compliance = validate

def attach(coordinator):
    async def resolved(event, data):
        active = INVOCATION.get()
        row = {'id':str(uuid.uuid4()), 'invocationId':active['id'] if active else None,
               **binding(coordinator), **{key:data.get(key) for key in ('scope','basis','provider','model')}}
        row = record('resolution', **row)
        if active is not None:
            active['resolutions'].append(row)
        return HookResult()
    async def progress(event, data):
        record('goal_progress', **binding(coordinator),
               **{key:data.get(key) for key in ('state','turn','continuations','cap','schema_version')})
        return HookResult()
    coordinator.hooks.register('provider:resolve', resolved, name='fixture-producer-resolution')
    coordinator.hooks.register('orchestrator:goal_progress', progress, name='fixture-goal-progress')
'''


PROVIDER = '''from pathlib import Path
import hashlib, json, os, time, uuid
from amplifier_core import ProviderInfo
from amplifier_core.message_models import ChatResponse, TextBlock, Usage
from amplifier_web.execution_events import CALL_PURPOSE, CURRENT_CALL
from schedule_observer import INVOCATION, VALIDATION, attach
__amplifier_module_type__ = 'provider'
SOURCE_LABEL = 'default'
class Provider:
    name = 'fixture'
    def __init__(self, config=None, coordinator=None): self.coordinator, self.config = coordinator, config or {}
    def get_info(self): return ProviderInfo(id='fixture', display_name='Offline fixture', defaults={'model':'fixture', 'reasoning_effort':'low'})
    async def list_models(self): return [{'id':'fixture'}, {'id':'fixture-pinned'}]
    def parse_tool_calls(self, response): return []
    async def complete(self, request, **kwargs):
        purpose = CALL_PURPOSE.get()
        invocation = INVOCATION.get()
        runtime = self.coordinator.get_capability('live.runtime')
        generation = getattr(runtime, 'generation', None) or {}
        row = {'id':str(uuid.uuid4()), 'telemetryCallId':CURRENT_CALL.get(),
            'sessionId':self.coordinator.session_id, 'purpose':purpose,
            'lifecycle':(purpose or {}).get('lifecycle', 'turn'),
            'generationId':generation.get('id'), 'inputIds':generation.get('input_ids', []),
            'requestModel':request.model, 'requestEffort':request.reasoning_effort,
            'kwargsModel':kwargs.get('model'), 'kwargsEffort':kwargs.get('reasoning_effort'),
            'effectiveModel':kwargs.get('model') or request.model or 'fixture',
            'effectiveEffort':kwargs.get('reasoning_effort') or request.reasoning_effort or 'low',
            'extendedThinking':kwargs.get('extended_thinking'),
            'invocationId':invocation['id'] if invocation else None,
            'producer':invocation['producer'] if invocation else None,
            'resolutions':list(invocation['resolutions']) if invocation else []}
        def record(phase, **evidence):
            with Path(self.config['calls']).open('a') as stream:
                stream.write(json.dumps({**row, 'phase':phase, 'at':time.time(), **evidence})+'\\n')
        record('started')
        try:
            producer = row['producer']
            if producer == '_execute_one_turn':
                text = 'SCHEDULE_ADMISSION_CONTROL'
                evidence = {'responseKind':'conversation_marker'}
            elif producer == '_evaluate_goal':
                messages = await self.coordinator.get('context').get_messages()
                def has_marker(message):
                    if message.get('role') != 'assistant': return False
                    content = message.get('content')
                    if isinstance(content, str): return content == 'SCHEDULE_ADMISSION_CONTROL'
                    return isinstance(content, list) and any(
                        (block.get('text') if isinstance(block, dict) else getattr(block, 'text', None))
                        == 'SCHEDULE_ADMISSION_CONTROL' for block in content)
                satisfied = any(has_marker(message) for message in messages)
                text = ('YES' if satisfied else 'NO') + '\\n' + (
                    'The synthetic assistant result contains the exact marker.' if satisfied
                    else 'The synthetic assistant result has not produced the marker.')
                evidence = {'responseKind':'goal_verdict', 'markerInAssistantContext':satisfied}
            elif producer == '_summarize_goal_run':
                text = 'The synthetic run ended; inspect its recorded goal outcome.'
                evidence = {'responseKind':'goal_summary'}
            elif producer == '_judge_stall':
                text = 'RESOLVABLE\\nNOT_DEMONSTRATED\\nThe synthetic marker has not been verified.'
                evidence = {'responseKind':'stall_verdict'}
            else:
                raise AssertionError('Unattributed provider call')
            response = ChatResponse(content=[TextBlock(text=text)], usage=Usage(input_tokens=1, output_tokens=1, total_tokens=2))
            record('completed', **evidence)
            return response
        except BaseException as exc:
            record('failed', errorType=type(exc).__name__)
            raise
async def mount(coordinator, config=None):
    attach(coordinator)
    await coordinator.mount('providers', Provider(config, coordinator), name='fixture')
    if (config or {}).get('source_observations'):
        with Path(config['source_observations']).open('a') as stream:
            stream.write(json.dumps({'sessionId':coordinator.session_id, 'label':SOURCE_LABEL,
                'pid':os.getpid(), 'validation':VALIDATION.get(),
                'coordinatorType':type(coordinator).__module__+'.'+type(coordinator).__qualname__,
                'moduleFile':str(Path(__file__).resolve()),
                'sha256':hashlib.sha256(Path(__file__).read_bytes()).hexdigest()})+'\\n')
'''

AGENT_NAME = 'inert-schedule-agent'
AGENT_DEFINITION = {'description': 'Inert restoration witness', 'instruction': 'Never invoked by this fixture.'}


AGENT_OBSERVER = '''
def install_agent_observer():
    from amplifier_web.runtime_controls import RuntimeControls
    controls_by_session = {}
    def observe(controls, stage):
        name = 'inert-schedule-agent'
        digest = lambda value: hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()
        available = controls.coordinator.config.get('agents', {})
        records = controls.configurator.agents_list()
        definitions = [row.config_summary for row in records if row.name == name]
        disabled = controls.configurator.snapshot()['agents']['disabled']
        task = controls.coordinator.session_state.get('task') or {}
        row = {**binding(controls.coordinator), 'pid':os.getpid(), 'stage':stage,
            'available':name in available, 'definitionHashes':[digest(value) for value in definitions],
            'disabled':disabled, 'disabledHash':digest(disabled), 'taskId':task.get('id')}
        with Path(os.environ['SCHEDULE_FIXTURE_AGENT_OBSERVATIONS']).open('a') as stream:
            stream.write(json.dumps(row)+'\\n')
    initialize = RuntimeControls.__init__
    def initialized(self, *args, **kwargs):
        initialize(self, *args, **kwargs)
        controls_by_session[self.coordinator.session_id] = self
        observe(self, 'initialized')
    RuntimeControls.__init__ = initialized
    restore = RuntimeControls._restore_saved
    async def restored(self, *args, **kwargs):
        observe(self, 'restore_begin')
        try:
            return await restore(self, *args, **kwargs)
        finally:
            observe(self, 'restore_end')
    RuntimeControls._restore_saved = restored
    perform = RuntimeControls.perform
    async def performed(self, operation, *args, **kwargs):
        try:
            return await perform(self, operation, *args, **kwargs)
        finally:
            observe(self, 'control:' + operation)
    RuntimeControls.perform = performed
    from amplifier_module_loop_streaming import StreamingOrchestrator
    execute = StreamingOrchestrator._execute_one_turn
    signature = inspect.signature(execute)
    @functools.wraps(execute)
    async def executed(self, *args, **kwargs):
        coordinator = signature.bind(self, *args, **kwargs).arguments['coordinator']
        controls = controls_by_session[coordinator.session_id]
        observe(controls, 'execution_begin')
        try:
            return await execute(self, *args, **kwargs)
        finally:
            observe(controls, 'execution_end')
    StreamingOrchestrator._execute_one_turn = executed
'''


def agent_digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


async def until(predicate):
    async with asyncio.timeout(45):
        while not predicate():
            await asyncio.sleep(.02)


def assert_execution(report):
    """Compare the complete observed populations, never a filtered happy subset."""
    assert not report.get('observationErrors'), report.get('observationErrors')
    expected = report['expected']
    assert len(expected) == len({row['inputId'] for row in expected})
    assert len(expected) == len({row['target'] for row in expected})
    keys = ('target', 'inputId', 'taskId', 'taskRevision')
    assert Counter(tuple(row[key] for key in keys) for row in report['admissions']) == Counter(
        tuple(row[key] for key in keys) for row in expected), 'Unexpected admission'
    for row in report['admissions']:
        assert 'error' not in row and row['result'] == {'accepted': True, 'inputId': row['inputId']}, row
    expected_inputs = Counter((row['target'], row['inputId']) for row in expected)
    started, finished = [], []
    for row in report['generations']:
        assert row['sessionId'] == row['rootSessionId'], row
        ids = row.get('input_ids') or [row.get('initial_input_id')]
        assert len(ids) == 1, row
        bound = (row['sessionId'], ids[0], row['generation_id'])
        assert bound[2], row
        if row['event'] == 'generation.started':
            started.append(bound)
        else:
            assert row['event'] == 'generation.finished', row
            finished.append(bound)
    assert Counter((sid, identity) for sid, identity, _ in started) == expected_inputs, 'Unexpected generation'
    assert Counter(started) == Counter(finished), 'Unsettled or duplicate generation'
    assert len({row[2] for row in started}) == len(expected), 'Generation reused'
    calls = report['calls']
    begins = [row for row in calls if row['phase'] == 'started']
    ends = [row for row in calls if row['phase'] == 'completed']
    assert Counter(row['id'] for row in begins) == Counter(row['id'] for row in ends), 'Unsettled provider call'
    assert len({row['id'] for row in begins}) == len(begins), 'Duplicate provider observation'
    assert len(begins) + len(ends) == len(calls), 'Unexplained provider outcome'
    end_by_id = {row['id']: row for row in ends}
    for row in begins:
        assert all(end_by_id[row['id']].get(key) == value
                   for key, value in row.items() if key not in {'phase', 'at'}), 'Changed provider completion'
    producers = report['producerEvents']
    assert all(row.get('kind') in {'producer', 'resolution', 'goal_progress'} for row in producers), 'Unknown observation kind'
    assert all(row.get('phase') in {'started', 'completed'} for row in producers
               if row['kind'] == 'producer'), 'Unsettled producer phase'
    entries = [row for row in producers if row['kind'] == 'producer' and row['phase'] == 'started']
    terminals = [row for row in producers if row['kind'] == 'producer' and row['phase'] == 'completed']
    assert len({row['id'] for row in entries}) == len(entries), 'Duplicate producer invocation'
    assert Counter(row['id'] for row in entries) == Counter(row['id'] for row in terminals), 'Unsettled producer'
    assert not any(row.get('phase') == 'failed' for row in producers), 'Failed producer'
    invocation_by_id = {row['id']: row for row in entries}
    terminal_by_id = {row['id']: row for row in terminals}
    for row in entries:
        assert all(terminal_by_id[row['id']].get(key) == value
                   for key, value in row.items() if key not in {'phase', 'at'}), 'Changed producer completion'
    expected_producers = Counter((*bound, method) for bound in started
                                 for method in ('_execute_one_turn', '_evaluate_goal'))
    assert all(len(row['inputIds']) == 1 for row in entries), entries
    assert Counter((row['sessionId'], row['inputIds'][0], row['generationId'], row['producer'])
                   for row in entries) == expected_producers, 'Unexpected producer population'
    resolutions = [row for row in producers if row['kind'] == 'resolution']
    resolution_by_id = {row['id']: row for row in resolutions}
    assert len(resolution_by_id) == len(resolutions), 'Duplicate resolution'
    call_invocations, call_resolutions, turn_calls, evaluators = [], [], [], []
    for row in begins:
        assert row['telemetryCallId'], row
        assert row['invocationId'] in invocation_by_id, 'Unattributed provider call'
        invocation = invocation_by_id[row['invocationId']]
        assert row['producer'] == invocation['producer'], row
        for key in ('sessionId', 'generationId', 'inputIds'):
            assert row[key] == invocation[key], row
        assert len(row['inputIds']) == 1, row
        bound = (row['sessionId'], row['inputIds'][0], row['generationId'])
        assert bound in started, row
        # Exactly one native producer resolution, captured inside this invocation.
        # Never match a session-global "last scope" or correlate by arrival order.
        assert len(row['resolutions']) == 1, row
        resolution, = row['resolutions']
        assert resolution_by_id.get(resolution['id']) == resolution, row
        assert resolution['invocationId'] == row['invocationId'], row
        assert all(resolution[key] == row[key] for key in ('sessionId', 'generationId', 'inputIds')), row
        assert resolution['basis'] and resolution['provider'] == 'fixture', row
        assert resolution['model'] == row['effectiveModel'], row
        call_invocations.append(row['invocationId'])
        call_resolutions.append(resolution['id'])
        if row['producer'] == '_execute_one_turn':
            assert resolution['scope'] == 'conversation', row
            turn_calls.append(bound)
            selected = report['selection']
            assert row['effectiveModel'] == (selected['model'] if selected else 'fixture'), row
            assert row['effectiveEffort'] == (selected['effort'] if selected else 'low'), row
            if selected:
                assert row['requestModel'] == selected['model'] and row['requestEffort'] == selected['effort'], row
            assert terminal_by_id[row['invocationId']]['returnedMarker'], row
        else:
            assert row['producer'] in {'_evaluate_goal', '_summarize_goal_run', '_judge_stall'}, row
            assert resolution['scope'] == 'goal_utility', row
            assert row['extendedThinking'] is False, row
            if row['producer'] == '_evaluate_goal':
                evaluators.append(bound)
                assert terminal_by_id[row['invocationId']]['satisfied'] is True, row
                end = next(item for item in ends if item['id'] == row['id'])
                assert end['responseKind'] == 'goal_verdict' and end['markerInAssistantContext'], end
    assert Counter(turn_calls) == Counter(started), 'Unexpected foreground provider execution'
    assert Counter(evaluators) == Counter(started), 'Missing or duplicate real evaluation'
    assert Counter(call_invocations) == Counter(invocation_by_id.keys()), 'Unexpected producer call population'
    assert Counter(call_resolutions) == Counter(resolution_by_id.keys()), 'Unaccounted resolution'
    progress = [row for row in producers if row['kind'] == 'goal_progress']
    assert progress, 'No real goal outcome'
    assert all(row['state'] == 'achieved' and row['turn'] == 1 and row['continuations'] == 0
               and row['cap'] == 1 for row in progress), progress
    assert Counter((row['sessionId'], row['inputIds'][0], row['generationId'])
                   for row in progress if len(row['inputIds']) == 1) == Counter(started), 'Unexpected goal outcome'
    assert len(progress) == len(started)


def test_execution_oracle_rejects_additional_accepted_execution():
    """A duplicate accepted input is an error even if IDs/results look valid."""
    expected = {'target': 'destination', 'inputId': 'schedule:one', 'taskId': 'task', 'taskRevision': 1}
    admission = {**expected, 'result': {'accepted': True, 'inputId': expected['inputId']}}
    report = {'expected': [expected], 'admissions': [admission, copy.deepcopy(admission)]}
    with pytest.raises(AssertionError, match='Unexpected admission'):
        assert_execution(report)


def assert_fault_controls(report):
    """Adversarial copies of real observations; never submit another input."""
    bad = copy.deepcopy(report)
    bad['admissions'].append(copy.deepcopy(bad['admissions'][0]))
    with pytest.raises(AssertionError, match='Unexpected admission'):
        assert_execution(bad)
    bad = copy.deepcopy(report)
    for event in report['generations'][:2]:
        bad['generations'].append({**event, 'generation_id': 'unaccounted-generation'})
    with pytest.raises(AssertionError, match='Unexpected generation'):
        assert_execution(bad)
    bad = copy.deepcopy(report)
    # Even a superficially plausible auxiliary label must not hide execution.
    call = next(row for row in bad['calls'] if row['phase'] == 'started')
    call['invocationId'] = 'unobserved-producer'
    with pytest.raises(AssertionError):
        assert_execution(bad)
    report['negativeControls'] = ['additional_accepted_admission', 'additional_generation',
                                  'unattributed_auxiliary_call']
    bad = copy.deepcopy(report)
    progress = next(row for row in bad['producerEvents'] if row['kind'] == 'goal_progress')
    progress['state'] = 'error'
    with pytest.raises(AssertionError):
        assert_execution(bad)
    bad = copy.deepcopy(report)
    call = next(row for row in bad['calls'] if row['phase'] == 'started')
    call['resolutions'][0]['invocationId'] = 'different-producer'
    with pytest.raises(AssertionError):
        assert_execution(bad)
    report['negativeControls'] += ['failed_goal_outcome', 'misbound_resolution']
    bad = copy.deepcopy(report)
    original_call = next(row for row in report['calls'] if row['phase'] == 'started')
    extra_calls = [copy.deepcopy(row) for row in report['calls'] if row['id'] == original_call['id']]
    for row in extra_calls:
        row['id'] = 'extra-call'
        row['telemetryCallId'] = 'extra-telemetry-call'
    bad['calls'].extend(extra_calls)
    with pytest.raises(AssertionError):
        assert_execution(bad)
    bad = copy.deepcopy(report)
    original_call = next(row for row in report['calls']
                         if row['phase'] == 'started' and row['producer'] == '_evaluate_goal')
    extra_id = 'extra-summary-invocation'
    for row in report['producerEvents']:
        if row.get('id') == original_call['invocationId']:
            bad['producerEvents'].append({**copy.deepcopy(row), 'id': extra_id, 'producer': '_summarize_goal_run'})
    resolution = {**copy.deepcopy(original_call['resolutions'][0]),
                  'id': 'extra-resolution', 'invocationId': extra_id}
    bad['producerEvents'].append(resolution)
    for row in report['calls']:
        if row['id'] == original_call['id']:
            bad['calls'].append({**copy.deepcopy(row), 'id': 'extra-summary-call',
                'telemetryCallId': 'extra-summary-telemetry', 'producer': '_summarize_goal_run',
                'invocationId': extra_id, 'resolutions': [resolution]})
    with pytest.raises(AssertionError, match='Unexpected producer population'):
        assert_execution(bad)
    for mutation in ('phase', 'identity', 'provider_identity', 'malformed'):
        bad = copy.deepcopy(report)
        if mutation == 'phase':
            row = next(row for row in bad['producerEvents'] if row['kind'] == 'producer')
            bad['producerEvents'].append({**row, 'phase': 'cancelled'})
        elif mutation == 'identity':
            row = next(row for row in bad['producerEvents'] if row.get('phase') == 'completed')
            row['sessionId'] = 'wrong-destination'
        elif mutation == 'provider_identity':
            row = next(row for row in bad['calls'] if row['phase'] == 'completed')
            row['sessionId'] = 'wrong-destination'
        else:
            bad['observationErrors'] = [{'file': 'calls', 'line': 1, 'error': 'truncated'}]
        with pytest.raises(AssertionError):
            assert_execution(bad)
    report['negativeControls'] += ['extra_provider_call', 'fully_attributed_extra_summary',
        'unknown_producer_phase', 'changed_producer_completion', 'changed_provider_completion',
        'malformed_observation']
    if report['selection']:
        bad = copy.deepcopy(report)
        call = next(row for row in bad['calls'] if row['phase'] == 'started' and row['producer'] == '_execute_one_turn')
        call.update(requestModel=None, kwargsModel=None, effectiveModel='fixture')
        with pytest.raises(AssertionError):
            assert_execution(bad)
        bad = copy.deepcopy(report)
        call = next(row for row in bad['calls'] if row['phase'] == 'started' and row['producer'] == '_execute_one_turn')
        call.update(requestEffort=None, kwargsEffort=None, effectiveEffort='low')
        with pytest.raises(AssertionError):
            assert_execution(bad)
        report['negativeControls'] += ['dropped_model_pin', 'dropped_effort_pin']


@pytest.mark.parametrize('selection', [None, {'instance': 'fixture', 'model': 'fixture-pinned', 'effort': 'high'}], ids=['default', 'pinned'])
@pytest.mark.parametrize('authorization', ['ui', 'full-system'])
async def test_prepared_first_and_second_occurrences_execute_once(tmp_path, monkeypatch, selection, authorization):
    await prepared_occurrences(tmp_path, monkeypatch, selection, authorization)


async def test_used_session_source_survives_preparation_and_material_change_refuses(tmp_path, monkeypatch):
    await prepared_occurrences(tmp_path, monkeypatch, None, 'ui', inherited_source=True)


async def test_disabled_agent_survives_preparation_and_material_enable_refuses(tmp_path, monkeypatch):
    await prepared_occurrences(tmp_path, monkeypatch, None, 'ui', disabled_agent=True)


async def prepared_occurrences(tmp_path, monkeypatch, selection, authorization, *, inherited_source=False, disabled_agent=False):
    import amplifier_module_context_simple as context
    import amplifier_module_loop_live as loop
    import amplifier_module_hook_context_intelligence as capture

    shared, workspace, home = (tmp_path / name for name in ('shared', 'workspace', 'app'))
    shared.mkdir(); workspace.mkdir()
    monkeypatch.setenv('AMPLIFIER_HOME', str(shared))
    monkeypatch.setenv('AMPLIFIER_WEB_HOME', str(home))
    monkeypatch.setenv('AMPLIFIER_RUNTIME_IMMUTABLE', '1')
    monkeypatch.setenv('AMPLIFIER_UNIFIED_IMPORT_HOME', str(tmp_path / 'legacy'))
    monkeypatch.setenv('AMPLIFIER_SESSION_STATE_HOME', str(tmp_path / 'ownership'))
    monkeypatch.setenv('AMPLIFIER_CONTEXT_INTELLIGENCE_BASE_PATH', str(tmp_path / 'capture'))
    producer_events = tmp_path / 'producer-observations.jsonl'
    monkeypatch.setenv('SCHEDULE_FIXTURE_OBSERVATIONS', str(producer_events))
    agent_events = tmp_path / 'agent-observations.jsonl'
    monkeypatch.setenv('SCHEDULE_FIXTURE_AGENT_OBSERVATIONS', str(agent_events))
    (tmp_path / 'schedule_observer.py').write_text(OBSERVER + AGENT_OBSERVER)
    launcher = tmp_path / 'observed_worker.py'
    launcher.write_text("import asyncio\nfrom schedule_observer import install\n"
                       "install()\n" + ("from schedule_observer import install_agent_observer\ninstall_agent_observer()\n" if disabled_agent else "") +
                       "from amplifier_web.runtime_worker import Worker, configure_protocol\n"
                       "configure_protocol()\nasyncio.run(Worker().run())\n")
    modules = {name: str(Path(module.__file__).parent) for name, module in (
        ('loop-live', loop), ('context-simple', context), ('hook-context-intelligence', capture))}
    (shared / 'settings.yaml').write_text(json.dumps({'bundle': {'app': []},
        'web_bundles': {'excluded': list(DEFAULT_BEHAVIORS)}, 'sources': {'modules': modules}}))
    provider = tmp_path / 'provider' / 'amplifier_module_provider_fixture'
    provider.mkdir(parents=True)
    (provider / '__init__.py').write_text(PROVIDER)
    calls = tmp_path / 'calls.jsonl'
    source_mounts = tmp_path / 'source-mounts.jsonl'
    source_paths = {}
    if inherited_source:
        for label in ('A', 'B', 'C'):
            module = tmp_path / 'module-sources' / label / 'amplifier_module_provider_fixture'
            module.mkdir(parents=True)
            (module / '__init__.py').write_text(PROVIDER.replace(
                "SOURCE_LABEL = 'default'", f"SOURCE_LABEL = '{label}'"))
            source_paths[label] = module.parent
        provider = source_paths['A'] / 'amplifier_module_provider_fixture'
    # Compose an ordinary root with a local behavior, not an exported snapshot.
    awareness = tmp_path / 'awareness.md'; awareness.write_text('Synthetic schedule awareness.\n')
    behavior = tmp_path / 'behavior.yaml'
    behavior.write_text(json.dumps({'bundle': {'name': 'fixture-behavior'}, 'context': {'awareness': str(awareness)}}))
    bundle = tmp_path / 'bundle.yaml'
    bundle.write_text(json.dumps({'bundle': {'name': 'schedule-fixture'},
        **({'agents': {AGENT_NAME: AGENT_DEFINITION}} if disabled_agent else {}),
        'includes': [{'bundle': str(behavior)}],
        'session': {'orchestrator': {'module': 'loop-live', 'config': {'use_streaming': False, 'max_iterations': 1}},
                    'context': {'module': 'context-simple', 'source': modules['context-simple']}},
        'providers': [{'module': 'provider-fixture', 'source': str(provider.parent), 'config': {
            'calls': str(calls), **({'source_observations': str(source_mounts)} if inherited_source or disabled_agent else {})}}]}))
    command = [sys.executable, str(launcher)]
    monkeypatch.setattr(RuntimeManager, '_command', lambda self, *a, **kw: list(self.command or command))
    runtime = RuntimeManager(command=command, startup_timeout=45, retention={'prewarm_on_select': False})
    app = AppService(home, runtime=runtime, workspace=workspace)
    app.management = Management(app)
    runtime.app_bridge, runtime.home = app.app_bridge, home
    now = [1800000000.0]
    app.schedules.clock = lambda: now[0]
    observations = []
    report = {'selection': selection, 'stages': observations, 'expected': [], 'admissions': [],
        'generations': [], 'providerEvents': [], 'calls': [], 'producerEvents': [], 'repeatTicks': [], 'versions': {
        name: importlib.metadata.version(name) for name in ('amplifier-core', 'amplifier-foundation',
            'amplifier-module-loop-live', 'amplifier-module-context-simple')}}
    original_dispatch = app.dispatch
    original_admit = runtime.scheduled_input
    original_event = app.on_runtime_event
    source_id = None
    completed = False
    material_change = False

    def read_calls():
        errors, decoded = [], {}
        for name, path in (('producerEvents', producer_events), ('calls', calls),
                           ('sourceMounts', source_mounts), ('agentStates', agent_events)):
            try:
                raw = path.read_text() if path.exists() else ''
            except (OSError, UnicodeError) as exc:
                errors.append({'file': path.name, 'error': type(exc).__name__})
                raw = ''
            # Retain original lines even when a partial write cannot be decoded.
            report.setdefault('rawObservations', {})[name] = raw
            decoded[name] = []
            for number, line in enumerate(raw.splitlines(), 1):
                try:
                    value = json.loads(line)
                    if not isinstance(value, dict):
                        raise ValueError('Observation is not an object')
                    decoded[name].append(value)
                except ValueError as exc:
                    errors.append({'file': path.name, 'line': number, 'error': str(exc)})
        report['observationErrors'] = errors
        report['producerEvents'] = decoded['producerEvents']
        report['sourceMounts'] = decoded['sourceMounts']
        report['agentStates'] = decoded['agentStates']
        return decoded['calls']

    def saved_agent(target):
        configuration, summary = template(app, app._session(target))
        directory = home / 'sessions' / target
        plan = configuration['plan']
        disabled = configuration['controls'].get('configurator', {}).get('disabled', {}).get('agents', [])
        return {'summary': summary, 'planSource': 'effective' if (directory / 'effective-configuration.json').exists() else 'override',
                'definitionHash': agent_digest(plan['agents'][AGENT_NAME]) if AGENT_NAME in plan.get('agents', {}) else None,
                'disabled': disabled, 'disabledHash': agent_digest(disabled)}

    async def assert_agent(target):
        catalog = await runtime.control(target, 'catalog.inspect', {})
        report.setdefault('agentCatalogs', []).append({'sessionId': target, 'agentsHash': agent_digest(catalog['agents'])})
        assert AGENT_NAME not in catalog['agents'], catalog
        report['calls'] = read_calls()
        row = next(row for row in reversed(report['agentStates'])
                   if row['sessionId'] == target and row['stage'] == 'control:catalog.inspect')
        assert not row['available'] and row['disabled'] == [AGENT_NAME], row
        assert row['definitionHashes'] == [agent_digest(AGENT_DEFINITION)], row

    def assert_agent_states(rows=None):
        rows = report['agentStates'] if rows is None else rows
        sessions = [source_id, *(row['target'] for row in report['expected'])]
        assert {row['sessionId'] for row in rows} == set(sessions)
        pids = {sid: {row['pid'] for row in rows if row['sessionId'] == sid} for sid in sessions}
        assert all(len(values) == 1 for values in pids.values())
        assert len(set.union(*pids.values())) == len(sessions)
        assert pids == {row['sessionId']: {row['pid']} for row in report['sourceMounts']
                        if row['validation'] is None}
        assert Counter(row['sessionId'] for row in rows if row['stage'] == 'initialized') == Counter(sessions)
        expected = {row['target']: row for row in report['expected']}
        for stage in ('restore_begin', 'restore_end', 'execution_begin', 'execution_end'):
            assert Counter(row['sessionId'] for row in rows if row['stage'] == stage) == Counter(expected.keys())
        for row in rows:
            assert row['stage'] in {'initialized', 'restore_begin', 'restore_end', 'execution_begin', 'execution_end',
                'control:task.get', 'control:task.create', 'control:catalog.inspect',
                'control:configuration.toggle'}, row
            assert row['definitionHashes'] == [agent_digest(AGENT_DEFINITION)], row
            assert row['disabledHash'] == agent_digest(row['disabled'])
            if (row['stage'] in {'restore_end', 'execution_begin', 'execution_end'}
                    or row['sessionId'] in expected and row['stage'] in {'control:task.create', 'control:task.get'}):
                assert row['disabled'] == [AGENT_NAME] and not row['available'], row
            if row['stage'].startswith('execution_'):
                run = expected[row['sessionId']]
                assert row['inputIds'] == [run['inputId']] and row['taskId'] == run['taskId'], row
                generations = [item for item in report['generations'] if item['sessionId'] == row['sessionId']]
                assert {item['generation_id'] for item in generations} == {row['generationId']}

    def assert_sources(mounted=None):
        import hashlib, inspect
        from amplifier_core.testing import MockCoordinator
        from amplifier_core.validation.provider import ProviderValidator
        mounted = report['sourceMounts'] if mounted is None else mounted
        expected = [source_id, *(row['target'] for row in report['expected'])]
        actual = [row for row in mounted if row['validation'] is None]
        validated = [row for row in mounted if row['validation'] is not None]
        assert Counter(row['sessionId'] for row in actual) == Counter(expected)
        assert len({row['pid'] for row in actual}) == len(expected)
        for row in actual:
            owner = report['preparedOwners'][row['sessionId']]
            assert row['pid'] == owner['nativeWorkerPid'], row
            assert owner['runtimeOwnerId'], owner
        assert Counter(row['pid'] for row in actual) == Counter(row['pid'] for row in validated)
        assert len({row['validation']['id'] for row in validated}) == len(expected)
        validator_hash = hashlib.sha256(inspect.getsource(ProviderValidator._check_protocol_compliance).encode()).hexdigest()
        for row in validated:
            assert row['sessionId'] == 'test-session'
            assert row['coordinatorType'] == MockCoordinator.__module__ + '.' + MockCoordinator.__qualname__
            assert row['validation']['producer'] == 'ProviderValidator._check_protocol_compliance'
            assert row['validation']['sourceSha256'] == validator_hash
        module = (source_paths['B'] / 'amplifier_module_provider_fixture' if inherited_source else provider) / '__init__.py'
        for row in mounted:
            assert row['label'] == ('B' if inherited_source else 'default'), row
            assert Path(row['moduleFile']).resolve() == module.resolve(), row
            assert row['sha256'] == hashlib.sha256(module.read_bytes()).hexdigest(), row

    async def observed_admit(target, args, guard):
        row = {'target': target, **copy.deepcopy(args)}
        report['admissions'].append(row)
        def observed_guard():
            reason = guard()
            summary = template(app, app._session(target))[1]
            directory = home / 'sessions' / target
            observations.append({'stage': 'input_admission', 'sessionId': target,
                'summary': summary, 'guardReason': reason,
                **({'agent': saved_agent(target)} if disabled_agent else {}),
                'planSource': 'effective' if (directory / 'effective-configuration.json').exists() else 'override'})
            return reason
        try:
            result = await original_admit(target, args, observed_guard)
            row['result'] = copy.deepcopy(result)
            return result
        except BaseException as exc:
            row['error'] = {'type': type(exc).__name__, 'detail': str(exc)}
            raise

    async def observed_event(kind, data):
        if kind == 'runtime.generation':
            report['generations'].append(copy.deepcopy(data))
        elif kind == 'execution.event' and data.get('kind') == 'llm':
            report['providerEvents'].append(copy.deepcopy(data))
        await original_event(kind, data)

    async def observed_dispatch(action, args=None, **kwargs):
        if material_change and kwargs.get('origin') == 'scheduler' and action == 'task.create':
            target = app._session(args['sessionId'])
            before = template(app, target)[1]
            if disabled_agent:
                directory = home / 'sessions' / target['id']
                path = directory / 'configuration.json'
                plan = json.loads(path.read_text())
                plan.setdefault('agents', {})[AGENT_NAME] = copy.deepcopy(AGENT_DEFINITION)
                path.write_text(json.dumps(plan))
                path = directory / 'control-state.json'
                state = json.loads(path.read_text())
                state['configurator']['disabled']['agents'].remove(AGENT_NAME)
                path.write_text(json.dumps(state))
            else:
                update_settings(settings_paths(target['workspace'], session_id=target['id'])['session'],
                    lambda settings: settings['sources']['modules'].update({'provider-fixture': str(source_paths['C'])}))
            report['materialChange'] = {'target': target['id'], 'before': before,
                'after': template(app, target)[1], 'injectedAt': 'before_task_create',
                **({'agent': saved_agent(target['id'])} if disabled_agent else {})}
            if disabled_agent:
                assert report['materialChange']['agent']['definitionHash'] == agent_digest(AGENT_DEFINITION)
                assert report['materialChange']['agent']['disabled'] == []
        try:
            result = await original_dispatch(action, args, **kwargs)
        except BaseException as exc:
            if kwargs.get('origin') == 'scheduler' and action == 'task.create':
                observations.append({'stage': action, 'sessionId': args['sessionId'],
                    'error': {'type': type(exc).__name__, 'detail': str(exc)},
                    **({'agent': saved_agent(args['sessionId'])} if disabled_agent else {}),
                    'summary': template(app, app._session(args['sessionId']))[1]})
            raise
        if kwargs.get('origin') == 'scheduler' and action in {'session.create', 'task.create'}:
            target = args['id'] if action == 'session.create' else args['sessionId']
            configuration, summary = template(app, app._session(target))
            # This fixture owns every value and has no credentials. Exact plans
            # are diagnostic evidence here only; production receipts keep hashes.
            observations.append({'stage': action, 'sessionId': target,
                                 'summary': summary, 'configuration': configuration,
                                 **({'agent': saved_agent(target)} if disabled_agent else {}),
                                 'planSource': 'effective' if (home / 'sessions' / target / 'effective-configuration.json').exists() else 'override',
                                 'receipt': copy.deepcopy(result['result'])})
        return result

    app.dispatch = observed_dispatch
    runtime.scheduled_input = observed_admit
    app.on_runtime_event = observed_event
    try:
        await app.dispatch('session.create', {'bundle': str(bundle), 'workspace': str(workspace),
                                             **({'selection': selection} if selection else {})})
        source_id = app._session()['id']
        if inherited_source:
            update_settings(settings_paths(workspace, session_id=source_id)['session'],
                lambda settings: settings.update(sources={'modules': {'provider-fixture': str(source_paths['B'])}}))
        if authorization == 'full-system':
            from test_full_feedback import mode
            await mode(app, app._session(source_id))
        await app.management.ensure_runtime(app._session(source_id))
        await runtime.control(source_id, 'task.get', {})
        if inherited_source or disabled_agent:
            worker = runtime.workers[source_id]
            report['preparedOwners'] = {source_id: {
                'runtimeOwnerId': worker['runtimeOwnerId'],
                'nativeWorkerPid': worker['native_worker_pid']}}
            report['calls'] = read_calls()
            # Establish what the original actually mounted before previewing
            # inheritance. Saved selectors alone are not adoption evidence.
            assert_sources()
            report['sourceMountVerifiedBeforePreview'] = True
        if disabled_agent:
            catalog = await runtime.control(source_id, 'catalog.inspect', {})
            assert catalog['agents'][AGENT_NAME] == AGENT_DEFINITION
            report['originalAgentDefinitionHash'] = agent_digest(catalog['agents'][AGENT_NAME])
            await runtime.control(source_id, 'configuration.toggle',
                {'section': 'agents', 'name': AGENT_NAME, 'enabled': False})
            await assert_agent(source_id)
            report['sourceAgent'] = saved_agent(source_id)
            # First capture the full red journey even if persistence has lost
            # this definition. The preserved-state assertion follows execution.
        source_summary = template(app, app._session(source_id))[1]
        if inherited_source:
            source_config = template(app, app._session(source_id))[0]
            assert json.loads(bundle.read_text())['providers'][0]['source'] == str(source_paths['A'])
            assert source_config['plan']['providers'][0]['source'] == str(source_paths['B'])
            assert source_config['sourceSettings'] == {'sources': {'modules': {'provider-fixture': str(source_paths['B'])}}}
            report['sourceSelection'] = {'authored': 'A', 'reviewed': 'B', 'materialChange': 'C'}
        fields = {'sessionId': source_id, **config(now[0], 'task'), 'destination': 'new_task',
                  'newTaskMaxTurns': 1, 'prompt': 'Report SCHEDULE_ADMISSION_CONTROL, then finish.', 'notificationPolicy': 'always'}
        preview = (await app.dispatch('schedule.preview', fields))['result']
        schedule = (await app.dispatch('schedule.create', {**fields, 'expectedRevision': 0,
            'previewHash': preview['previewHash']}, command_id='synthetic-schedule',
            **({'origin': 'system', 'caller_session_id': source_id} if authorization == 'full-system' else {})))['result']['schedule']
        report['authorization'] = authorization
        if authorization == 'full-system':
            assert schedule['authorization']['origin'] == 'system'
            assert schedule['authorization']['authority']['sessionId'] == source_id
            assert 'messageId' not in schedule['authorization']
        report['sourceConfiguration'] = source_summary
        destinations = []
        prior_runs = []
        for occurrence in range(2):
            now[0] = app.schedules.store.get(source_id, schedule['id'])['nextDue']
            await app.schedules.tick(); await app.schedules.tick()
            run = app.schedules.store.runs(source_id)[0]
            report['runs'] = app.schedules.store.runs(source_id)
            assert run['phase'] in {'accepted', 'running', 'completed'}, json.dumps({
                'phase': run['phase'], 'detail': run.get('detail'),
                'changed': configuration_changes(observations[-2]['summary'], observations[-1]['summary'])
                           if len(observations) >= 2 else None})
            await until(lambda: app.schedules.store.run(source_id, run['id'])['phase'] == 'completed')
            target = run['destinationSessionId']
            await until(lambda: app._session(target)['status'] == 'idle')
            assert target not in destinations and target != source_id
            destinations.append(target)
            report['expected'].append({'target': target, 'inputId': run['inputId'],
                'taskId': run['taskId'], 'taskRevision': run['taskRevision']})
            assert run['creationConfirmed'] and run['taskId']
            task = (await runtime.control(target, 'task.get', {}))['task']
            assert task['id'] == run['taskId'] and task['maxTurns'] == 1
            report['calls'] = read_calls()
            assert_execution(report)
            if inherited_source or disabled_agent:
                worker = runtime.workers[target]
                report['preparedOwners'][target] = {
                    'runtimeOwnerId': worker['runtimeOwnerId'],
                    'nativeWorkerPid': worker['native_worker_pid']}
                assert_sources()
                if disabled_agent:
                    await assert_agent(target)
                    assert_agent_states()
                    assert saved_agent(target)['definitionHash'] == agent_digest(AGENT_DEFINITION)
                for previous in prior_runs:
                    assert app.schedules.store.run(source_id, previous['id']) == previous
                prior_runs.append(copy.deepcopy(app.schedules.store.run(source_id, run['id'])))
                stages = [row for row in observations if row['sessionId'] == target]
                assert {row['stage'] for row in stages} == {'session.create', 'task.create', 'input_admission'}
                assert {row['summary']['configurationHash'] for row in stages} == {source_summary['configurationHash']}
                assert next(row for row in stages if row['stage'] == 'session.create')['planSource'] == 'override'
                assert next(row for row in stages if row['stage'] == 'task.create')['planSource'] == 'effective'
            assert any(row.get('text') == 'SCHEDULE_ADMISSION_CONTROL' for row in app._session(target)['messages'])
            before = (copy.deepcopy(report['admissions']), copy.deepcopy(report['generations']))
            await app.schedules.tick(); await app.schedules.tick()
            assert (report['admissions'], report['generations']) == before
            report['repeatTicks'].append({'occurrence': occurrence + 1, 'additionalAdmissions': 0,
                                         'additionalGenerations': 0})
            assert len(app.schedules.store.runs(source_id)) == occurrence + 1
        if inherited_source or disabled_agent:
            material_change = True
            before_execution = copy.deepcopy((report['admissions'], report['generations'], report['sourceMounts']))
            now[0] = app.schedules.store.get(source_id, schedule['id'])['nextDue']
            await app.schedules.tick(); await app.schedules.tick()
            rejected = app.schedules.store.runs(source_id)[0]
            report['materialChange']['run'] = copy.deepcopy(rejected)
            report['calls'] = read_calls()
            assert rejected['phase'] == 'skipped' and rejected['creationConfirmed'], rejected
            assert not rejected.get('taskId')
            assert (report['admissions'], report['generations'], report['sourceMounts']) == before_execution
            assert_execution(report)
            assert_sources()
            for previous in prior_runs:
                assert app.schedules.store.run(source_id, previous['id']) == previous
            comparison = rejected['destinationConfigurationComparison']
            assert comparison['before']['stage'] == 'destination_created'
            assert comparison['after']['stage'] == 'task_creation_admission'
            assert comparison['before']['configurationHash'] == report['materialChange']['before']['configurationHash']
            assert comparison['after']['configurationHash'] == report['materialChange']['after']['configurationHash']
            if disabled_agent:
                assert comparison['changedCategories'] == configuration_changes(
                    report['materialChange']['before'], report['materialChange']['after'])
                assert 'controls.configurator' in comparison['changedCategories']
                assert set(comparison['changedCategories']) <= {'controls.configurator', 'plan.agents'}
            else:
                assert comparison['changedCategories'] == ['sourceSettings']
            assert str(tmp_path) not in json.dumps(comparison)
            assert app.schedules.store.get(source_id, schedule['id'])['status'] == 'needs_review'
        assert template(app, app._session(source_id))[1] == source_summary
        assert app._session(source_id)['messages'] == []
        if disabled_agent:
            assert report['sourceAgent']['definitionHash'] == agent_digest(AGENT_DEFINITION)
            # Prove the original definition can really be restored, not merely
            # that an inspection label claims it is disabled. No agent is run.
            report['restorationProbes'] = []
            for target in [source_id, *destinations]:
                await runtime.control(target, 'configuration.toggle',
                    {'section': 'agents', 'name': AGENT_NAME, 'enabled': True})
                catalog = await runtime.control(target, 'catalog.inspect', {})
                report['restorationProbes'].append({'sessionId': target,
                    'definitionHash': agent_digest(catalog['agents'].get(AGENT_NAME))})
                assert catalog['agents'][AGENT_NAME] == AGENT_DEFINITION
                await runtime.control(target, 'configuration.toggle',
                    {'section': 'agents', 'name': AGENT_NAME, 'enabled': False})
                await assert_agent(target)
            assert template(app, app._session(source_id))[1] == source_summary
        completed = True
    except BaseException as exc:
        report['failure'] = {'type': type(exc).__name__, 'detail': str(exc)}
        raise
    finally:
        if source_id:
            report['runs'] = app.schedules.store.runs(source_id)
        try:
            await app.close()
            report['shutdown'] = 'completed'
            # Naming cleanup drains background calls. Check the final complete
            # observations too, including anything arriving during shutdown.
            report['calls'] = read_calls()
            if completed:
                assert_execution(report)
                assert len(report['expected']) == 2
                assert_fault_controls(report)
                if disabled_agent:
                    assert_agent_states()
                    for mutation in ('lost_definition', 'enabled_during_execution', 'enabled_after_task_creation',
                                     'extra_execution_witness', 'wrong_worker_pid', 'misbound_worker_pid'):
                        bad = copy.deepcopy(report['agentStates'])
                        row = next(row for row in bad if row['stage'] == 'execution_begin')
                        if mutation == 'lost_definition':
                            row['definitionHashes'] = []
                        elif mutation == 'enabled_during_execution':
                            row['available'] = True
                        elif mutation == 'enabled_after_task_creation':
                            row = next(row for row in bad if row['stage'] == 'control:task.create')
                            row.update(available=True, disabled=[], disabledHash=agent_digest([]))
                        elif mutation == 'extra_execution_witness':
                            bad.append(copy.deepcopy(row))
                        elif mutation == 'misbound_worker_pid':
                            for item in bad:
                                if item['sessionId'] == row['sessionId']:
                                    item['pid'] = -1
                        else:
                            row['pid'] = -1
                        with pytest.raises(AssertionError):
                            assert_agent_states(bad)
                        report['negativeControls'].append(mutation)
                if inherited_source or disabled_agent:
                    assert_sources()
                    for mutation in ('extra_validation_mount', 'missing_validation_binding', 'wrong_source',
                                     'wrong_source_path', 'wrong_source_hash', 'wrong_native_owner'):
                        bad = copy.deepcopy(report['sourceMounts'])
                        if mutation == 'extra_validation_mount':
                            bad.append(copy.deepcopy(next(row for row in bad if row['validation'])))
                        elif mutation == 'missing_validation_binding':
                            next(row for row in bad if row['validation'])['validation'] = None
                        elif mutation == 'wrong_source':
                            bad[-1]['label'] = 'A'
                        elif mutation == 'wrong_source_path':
                            bad[-1]['moduleFile'] = str(tmp_path / 'unrelated-module.py')
                        elif mutation == 'wrong_source_hash':
                            bad[-1]['sha256'] = '0' * 64
                        else:
                            # Keep the validator/actual pair internally sound;
                            # only the independently captured native owner differs.
                            old_pid = next(row for row in bad if row['validation'] is None)['pid']
                            foreign_pid = max(row['pid'] for row in bad) + 1
                            for row in bad:
                                if row['pid'] == old_pid:
                                    row['pid'] = foreign_pid
                        with pytest.raises(AssertionError):
                            assert_sources(bad)
                        report['negativeControls'].append(mutation)
                report['verified'] = True
        except BaseException as exc:
            report['shutdownOrFinalCheckFailure'] = {'type': type(exc).__name__, 'detail': str(exc)}
            raise
        finally:
            report['calls'] = read_calls()
            artifacts = os.environ.get('AMPLIFIER_TEST_ARTIFACTS')
            if artifacts:
                path = Path(artifacts) / ('schedule-prepared-' + ('disabled-agent' if disabled_agent else 'source-inheritance' if inherited_source else 'pinned' if selection else 'default')
                    + ('-full-system' if authorization == 'full-system' else '') + '.json')
                path.write_text(json.dumps(report, indent=2))


async def _file_access_schedule_fixture(tmp_path, monkeypatch):
    import amplifier_module_context_simple as context
    import amplifier_module_hook_context_intelligence as capture
    import amplifier_module_loop_live as loop
    import amplifier_module_tool_filesystem as tool_filesystem

    shared, workspace, home = (tmp_path / name for name in ('shared', 'workspace', 'app'))
    extra_dir = tmp_path / 'journal-extra'
    denied_dir = tmp_path / 'journal-denied'
    for folder in (shared, workspace, extra_dir, denied_dir):
        folder.mkdir()
    monkeypatch.setenv('AMPLIFIER_HOME', str(shared))
    monkeypatch.setenv('AMPLIFIER_WEB_HOME', str(home))
    monkeypatch.setenv('AMPLIFIER_RUNTIME_IMMUTABLE', '1')
    monkeypatch.setenv('AMPLIFIER_UNIFIED_IMPORT_HOME', str(tmp_path / 'legacy'))
    monkeypatch.setenv('AMPLIFIER_SESSION_STATE_HOME', str(tmp_path / 'ownership'))
    monkeypatch.setenv('AMPLIFIER_CONTEXT_INTELLIGENCE_BASE_PATH', str(tmp_path / 'capture'))
    producer_events = tmp_path / 'producer-observations.jsonl'
    monkeypatch.setenv('SCHEDULE_FIXTURE_OBSERVATIONS', str(producer_events))
    (tmp_path / 'schedule_observer.py').write_text(OBSERVER)
    launcher = tmp_path / 'observed_worker.py'
    launcher.write_text(
        "import asyncio\nfrom schedule_observer import install\ninstall()\n"
        "from amplifier_web.runtime_worker import Worker, configure_protocol\n"
        "configure_protocol()\nasyncio.run(Worker().run())\n"
    )
    modules = {name: str(Path(module.__file__).parent) for name, module in (
        ('loop-live', loop), ('context-simple', context),
        ('hook-context-intelligence', capture), ('tool-filesystem', tool_filesystem))}
    (shared / 'settings.yaml').write_text(json.dumps({
        'bundle': {'app': []},
        'web_bundles': {'excluded': list(DEFAULT_BEHAVIORS)},
        'sources': {'modules': modules},
    }))
    provider = tmp_path / 'provider' / 'amplifier_module_provider_fixture'
    provider.mkdir(parents=True)
    (provider / '__init__.py').write_text(PROVIDER)
    search_tool = tmp_path / 'tool_search' / 'amplifier_module_tool_search'
    search_tool.mkdir(parents=True)
    (search_tool / '__init__.py').write_text(
        "__amplifier_module_type__ = 'tool'\n"
        "class SearchTool:\n"
        "    def __init__(self, name, config):\n"
        "        self.name = name\n"
        "        self.description = f'Fixture {name} tool'\n"
        "        self.config = config\n"
        "        self.input_schema = {'type': 'object', 'properties': {}}\n"
        "    async def execute(self, input):\n"
        "        return {'ok': True}\n"
        "async def mount(coordinator, config=None):\n"
        "    cfg = config or {}\n"
        "    await coordinator.mount('tools', SearchTool('grep', cfg.get('grep', cfg)), name='grep')\n"
        "    await coordinator.mount('tools', SearchTool('glob', cfg.get('glob', cfg)), name='glob')\n"
        "    return None\n"
    )
    calls = tmp_path / 'calls.jsonl'
    fs_decl = {'module': 'tool-filesystem', 'source': modules['tool-filesystem'], 'config': {}}
    search_decl = {'module': 'tool-search', 'source': str(search_tool.parent), 'config': {}}
    bundle = tmp_path / 'bundle.yaml'
    bundle.write_text(json.dumps({
        'bundle': {'name': 'schedule-file-access-fixture'},
        'session': {
            'orchestrator': {'module': 'loop-live', 'config': {'use_streaming': False, 'max_iterations': 1}},
            'context': {'module': 'context-simple', 'source': modules['context-simple']},
        },
        'providers': [{'module': 'provider-fixture', 'source': str(provider.parent), 'config': {'calls': str(calls)}}],
        'tools': [copy.deepcopy(fs_decl), copy.deepcopy(search_decl)],
        'agents': {
            'journal-helper': {
                'description': 'Journal helper with filesystem and search access',
                'instruction': 'Assist with daily journal entries.',
                'tools': [copy.deepcopy(fs_decl), copy.deepcopy(search_decl)],
            },
        },
    }))
    command = [sys.executable, str(launcher)]
    monkeypatch.setattr(RuntimeManager, '_command', lambda self, *a, **kw: list(self.command or command))
    runtime = RuntimeManager(command=command, startup_timeout=45, retention={'prewarm_on_select': False})
    app = AppService(home, runtime=runtime, workspace=workspace)
    app.management = Management(app)
    runtime.app_bridge, runtime.home = app.app_bridge, home
    now = [1800000000.0]
    app.schedules.clock = lambda: now[0]
    return app, runtime, now, bundle, workspace, extra_dir, denied_dir, shared, home


@pytest.mark.parametrize('scenario', [
    'managed_default_policy',
    'managed_global_write_policy',
    'source_session_write_override',
    'idle_source_full_access_policy',
])
async def test_destination_file_access_policy_passes_admission(tmp_path, monkeypatch, scenario):
    managed = scenario in {'managed_default_policy', 'managed_global_write_policy'}
    app, runtime, now, bundle, workspace, extra_dir, denied_dir, shared, home = await _file_access_schedule_fixture(
        tmp_path, monkeypatch)
    try:
        if scenario == 'managed_global_write_policy':
            update_settings(shared / 'settings.yaml', lambda s: s.setdefault('overrides', {}).setdefault(
                'tool-filesystem', {}).setdefault('config', {}).update(allowed_write_paths=[str(extra_dir)]))
        elif scenario == 'source_session_write_override':
            update_settings(shared / 'settings.yaml', lambda s: s.setdefault('overrides', {}).setdefault(
                'tool-filesystem', {}).setdefault('config', {}).update(
                allowed_write_paths=[], denied_write_paths=[str(denied_dir)]))

        create_args = {'bundle': str(bundle), **({'location': {'kind': 'managed'}} if managed else {'workspace': str(workspace)})}
        await app.dispatch('session.create', create_args)
        source_id = app._session()['id']
        source_workspace = Path(app._session(source_id)['workspace']).resolve()

        if scenario == 'managed_default_policy':
            # Exercise real restrict_search grep/glob allowlist and denial rebinding across managed destinations.
            update_settings(settings_paths(source_workspace, session_id=source_id, global_only=True)['session'],
                lambda s: s.setdefault('overrides', {}).setdefault('tool-search', {}).setdefault('config', {}).update(
                    allowed_paths=str(source_workspace),
                    grep={'denied_paths': str(source_workspace / 'secret')},
                    glob={'denied_paths': [str(source_workspace / 'secret')]}))
        elif scenario == 'source_session_write_override':
            update_settings(settings_paths(workspace, session_id=source_id)['session'], lambda s: s.setdefault(
                'overrides', {}).setdefault('tool-filesystem', {}).setdefault('config', {}).update(
                allowed_write_paths=[str(extra_dir)]))

        await app.management.ensure_runtime(app._session(source_id))
        await runtime.control(source_id, 'task.get', {})

        if scenario == 'idle_source_full_access_policy':
            await runtime.stop(source_id)
            from test_full_feedback import mode
            await mode(app, app._session(source_id))

        fields = {'sessionId': source_id, **config(now[0], 'task'), 'destination': 'new_task',
                  'newTaskMaxTurns': 1, 'prompt': 'Report SCHEDULE_ADMISSION_CONTROL, then finish.',
                  'notificationPolicy': 'always'}
        preview = (await app.dispatch('schedule.preview', fields))['result']
        schedule = (await app.dispatch('schedule.create', {
            **fields, 'expectedRevision': 0, 'previewHash': preview['previewHash']},
            command_id=f'schedule-{scenario}'))['result']['schedule']

        destinations = []
        seen_runs = set()
        for occurrence in range(2):
            due = app.schedules.store.get(source_id, schedule['id'])['nextDue']
            assert due is not None and due > now[0]
            now[0] = due
            await app.schedules.tick()
            await app.schedules.tick()
            new_runs = [row for row in app.schedules.store.runs(source_id) if row['id'] not in seen_runs]
            assert len(new_runs) == 1, (occurrence, app.schedules.store.runs(source_id))
            run = new_runs[0]
            seen_runs.add(run['id'])
            assert run['phase'] in {'accepted', 'running', 'completed'}, run
            assert app.schedules.store.get(source_id, schedule['id'])['status'] == 'active'
            await until(lambda rid=run['id']: app.schedules.store.run(source_id, rid)['phase'] == 'completed')
            run = app.schedules.store.run(source_id, run['id'])
            target_id = run['destinationSessionId']
            await until(lambda tid=target_id: app._session(tid)['status'] == 'idle')
            assert run['creationConfirmed'] and run['taskId']
            assert any(row.get('text') == 'SCHEDULE_ADMISSION_CONTROL' for row in app._session(target_id)['messages'])
            destinations.append(target_id)

            effective_path = home / 'sessions' / target_id / 'effective-configuration.json'
            assert effective_path.exists()
            effective = json.loads(effective_path.read_text())
            root_fs = next(t for t in effective['tools'] if t.get('module') == 'tool-filesystem')['config']
            agent_fs = next(t for t in effective['agents']['journal-helper']['tools'] if t.get('module') == 'tool-filesystem')['config']
            root_search = next(t for t in effective['tools'] if t.get('module') == 'tool-search')['config']
            agent_search = next(t for t in effective['agents']['journal-helper']['tools'] if t.get('module') == 'tool-search')['config']
            target_workspace = Path(app._session(target_id)['workspace']).resolve()

            if scenario == 'managed_default_policy':
                assert target_workspace != source_workspace
                expected_paths = [str(target_workspace)]
                expected_secret = [str(source_workspace / 'secret'), str(target_workspace / 'secret')]
                assert root_fs['allowed_write_paths'] == expected_paths
                assert agent_fs['allowed_write_paths'] == expected_paths
                assert str(source_workspace) not in root_fs['allowed_write_paths']
                for search_cfg in (root_search, agent_search):
                    assert search_cfg['allowed_paths'] == expected_paths
                    assert search_cfg['grep']['allowed_paths'] == expected_paths
                    assert search_cfg['glob']['allowed_paths'] == expected_paths
                    assert search_cfg['grep']['denied_paths'] == expected_secret
                    assert search_cfg['glob']['denied_paths'] == expected_secret
                    assert str(source_workspace) not in json.dumps({
                        'allowed_paths': search_cfg['allowed_paths'],
                        'grep_allowed': search_cfg['grep']['allowed_paths'],
                        'glob_allowed': search_cfg['glob']['allowed_paths'],
                    })
            elif scenario == 'managed_global_write_policy':
                assert target_workspace != source_workspace
                expected_paths = [str(target_workspace), str(extra_dir.resolve())]
                assert root_fs['allowed_write_paths'] == expected_paths
                assert agent_fs['allowed_write_paths'] == expected_paths
                assert str(source_workspace) not in root_fs['allowed_write_paths']
            elif scenario == 'source_session_write_override':
                assert root_fs['allowed_write_paths'] == [str(workspace.resolve())]
                assert agent_fs['allowed_write_paths'] == [str(workspace.resolve())]
                assert root_fs['denied_write_paths'] == [str(denied_dir.resolve())]
                assert agent_fs['denied_write_paths'] == [str(denied_dir.resolve())]
            else:
                assert root_fs['allowed_write_paths'] == ['/']
                assert agent_fs['allowed_write_paths'] == ['/']

        assert len(set(destinations)) == 2
        if managed:
            workspaces = {Path(app._session(tid)['workspace']).resolve() for tid in destinations}
            assert len(workspaces) == 2 and source_workspace not in workspaces
    finally:
        await app.close()


@pytest.mark.parametrize('drift', [
    'plan_tools_mutation',
    'plan_agents_mutation',
    'out_of_band_policy_change',
    'access_mode_flip_to_full',
    'post_mount_effective_tamper',
])
async def test_genuine_plan_tools_and_agents_drift_refuses_admission(tmp_path, monkeypatch, drift):
    app, runtime, now, bundle, workspace, extra_dir, denied_dir, shared, home = await _file_access_schedule_fixture(
        tmp_path, monkeypatch)
    try:
        await app.dispatch('session.create', {'bundle': str(bundle), 'workspace': str(workspace)})
        source_id = app._session()['id']
        await app.management.ensure_runtime(app._session(source_id))
        await runtime.control(source_id, 'task.get', {})

        fields = {'sessionId': source_id, **config(now[0], 'task'), 'destination': 'new_task',
                  'newTaskMaxTurns': 1, 'prompt': 'Report SCHEDULE_ADMISSION_CONTROL, then finish.',
                  'notificationPolicy': 'always'}
        preview = (await app.dispatch('schedule.preview', fields))['result']
        schedule = (await app.dispatch('schedule.create', {
            **fields, 'expectedRevision': 0, 'previewHash': preview['previewHash']},
            command_id=f'schedule-drift-{drift}'))['result']['schedule']

        original_dispatch = app.dispatch
        original_control = runtime.control

        async def inject_pre_task_drift(action, args=None, **kwargs):
            if kwargs.get('origin') == 'scheduler' and action == 'task.create':
                target_id = args['sessionId']
                cfg_path = home / 'sessions' / target_id / 'configuration.json'
                if drift == 'plan_tools_mutation':
                    plan = json.loads(cfg_path.read_text())
                    fs = next(t for t in plan['tools'] if t.get('module') == 'tool-filesystem')
                    fs.setdefault('config', {})['allowed_write_paths'] = [str(workspace.resolve()), str(extra_dir.resolve())]
                    cfg_path.write_text(json.dumps(plan))
                elif drift == 'plan_agents_mutation':
                    plan = json.loads(cfg_path.read_text())
                    plan['agents']['journal-helper']['instruction'] = 'Unauthorized drifted agent instruction.'
                    cfg_path.write_text(json.dumps(plan))
                elif drift == 'out_of_band_policy_change':
                    update_settings(shared / 'settings.yaml', lambda s: s.setdefault('overrides', {}).setdefault(
                        'tool-filesystem', {}).setdefault('config', {}).update(
                        denied_write_paths=[str(denied_dir.resolve())]))
                elif drift == 'access_mode_flip_to_full':
                    from test_full_feedback import mode
                    await mode(app, app._session(target_id))
            return await original_dispatch(action, args, **kwargs)

        async def inject_post_mount_drift(identity, operation, args, *, guard=None):
            if drift == 'post_mount_effective_tamper' and operation == 'task.create':
                eff_path = home / 'sessions' / identity / 'effective-configuration.json'
                assert eff_path.exists()
                plan = json.loads(eff_path.read_text())
                fs = next(t for t in plan['tools'] if t.get('module') == 'tool-filesystem')
                fs['config']['allowed_write_paths'] = [str(workspace.resolve()), str(extra_dir.resolve())]
                plan['agents']['journal-helper']['instruction'] = 'Post-mount tampered agent.'
                eff_path.write_text(json.dumps(plan))
            return await original_control(identity, operation, args, guard=guard)

        app.dispatch = inject_pre_task_drift
        runtime.control = inject_post_mount_drift

        now[0] = app.schedules.store.get(source_id, schedule['id'])['nextDue']
        await app.schedules.tick()
        await app.schedules.tick()
        rejected = app.schedules.store.runs(source_id)[0]
        assert rejected['phase'] == 'skipped' and rejected['creationConfirmed'], rejected
        assert not rejected.get('taskId')
        assert app.schedules.store.get(source_id, schedule['id'])['status'] == 'needs_review'
        comparison = rejected['destinationConfigurationComparison']
        assert comparison['before']['stage'] == 'destination_created'
        assert comparison['after']['stage'] == 'task_creation_admission'
        assert comparison['before']['configurationHash'] != comparison['after']['configurationHash']
        expected_categories = {
            'plan_tools_mutation': ['plan.tools'],
            'plan_agents_mutation': ['plan.agents'],
            'out_of_band_policy_change': ['plan.agents', 'plan.tools'],
            'access_mode_flip_to_full': ['plan.agents', 'plan.tools'],
            'post_mount_effective_tamper': ['plan.agents', 'plan.tools'],
        }[drift]
        assert comparison['changedCategories'] == expected_categories
    finally:
        await app.close()
