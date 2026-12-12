"""Exercise the included task journal with a synthetic chat and no guest."""
import json
import os
from types import SimpleNamespace

import pytest

from amplifier_web import sandbox_environment_worker as worker, sandbox_environments as sandbox
from amplifier_web.execution_events import CALL_PURPOSE
from amplifier_web.host.session import SelectedProvider
from amplifier_web.runtime_controls import RuntimeControls
from amplifier_web.service import AppError
from test_configuration_authority import app
from test_sandbox_environments import act, backend, start
from test_task_environments import scope

pytestmark = pytest.mark.skipif(os.name != 'posix', reason='Prepared automation is POSIX-only.')


@pytest.fixture
def task(app, backend, monkeypatch):
    pytest.importorskip('sandbox_computer')
    from sandbox_computer import lib
    from sandbox_computer.capabilities.tasks import tasks
    from amplifier_core.models import ProviderInfo

    for key in ('installationId', 'commit', 'python'):
        backend.config.pop(key)
    backend.config['sandboxPackage'] = worker.included_contract()
    monkeypatch.setattr(sandbox, 'engine_prefix', lambda home: None)
    monkeypatch.setattr(lib, 'inspect', backend.lib.inspect)
    guest = SimpleNamespace(generation=2)
    monkeypatch.setattr(tasks.Store, 'instance', lambda store, identity: guest)
    monkeypatch.setattr(tasks, '_owned', lambda *a, **kw: guest)
    monkeypatch.setattr(tasks, '_ready', lambda *a, **kw: guest)
    job = SimpleNamespace(commands=[], requests=[], observed=[], timed_out=False, answers=[
        {'done': False, 'summary': 'Read greeting', 'commands': [['echo', 'hello']]},
        {'done': True, 'summary': 'Received greeting', 'commands': []}])

    def execute(identity, argv, owner, timeout, generation, root):
        job.commands.append((identity, argv, owner, generation))
        return SimpleNamespace(exit_code=0, timed_out=job.timed_out,
            model_dump=lambda mode: {'stdout':'guest greeting', 'stderr':''})
    monkeypatch.setattr(tasks, 'execute', execute)

    async def complete(request, **kwargs):
        job.requests.append((request, kwargs, CALL_PURPOSE.get()))
        answer = job.answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return SimpleNamespace(content=[SimpleNamespace(type='text', text=json.dumps(answer))])
    original = SimpleNamespace(complete=complete, get_info=lambda:ProviderInfo(
        id='configured', display_name='Configured', defaults={'model':'fallback'}))
    selected = SelectedProvider(original, {'model':'chosen', 'effort':'high', 'max_output_tokens':16000})
    def observe(provider):
        job.observed.append(provider)
        return provider
    coordinator = SimpleNamespace(get=lambda name:SimpleNamespace(root_provider=selected)
        if name=='orchestrator' else {}, get_capability=lambda name:
        observe if name=='web.provider_observe' else None)

    async def control(sid, operation, args, *, guard):
        assert sid == scope(app)['sessionId'] and operation == 'sandbox.step'
        guard()
        return await RuntimeControls.perform(SimpleNamespace(coordinator=coordinator), operation, args)
    app.runtime.control = control
    return job


async def test_chat_task_uses_selected_connection_and_retained_sdk_result(app, backend, task):
    row = (await start(app))['resource']
    run = await act(app, row, 'execute', 'task', objective='Check greeting')
    assert run['request']['state'] == 'completed', run
    result = run['request']['result']['result']
    assert result == dict(taskId=result['taskId'], outcome='model-assessed', turns=2,
                          commands=1, summary='Received greeting')
    assert task.commands == [('sb-original', ['echo','hello'], backend.lib.value['owner'], 2)]
    assert 'guest greeting' in task.requests[1][0].messages[-1].content
    assert 'guest greeting' not in str(run)
    assert (await act(app, row, 'execute', 'task', objective='Check greeting'))['request'] == run['request']
    assert len(task.commands) == 1 and len(task.requests) == len(task.observed) == 2
    for request, kwargs, purpose in task.requests:
        assert request.tools == [] and request.max_output_tokens == 4096
        assert request.model == 'chosen' and kwargs['reasoning_effort'] == 'high'
        assert request.response_format.json_schema['title'] == 'GuestStep'
        assert purpose['purpose'] == 'sandbox'


@pytest.mark.parametrize('answer', [RuntimeError('private-provider-details'),
    {'summary':'not verified','done':True,'commands':[]}, {'commands':['invalid']}])
async def test_failed_step_never_issues_an_unvalidated_command(app, task, answer):
    row = (await start(app))['resource']
    task.answers = [answer]
    result = await act(app, row, 'execute', 'bad-step', objective='Check greeting')
    assert result['request']['state'] == 'failed'
    assert not task.commands and 'private-provider-details' not in str(result)


async def test_unknown_guest_command_cannot_be_repeated(app, task):
    task.timed_out = True
    row = (await start(app))['resource']
    result = await act(app, row, 'execute', 'timeout', objective='Check greeting')
    assert result['request']['state'] == 'outcome_unknown'
    other = await act(app, result['resource'], 'execute', 'new', objective='Check greeting')
    assert other['request']['state'] == 'failed'
    assert len(task.commands) == len(task.requests) == 1


async def test_generation_change_prevents_model_call(app, backend, task):
    row = (await start(app))['resource']
    backend.lib.value['generation'] += 1
    result = await act(app, row, 'execute', 'changed', objective='Check greeting')
    assert result['request']['state'] == 'failed'
    assert not task.requests


async def test_managed_interpreter_cannot_request_chat_model(app, backend):
    row = (await start(app))['resource']
    with pytest.raises(AppError, match='offline automation'):
        await act(app, row, 'execute', 'missing', objective='Check greeting')


@pytest.mark.parametrize('extra', [dict(argv=['echo']), dict(command='echo'), dict(timeoutSeconds=1)])
async def test_objective_is_a_distinct_execution_choice(app, task, extra):
    row = (await start(app))['resource']
    with pytest.raises(AppError):
        await act(app, row, 'execute', 'mixed', objective='Check greeting', **extra)
    assert not task.requests


async def test_model_step_is_not_a_public_runtime_action(app):
    with pytest.raises(AppError, match='Sandbox'):
        await app.dispatch('runtime.control', {'sessionId': scope(app)['sessionId'],
                                             'operation':'sandbox.step', 'arguments':{}})


async def test_interrupted_chat_drops_late_answer_before_guest_command(app, task):
    row = (await start(app))['resource']
    call = app.runtime.control
    async def interrupted(sid, *args, **kwargs):
        answer = await call(sid, *args, **kwargs)
        app._session(sid)['interruptionRevision'] = 12345
        return answer
    app.runtime.control = interrupted
    result = await act(app, row, 'execute', 'interrupted', objective='Check greeting')
    assert result['request']['state'] == 'failed'
    assert len(task.requests) == 1 and not task.commands


@pytest.mark.parametrize('selection', [dict(network='shared'), dict(profile='installer')])
async def test_other_guest_profiles_cannot_use_model(selection):
    with pytest.raises(ValueError, match='offline automation'):
        sandbox.require_task({'sandboxPackage':worker.included_contract(),
            'sandbox': {'network':'none', 'profile':'automation', **selection}}, {'objective':'Test'})


@pytest.mark.parametrize('request_args,expected', [({'objective':'Test'}, None), ({'argv':['echo']}, 60)])
async def test_task_wait_uses_owners_deadlines(monkeypatch, request_args, expected):
    from amplifier_web import runtime_worker
    agent = runtime_worker.Worker()
    agent.runtime = SimpleNamespace(generation={'id':'generation'})
    monkeypatch.setattr(runtime_worker, 'publish', lambda row: None)
    async def wait(future, timeout):
        assert timeout == expected
        future.set_result('received')
        return await future
    monkeypatch.setattr(runtime_worker.asyncio, 'wait_for', wait)
    assert await agent.bridge('dispatch', {'action':'workspace.environments.execute',
                                          'args':request_args}) == 'received'
