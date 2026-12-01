"""Opt-in model + real child check of standalone controls and public execution accounting."""
import asyncio
import argparse
import json
import os
from pathlib import Path
import sys
import tempfile


async def main():
    parser=argparse.ArgumentParser()
    parser.add_argument('--workspace',required=True)
    parser.add_argument('--bundle',default='anchors-amp-dev')
    parser.add_argument('--report',required=True)
    parser.add_argument('--pause-resume', action='store_true',
                        help='Two isolated POSIX DTU real-provider process checks; synthetic runtime receipts')
    parser.add_argument('--isolation-root', type=Path)
    parser.add_argument('--model', default='gpt-6.2-sol')
    args=parser.parse_args()
    if args.pause_resume:
        return await suspension_smoke(args)
    from amplifier_web.service import AppService
    from amplifier_web.runtime import RuntimeManager
    with tempfile.TemporaryDirectory(prefix='amplifier-controls-check-') as folder:
        service=AppService(Path(folder),workspace=args.workspace)
        manager=RuntimeManager(service.app_bridge)
        service.runtime=manager
        await service.dispatch('session.create',{'title':'Runtime controls integration check','bundle':args.bundle})
        sid=service.state['selectedSessionId']
        print('ISOLATED_SESSION',sid,flush=True)
        queue=service.subscribe()
        try:
            session=service._session(sid)
            await manager.start(session,service.on_runtime_event)
            configured=await manager.control(sid,'configuration.inspect')
            resources=await manager.control(sid,'configuration.exportResources')
            print('CONFIGURATION',json.dumps({'moduleCount':len(configured['modules']),
                'agents':len(configured['plan'].get('agents',{})),'resources':len(resources['context']),
                'namespaces':len(resources['namespaces']),'warnings':resources['warnings']}),flush=True)
            await service.dispatch('conversation.send',{'text':'This is one bounded integration test. First use app_control list_actions exactly once. Then delegate exactly one task to foundation:explorer: use bash pwd exactly once, report the working directory, and do not edit anything or inspect other files. Wait for that worker to finish, then report its directory and say TELEMETRY_OK. Do not spawn any other agents.'},command_id='runtime-controls-smoke')
            previous=None
            async with asyncio.timeout(600):
                while True:
                    session=service._session(sid)
                    nodes=session.get('execution',{}).get('nodes',[])
                    summary=(session['status'],session.get('activity',{}).get('label'),len(nodes),len(session['messages']))
                    if summary != previous:
                        print(json.dumps(summary),flush=True)
                        previous=summary
                    if session['status']=='error':
                        raise RuntimeError(session.get('error'))
                    if session['status']=='idle' and len(session['messages'])>1:
                        break
                    await queue.get()
            usage=await manager.control(sid,'usage.inspect')
            nodes=session['execution']['nodes']
            Path(args.report).write_text(json.dumps({'sessionId':sid,'execution':session['execution'],
                'runtimeUsage':usage,'response':session['messages'][-1]['text']},indent=2))
            children=[row for row in nodes if row['kind']=='worker' and row['sessionId']!=sid]
            assert len(children)==1, 'Expected one real child execution node'
            child=children[0]
            parent=next(row for row in nodes if row['id']==child['parentId'])
            assert parent['kind']=='tool' and parent['label']=='delegate'
            assert any(row['kind']=='tool' and row['label']=='bash' and row['parentId']==child['id'] for row in nodes)
            calls=[row for row in nodes if row['kind']=='llm' and row.get('phase')=='completed']
            assert calls and all(row.get('usage',{}).get('totalTokens',0)>0 for row in calls)
            assert any(row['sessionId']==sid for row in calls)
            assert any(row['sessionId']==child['sessionId'] for row in calls)
            total=sum(row['usage']['totalTokens'] for row in calls)
            assert session['execution']['aggregateUsage']['totalTokens']==total
            assert usage['usage']['totalTokens']==total
            assert sum(turn['aggregateUsage']['totalTokens'] for turn in session['execution']['turns'])==total
            report={'sessionId':sid,'standalone':session.get('runtimeReport',{}).get('standalone'),
                    'execution':session['execution'],'response':session['messages'][-1]['text'],
                    'configuration':{'moduleCount':len(configured['modules']),'resourceCount':len(resources['context']),
                                     'namespaceCount':len(resources['namespaces']),'warnings':resources['warnings']}}
            Path(args.report).write_text(json.dumps(report,indent=2))
            print('TELEMETRY_SMOKE_PASS',json.dumps({'calls':len(calls),'tokens':total,
                'pricedCalls':sum('costUsd' in row.get('usage',{}) for row in calls),'report':args.report}),flush=True)
        finally:
            service.unsubscribe(queue)
            await service.close()

def isolated_homes(root):
    """Fail before imports/model use unless all mutable homes belong to this run."""
    import pwd
    root = Path(root).resolve(strict=True)
    names = ('HOME', 'AMPLIFIER_HOME', 'AMPLIFIER_WEB_HOME',
             'AMPLIFIER_SESSION_STATE_HOME', 'AMPLIFIER_TERMINAL_HOME')
    for name in names:
        value = os.environ.get(name)
        if not value or not Path(value).resolve().is_relative_to(root):
            raise ValueError(f'{name} must be inside the isolated smoke root')
    if not Path(pwd.getpwuid(os.getuid()).pw_dir).resolve().is_relative_to(root):
        raise ValueError('The test account home must belong to the isolated smoke root')
    if os.environ.get('OPENAI_BASE_URL'):
        raise ValueError('This smoke uses the ordinary official OpenAI endpoint')
    for name in ('AMPLIFIER_UNIFIED_RELEASE', 'AMPLIFIER_SOURCE_STORE',
                 'AMPLIFIER_RUNTIME_IMMUTABLE', 'AMPLIFIER_CONSUMER_BUNDLE',
                 'AMPLIFIER_CONSUMER_BUNDLE_SHA256'):
        if os.environ.get(name):
            raise ValueError(f'{name} must not select an outside installation')
    return root


def suspension_fixture():
    """Reuse the maintained real Unified child/persistence fixture, not another owner."""
    import importlib.util
    path = Path(__file__).resolve().parents[1] / 'tests/test_host_children_suspension.py'
    spec = importlib.util.spec_from_file_location('native_controls_smoke_fixture', path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class LiveProvider:
    """Real provider with an explicit post-response delivery barrier for one call.

    No synthetic response, automatic retry or hidden replacement request. The
    barrier only lets the driver request Pause before native tool execution.
    """
    name = 'fixture'

    def __init__(self, model, *, hold=False):
        from amplifier_module_provider_openai import OpenAIProvider
        from openai import AsyncOpenAI
        self.client = AsyncOpenAI(max_retries=0, timeout=90)
        self.provider = OpenAIProvider(config={'default_model': model,
            'max_output_tokens': 1200, 'reasoning_effort': 'low', 'auto_continue': False},
            client=self.client)
        self.config = self.provider.config
        self.hold, self.waiting = hold, False
        self.gate = asyncio.Event()
        self.calls = []

    def get_info(self):
        return self.provider.get_info()

    def parse_tool_calls(self, response):
        return self.provider.parse_tool_calls(response)

    async def complete(self, request, **kwargs):
        if len(self.calls) >= 8:
            raise RuntimeError('The bounded smoke provider call limit was reached')
        row = {'index': len(self.calls) + 1, 'returned': False,
               'steeringPresent': 'PRESERVE_STEERING' in str(request.messages)}
        self.calls.append(row)
        response = await self.provider.complete(request, **kwargs)
        row.update(returned=True, toolCalls=[{'id': call.id, 'name': call.name}
            for call in response.tool_calls or []],
            usage=response.usage.model_dump(mode='json') if response.usage else None)
        if self.hold and len(self.calls) == 1:
            self.waiting = True
            await self.gate.wait()
            self.waiting = False
        return response


async def suspension_worker(home, case, model):
    """Existing native owners behind RuntimeManager's ordinary process transport."""
    import pytest
    from amplifier_module_loop_live.job_store import JobStore
    from amplifier_module_loop_live.runtime import Input
    from amplifier_web import execution_suspension as saved
    from amplifier_web.runtime_controls import RuntimeControls
    from amplifier_web.runtime_worker import Worker, configure_protocol, publish, publish_process_identity
    fixture = suspension_fixture()
    configure_protocol()
    home = Path(home)
    patched = pytest.MonkeyPatch()
    state = fixture.fixture.__wrapped__(home, patched)
    parent_provider = LiveProvider(model, hold=case == 'root')
    child_provider = LiveProvider(model, hold=case == 'child')
    state.provider = child_provider
    current = await fixture.start(state)
    if current.owner.record:
        parent_provider.hold = child_provider.hold = False
    current.owner.binding = saved.runtime_binding(state.home, 'a' * 32, 'a' * 32)
    coordinator = current.parent.coordinator
    await coordinator.mount('providers', parent_provider, name='fixture')
    ledger = JobStore(state.store.directory(current.parent.session_id) / 'live-jobs')
    async def checkpoint(status='in_progress'):
        current.held.check()
        return state.store.save(current.parent.session_id,
            await coordinator.get('context').get_messages(), {'status': status},
            preserve_system=status == 'paused')
    current.owner.history_checkpoint = checkpoint
    for key, value in {'live.runtime': current.runtime, 'live.jobs': ledger,
            'live.checkpoint': checkpoint, 'execution.suspension': current.owner,
            'execution.resume': current.owner.claim, 'live.suspend': current.owner.suspend}.items():
        coordinator.register_capability(key, value)
    if current.owner.record:
        await coordinator.get('context').set_messages(state.store.load(current.parent.session_id)[0])
        coordinator.register_capability('live.suspended_execution', current.owner.record['envelope'])
    observer = Worker()
    observer.session, observer.runtime, observer.suspension = current.parent, current.runtime, current.owner
    current.runtime.observer = observer.observe
    controls = RuntimeControls(current.parent, current.runtime)
    current.task = asyncio.create_task(current.parent.execute(''))
    await current.runtime.wait_for(lambda e: e['type'] == 'session.ready', 5)
    publish_process_identity()
    publish({'type': 'runtime.ready', 'sessionId': current.parent.session_id,
             'capabilities': {'execution.suspension': True}})

    def snapshot():
        return {'pid': os.getpid(), 'generation': current.runtime.generation,
                'providers': {'parent': parent_provider.calls, 'child': child_provider.calls},
                'waiting': parent_provider.waiting if case == 'root' else child_provider.waiting,
                'effects': state.effect.arguments, 'creations': state.creations,
                'completions': state.completions, 'jobs': ledger.rows,
                'events': current.runtime.events}

    async def commands():
        while line := await asyncio.to_thread(sys.stdin.readline):
            command = json.loads(line)
            try:
                if command['op'] == 'start':
                    continue
                if command['op'] == 'send':
                    await current.runtime.submit(Input('user', command['text'], id=command['input_id']))
                    result = {'accepted': True}
                elif command['op'] == 'stop':
                    await current.runtime.submit(Input('stop'))
                    result = {'accepted': True}
                elif command['op'] == 'control':
                    operation, args = command['operation'], command.get('arguments') or {}
                    if operation == 'smoke.status':
                        result = snapshot()
                    elif operation == 'smoke.release-response':
                        (parent_provider if case == 'root' else child_provider).gate.set()
                        result = {'accepted': True}
                    elif operation == 'smoke.steer':
                        await current.runtime.submit(Input('steer', args['text'], id=args['id']))
                        result = {'accepted': True}
                    else:
                        result = await controls.perform(operation, args)
                else:
                    result = {}
                if command.get('id'):
                    publish({'op': 'reply', 'id': command['id'], 'result': result})
            except Exception as exc:
                publish({'op': 'reply', 'id': command.get('id'), 'error': str(exc)})
    reader = asyncio.create_task(commands())
    failure = None
    try:
        await current.task
    except BaseException as exc:
        failure = type(exc).__name__ + ': ' + str(exc)
    finally:
        (home / ('process-' + str(os.getpid()) + '.json')).write_text(
            json.dumps({**snapshot(), 'failure': failure}, indent=2))
        reader.cancel()
        await asyncio.gather(reader, return_exceptions=True)
        await controls.close()
        ledger.close()
        await fixture.close(current)
        await parent_provider.client.close()
        await child_provider.client.close()
        patched.undo()
        sys.stdout.flush()
        os._exit(0 if failure is None else 1)


async def suspension_case(root, case, model, *, released_process=None):
    from amplifier_web import execution_suspension as saved
    from amplifier_web.runtime import RuntimeManager
    home = root / case
    if released_process is None:
        home.mkdir()
    app = home / 'app'
    directory = app / 'updates/releases' / ('a' * 32)
    if released_process is None:
        directory.mkdir(parents=True)
        for name in ('runtime.toml', 'runtime.lock', 'runtime-installed.json', 'validated.json'):
            (directory / name).write_text('{}')
        (directory / 'runtime-project.json').write_text(json.dumps({'project': 'q-' + 'a' * 32}))
    binding = saved.runtime_binding(app, 'a' * 32, 'a' * 32)
    manager = RuntimeManager(command=[sys.executable, '-u', str(Path(__file__).resolve()),
        '--suspension-worker', str(home), case, model], startup_timeout=15)
    manager.home = app
    session = {'id': 'original-parent', 'workspace': str(home), 'interruptionRevision': 0}
    events = []
    async def emit(kind, payload):
        events.append((kind, payload))
    async def status_until(predicate):
        async with asyncio.timeout(120):
            while True:
                value = await manager.control(session['id'], 'smoke.status')
                if predicate(value):
                    return value
                await asyncio.sleep(.1)
    original = ('This is an isolated bounded test. Call effect exactly once with empty arguments, '
                'then reply ROOT_DONE. Do not delegate or use any other tool.') if case == 'root' else (
                'This is an isolated bounded test. Delegate exactly once to worker, async=true and '
                'context_depth=none. Its instruction must be: Call effect exactly once with empty '
                'arguments, then reply CHILD_DONE. Do not call effect yourself. Use live_job wait '
                'with the returned job_id until that child completes, then reply PARENT_DONE. '
                'Never create a second delegate or repeat the child instruction.')
    try:
        if released_process is None:
            await manager.start(session, emit)
            old = manager.workers[session['id']]
            old['execution_runtime'] = binding
            await manager._request(session['id'], 'send', text=original, input_id='original-input')
            before = await status_until(lambda value: value['waiting'])
            await manager.control(session['id'], 'execution.pause', {'epoch': 'owned-smoke'})
            await manager.control(session['id'], 'smoke.release-response')
            await status_until(lambda value: any(e['type'] == 'session.suspended' for e in value['events']))
            await manager.control(session['id'], 'smoke.steer',
                                  {'text': 'PRESERVE_STEERING: finish only the original assignment.', 'id': 'steering-1'})
            paused = await status_until(lambda value: value['waiting'] is False)
            assert not paused['effects'] and not paused['completions']
            released = await manager.control(session['id'], 'execution.release', {'epoch': 'owned-smoke'})
            assert released['released'] and old['process'].returncode == 0
            old_pid = old['process'].pid
        else:
            # Explicit fixture-only continuation after a driver failure. Never
            # submit the original input or repeat the already-returned API call.
            path = Path(released_process).resolve(strict=True)
            if path.parent != home or not path.name.startswith('process-'):
                raise ValueError('The exact owned released-process receipt is required')
            before = paused = json.loads(path.read_text())
            old_pid = paused['pid']
            assert path.name == f'process-{old_pid}.json' and paused['failure'] is None
            assert not paused['effects'] and not paused['completions']
            assert any(e['type'] == 'session.closed' and e['status'] == 'paused' for e in paused['events'])
        generation = before['generation']['id']
        record = saved.read(app, session['id'])
        assert record['state'] == 'paused' and record['envelope']['generation']['id'] == generation
        def unchanged_pause():
            if saved.read(app, session['id']) != record or session['interruptionRevision'] != record['interruptionRevision']:
                raise ValueError('The owned paused execution changed before cold startup')
        # Explicit cold Resume: ordinary start only remounts; no new user input.
        await manager.start(session, emit, guard=unchanged_pause, preserve_configuration=True)
        new = manager.workers[session['id']]
        new['execution_runtime'] = binding
        assert new['process'].pid != old_pid
        cold = await status_until(lambda value: any(e['type'] == 'session.suspended' for e in value['events']))
        assert not cold['effects'] and not any(cold['providers'].values())
        await manager.control(session['id'], 'execution.resume', {'epoch': 'owned-smoke'})
        completed = await status_until(lambda value: any(e['type'] == 'generation.finished' for e in value['events']))
        verify_suspension_completion(case, generation, paused, completed)
        if case == 'child':
            child_id = record['children'][0]['sessionId']
            assert [child_id, True] in completed['creations']
            assert saved.read(app, child_id)['state'] == 'completed'
        assert saved.read(app, session['id'])['state'] == 'completed'
        return {'case': case, 'originalPid': old_pid, 'resumedPid': new['process'].pid,
                'generationId': generation, 'originalInputId': 'original-input',
                'paused': paused, 'cold': cold, 'completed': completed, 'passed': True}
    finally:
        await manager.close()


def verify_suspension_completion(case, generation, paused, completed):
    """Check finite original evidence without repeating any native/model effects."""
    finals = [e for e in completed['events'] if e['type'] == 'generation.finished']
    assert len(finals) == 1 and finals[0]['generation_id'] == generation
    assert len(completed['effects']) == 1
    assert any(row['steeringPresent'] for row in completed['providers']['parent'])
    assert not any(e['type'] == 'generation.started' for e in completed['events'])
    expected_inputs = ['original-input', 'steering-1']
    if case == 'child':
        assert len(paused['jobs']) == len(completed['jobs']) == len(completed['completions']) == 1
        original_job = next(iter(paused['jobs'].values()))
        call_id = original_job['call_id']
        resumed_job = completed['jobs'][call_id]
        assert resumed_job['job_id'] == original_job['job_id'] and resumed_job['status'] == 'returned'
        assert completed['completions'][0]['tool_call_id'] == call_id
        # A real child return is a new external observation, not a replacement
        # user request. Require its exact original delegate identity.
        reports = [e for e in completed['events'] if e['type'] == 'input.delivered'
                   and e.get('source') == 'amplifier-delegate']
        assert len(reports) == 1 and reports[0]['call_id'] == call_id
        assert reports[0]['generation_id'] == generation
        expected_inputs.append(reports[0]['input_id'])
    else:
        original_call = paused['providers']['parent'][0]['toolCalls']
        assert len(original_call) == 1 and original_call[0]['name'] == 'effect'
        effects = [e for e in completed['events'] if e['type'] == 'tool.pre' and e.get('tool') == 'effect']
        assert len(effects) == 1 and effects[0]['call_id'] == original_call[0]['id']
    assert finals[0]['input_ids'] == expected_inputs


async def suspension_smoke(args):
    if args.isolation_root is None:
        raise ValueError('--pause-resume requires --isolation-root')
    root = isolated_homes(args.isolation_root)
    if not os.environ.get('OPENAI_API_KEY'):
        raise ValueError('The isolated smoke requires its explicitly supplied API connection')
    from importlib.metadata import version
    if version('amplifier-core') != '2.0.2':
        raise ValueError('This acceptance is specifically for published Core 2.0.2')
    report = {'scope': 'real-provider/native-process; synthetic runtime receipts; not installed-generation qualification',
              'coreVersion': version('amplifier-core'), 'provider': 'openai', 'model': args.model, 'cases': []}
    try:
        async with asyncio.timeout(600):
            for case in ('root', 'child'):
                report['cases'].append(await suspension_case(root, case, args.model))
        report['passed'] = True
    finally:
        Path(args.report).write_text(json.dumps(report, indent=2))


if __name__ == '__main__':
    if len(sys.argv) > 1 and sys.argv[1] == '--suspension-worker':
        asyncio.run(suspension_worker(Path(sys.argv[2]), sys.argv[3], sys.argv[4]))
    else:
        asyncio.run(main())
