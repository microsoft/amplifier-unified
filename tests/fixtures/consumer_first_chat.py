"""Actual packaged Work worker; real OpenAI provider against synthetic loopback inference."""
import argparse,asyncio,errno,json,os,socket,subprocess,sys,threading,time,uuid
from http.server import BaseHTTPRequestHandler,ThreadingHTTPServer
from pathlib import Path

def local_browser_boundary(payload, digest, task):
    """Probe the composed local-trust action before any provider/worker setup."""
    from amplifier_web.consumer_bundles import validate_bundle
    root=task/'local-trust-absent'; home=root/'app'
    request_path=task/'local-trust-request.json'
    result={'schemaVersion':1,'action':'local-browser-trust','ok':False}
    request_created=False
    try:
        if os.path.lexists(root) or os.path.lexists(home):
            raise RuntimeError('Local-trust boundary requires an absent owned installation')
        request={'schemaVersion':1,'action':'local-browser-trust','root':str(root),'home':str(home),
                 'origin':'https://localhost:8941','caFingerprint':':'.join(['00']*32),
                 'leafFingerprint':':'.join(['00']*32)}
        descriptor=os.open(request_path,os.O_WRONLY|os.O_CREAT|os.O_EXCL,0o600)
        request_created=True
        with os.fdopen(descriptor,'w') as stream:
            json.dump(request,stream)
        completed=subprocess.run([sys.executable,'-B','-I','-m','amplifier_web.consumer_setup',
                                  '--request',str(request_path)],capture_output=True,timeout=45)
        result['exitCode']=completed.returncode
        if len(completed.stdout)>65536:
            raise RuntimeError('Local-trust boundary returned an oversized response')
        response=json.loads(completed.stdout)
        result['response']=response
        if (completed.returncode==0 or not isinstance(response,dict)
                or type(response.get('schemaVersion')) is not int or response['schemaVersion']!=1
                or response.get('action')!='local-browser-trust' or response.get('ok') is not False
                or response.get('trust')!='not_requested' or not isinstance(response.get('message'),str)
                or not response['message']):
            raise RuntimeError('The composed payload did not recognize the local-trust refusal boundary')
        if os.path.lexists(root) or os.path.lexists(home):
            raise RuntimeError('Local-trust preview created an installation')
        validate_bundle(payload,expected_sha256=digest)
        result.update(ok=True,installationAbsent=True,payloadUnchanged=True)
    except Exception as error:
        result.update(errorType=type(error).__name__,error=str(error))
        raise
    finally:
        if request_created: request_path.unlink(missing_ok=True)
        (task/'local-browser-trust-result.json').write_text(json.dumps(result,indent=2))

def qualified_home(home, payload, digest, task, *, lifecycle=False):
    """Use an actual installation, or the existing owned staged-generation case."""
    from amplifier_web.consumer_updates import runtime_qualification, runtime_delivery
    from amplifier_web.consumer_runtime import load_runtime
    home = home.absolute()
    original_qualification = None
    if sys.platform == 'linux' and lifecycle:
        import stat
        from amplifier_web.consumer_installation import _read
        if (os.getuid() == 0 or os.geteuid() != os.getuid() or home != task.parent / 'app'
                or home.resolve(strict=True) != home or payload.resolve(strict=True) != payload
                or task.resolve() != task or not payload.is_relative_to(home)):
            raise ValueError('Use this ordinary account’s exact unactivated lifecycle generation')
        directory = payload
        while True:
            info = directory.lstat()
            if (not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid()
                    or info.st_mode & 0o022):
                raise ValueError('The lifecycle generation must remain owned by this account')
            if directory == task.parent:
                break
            directory = directory.parent
        if os.path.lexists(home / 'updates/application-active.json'):
            raise ValueError('The lifecycle fixture must not activate a generation')
        # Read the staging owner's actual private proof, not a manufactured
        # baseline. runtime_qualification also binds its canonical directory.
        original_qualification = _read(payload.parent / 'validated.json')
    elif sys.platform in {'linux', 'darwin'}:
        from amplifier_web.consumer_installation import record, baseline_runtime
        installation = record(home)
        baseline = baseline_runtime(home)
        if (home.resolve(strict=True) != home or payload.resolve(strict=True) != payload
                or task.resolve() != task or task.is_relative_to(home)
                or task.is_relative_to(payload) or Path(installation['home']) != home
                or baseline.folder != payload or baseline.sha256 != digest):
            raise ValueError('Use the exact installed POSIX home and separate fixture output')
    elif (sys.platform != 'win32' or home != task.parent / 'app'
            or home.resolve(strict=True) != home or not home.is_dir()):
        raise ValueError('Use the existing owned Windows qualification home')
    runtime = load_runtime(payload, expected_sha256=digest)
    qualification, _ = runtime_qualification(home, payload)
    runtime_delivery(runtime, qualification)
    if original_qualification is not None and qualification != original_qualification:
        raise ValueError('The lifecycle generation qualification changed while being read')
    return home


def prepare_posix_installation(args, payload, digest, task):
    """Let normal offline setup establish the owner before the Work process."""
    from amplifier_web import consumer_installation as setup
    from amplifier_web.consumer_runtime import load_runtime
    if (sys.platform not in {'linux', 'darwin'} or args.qualified_home
            or args.lifecycle_wait or args.payload.absolute() != payload
            or args.output.absolute() != task):
        raise ValueError('Fresh POSIX proof needs direct original paths and no existing home')
    root = task.with_name(task.name + '-installation')
    if os.path.lexists(task) or os.path.lexists(root):
        raise ValueError('Preserve existing first-chat evidence; use a new owned output')
    runtime = load_runtime(payload, expected_sha256=digest)
    if Path(sys.executable).resolve() != runtime.python.resolve():
        raise ValueError('Prepare with the exact original private interpreter')
    version, target = runtime.manifest['version'], runtime.manifest['target']
    delivery = {'url': f'https://github.com/microsoft/amplifier-unified/releases/download/v{version}/'
                       f'amplifier-unified-{version}-{target}.zip',
                'sha256': args.archive_sha256, 'manifestSha256': digest, 'target': target}
    installed = asyncio.run(setup.prepare(args.archive.absolute(), root, delivery=delivery,
        revision=runtime.manifest['source'], version=version, target=target))
    home = root / 'app'
    prepared = setup.baseline_runtime(home)
    if (installed['status'] != 'installed' or prepared.sha256 != digest
            or installed['startupRegistered'] is not False or installed['browserVerified'] is not False):
        raise RuntimeError('Fresh setup did not establish the expected inactive installation')
    qualified_home(home, prepared.folder, digest, task)
    command = [str(prepared.python), '-B', '-I', str(Path(__file__).resolve()),
        '--payload', str(prepared.folder), '--manifest-sha256', digest,
        '--output', str(task), '--qualified-home', str(home)]
    if args.configuration:
        command += ['--configuration', str(args.configuration.absolute()),
                    '--configuration-sha256', args.configuration_sha256]
    if args.linux_host_network_namespace:
        command += ['--linux-host-network-namespace', args.linux_host_network_namespace]
    # POSIX exec keeps the same namespace/Seatbelt policy and supervising process.
    # The new interpreter, its source scope and the recorded home now agree.
    os.execve(str(prepared.python), command, {**os.environ, **prepared.environment()})

MARKER='Packaged Work completed this synthetic offline turn.'


WORK_PHASES = frozenset({
    'payload-validation', 'payload-snapshot', 'local-browser-boundary', 'home-validation',
    'network-check', 'configuration-closure', 'inference-setup', 'initialization',
    'session-create', 'worker-selection', 'send', 'worker-ready', 'generation-wait',
    'result-validation', 'cleanup-diagnostics', 'app-close', 'payload-after',
    'payload-revalidation', 'inference-close', 'complete',
})


def record_work_phase(task, result, started, phase):
    """One fixed, monotonic boundary per phase in the existing finite receipt."""
    if phase not in WORK_PHASES:
        raise ValueError('Use a fixed Work diagnostic phase')
    progress = result.setdefault('progress', {'phase': phase, 'startedSeconds': {}})
    if phase in progress['startedSeconds']:
        return
    progress['phase'] = phase
    progress['startedSeconds'][phase] = round(time.monotonic() - started, 3)
    # A killed child leaves the last complete receipt, never a partial overwrite.
    temporary = task / 'first-chat-result.tmp'
    temporary.write_text(json.dumps(result, indent=2, default=str))
    temporary.replace(task / 'first-chat-result.json')


def configuration_tools():
    import runpy
    return runpy.run_path(str(Path(__file__).resolve().parents[2] / 'scripts/collect_consumer_inputs.py'))


def _ordinary_resolved_path(value):
    """Resolve symlinks (tolerating Windows MAX_PATH) and strip Windows \\\\?\\\\ drive/UNC prefixes."""
    from amplifier_web.consumer_runtime import _io_path, _strip_windows_io_prefix
    path = Path(value)
    if os.name == 'nt':
        path = _io_path(path)
    return Path(_strip_windows_io_prefix(str(path.resolve())))


async def qualify_configuration(configuration, digest, shared, workspace, task, payload, manifest_sha256):
    """Offline composition/import proof; no provider authentication or model call."""
    import importlib.metadata
    from packaging.utils import canonicalize_name
    from amplifier_foundation.modules.batch import DependencyBatch
    from amplifier_foundation.modules.install_policy import dependency_installation_policy
    from amplifier_web.builtin_behaviors import DEFAULT_BEHAVIORS
    from amplifier_web.consumer_bundles import validate_bundle
    from amplifier_web.consumer_runtime import configuration_references, source_scope
    from amplifier_web.host.config import load_config
    from amplifier_web.host.session import prepare_dependencies
    report = {'schemaVersion': 1, 'ok': False, 'configurationSha256': digest,
              'manifestSha256': manifest_sha256, 'profiles': {}, 'packages': [], 'moduleImports': [],
              'providerAuthenticationTested': False, 'providerProtocolsTested': False,
              'scope': 'offline declared-source composition, dependency closure and module imports'}
    try:
        settings = configuration_tools()['configuration_settings'](configuration, DEFAULT_BEHAVIORS)
        settings['config']['providers'] = [dict(row) for row in configuration['providers']]
        (shared / 'settings.yaml').write_text(json.dumps(settings) + '\n')
        with source_scope() as runtime, dependency_installation_policy(False):
            if runtime is None or runtime.folder != payload or runtime.sha256 != manifest_sha256:
                raise RuntimeError('Configuration proof requires the exact sealed source scope')
            config = load_config(workspace, global_only=True)
            if configuration_references(runtime, config, configuration['profiles']) is None:
                raise RuntimeError('The sealed runtime does not cover the declared configuration')
            batch = DependencyBatch()
            for profile in configuration['profiles']:
                await prepare_dependencies(workspace, bundle=profile, dependency_batch=batch,
                    global_only=True, profile_catalog=report['profiles'])
                facts = report['profiles'].get(profile, {})
                if not facts.get('complete') or not facts.get('supportedLoop'):
                    raise RuntimeError('A declared profile did not complete offline preparation')
            if batch.installed or batch.install_count:
                raise RuntimeError('Configuration proof attempted dependency installation')
            selected = {row['name']: row for row in runtime.manifest['build_inputs']['wheels']}
            for name, source in sorted(batch.names.items()):
                name, source = canonicalize_name(name), _ordinary_resolved_path(source)
                wheel = selected.get(name)
                captured = any(source == runtime.folder / row['root'] / package['path'] and package['name'] == name
                               and package['wheel_sha256'] == (wheel or {}).get('sha256')
                               for row in runtime.sources for package in row['packages'])
                if not wheel or not (captured or any(source.is_relative_to(root) for root in runtime.local_roots)):
                    raise RuntimeError('A required source package lacks its sealed wheel')
                distribution = importlib.metadata.distribution(name)
                if (canonicalize_name(distribution.metadata['Name']) != name
                        or distribution.version != wheel['version']
                        or not _ordinary_resolved_path(distribution.locate_file('')).is_relative_to(payload / 'python')):
                    raise RuntimeError('A required installed package differs from its sealed wheel')
                report['packages'].append({'name': name, 'version': distribution.version})
                for entry in distribution.entry_points:
                    if entry.group == 'amplifier.modules':
                        entry.load()  # Import the module; never call its mount/provider.
                        report['moduleImports'].append(entry.name)
            if any('amplifier-module-' + row['module'] not in batch.names
                   or row['module'] not in report['moduleImports'] for row in configuration['providers']):
                raise RuntimeError('A declared provider was not prepared and imported')
        report.update(ok=True, dependencyInstallCount=0, behaviorCount=len(configuration['behaviors']))
        return report
    except BaseException as error:
        report.update(errorType=type(error).__name__, error=str(error))
        raise
    finally:
        try:
            validate_bundle(payload, expected_sha256=manifest_sha256)
            report['payloadUnchanged'] = True
        except BaseException:
            report['ok'] = False
            raise
        finally:
            (task / 'configuration-closure-result.json').write_text(json.dumps(report, indent=2) + '\n')


def write_synthetic_settings(shared, port):
    """Keep the original Work/OpenAI configuration independent of code indent."""
    import yaml
    settings = {'bundle': {'active': 'work'}, 'config': {'providers': [{
        'module': 'provider-openai',
        'source': 'git+https://github.com/microsoft/amplifier-module-provider-openai@main',
        'config': {'api_key': 'consumer-unused-synthetic-key',
                   'default_model': 'gpt-4.1-mini',
                   'base_url': 'http://127.0.0.1:' + str(port) + '/v1',
                   'use_streaming': False, 'max_retries': 0}}]}}
    (shared / 'settings.yaml').write_text(yaml.safe_dump(settings, sort_keys=False))


class InferenceFixture:
    """The existing loopback inference, optionally held before its one response."""
    def __init__(self, *, held=False, hold_timeout=90):
        if not 0 < hold_timeout <= 90:
            raise ValueError('Use a bounded synthetic response hold')
        self.requests = []
        self.entered, self.release = threading.Event(), threading.Event()
        self.hold_timeout, self.timed_out = hold_timeout, False
        if not held:
            self.release.set()
        owner = self
        class Fixture(BaseHTTPRequestHandler):
            def log_message(self,*args): pass
            def reply(self,data,status=200):
                content=json.dumps(data).encode();self.send_response(status);self.send_header('Content-Type','application/json');self.send_header('Content-Length',str(len(content)));self.end_headers();self.wfile.write(content)
            def do_GET(self):
                owner.requests.append({'method':'GET','path':self.path})
                if self.path.endswith('/models'): self.reply({'object':'list','data':[{'id':'gpt-4.1-mini','object':'model','created':0,'owned_by':'fixture'}]})
                else: self.reply({'error':{'message':'Unsupported fixture route'}},404)
            def do_POST(self):
                data=json.loads(self.rfile.read(int(self.headers.get('Content-Length','0'))))
                owner.requests.append({'method':'POST','path':self.path,'model':data.get('model'),'stream':data.get('stream',False),'inputCount':len(data.get('input',[]))})
                if self.path.endswith('/responses/input_tokens'):
                    self.reply({'object':'response.input_tokens','input_tokens':2000});return
                if self.path.endswith('/responses'):
                    if data.get('stream'): raise RuntimeError('Fixture configured for nonstreaming provider transport')
                    owner.entered.set()
                    if not owner.release.wait(owner.hold_timeout):
                        owner.timed_out = True
                        self.reply({'error': {'message': 'Synthetic response hold expired'}},503);return
                    response={'id':'resp_'+uuid.uuid4().hex,'object':'response','created_at':int(time.time()),'status':'completed','error':None,'incomplete_details':None,'model':data.get('model','gpt-4.1-mini'),'output':[{'id':'msg_'+uuid.uuid4().hex,'type':'message','role':'assistant','status':'completed','content':[{'type':'output_text','text':MARKER,'annotations':[]}]}],'parallel_tool_calls':True,'tool_choice':'auto','tools':[],'usage':{'input_tokens':2000,'input_tokens_details':{'cached_tokens':0},'output_tokens':10,'output_tokens_details':{'reasoning_tokens':0},'total_tokens':2010}}
                    self.reply(response);return
                self.reply({'error':{'message':'Unsupported fixture route'}},404)
        self.server=ThreadingHTTPServer(('127.0.0.1',0),Fixture)
        self.thread=threading.Thread(target=self.server.serve_forever,daemon=True)

    def start(self):
        self.thread.start()
        return self

    def close(self):
        self.release.set()
        self.server.shutdown();self.server.server_close();self.thread.join(timeout=5)
        if self.thread.is_alive():
            raise RuntimeError('The owned inference server did not stop')


def controlled_prepared_target(service):
    """Only this selected-target projection is synthetic; never stage a package."""
    from amplifier_web.update_restart import publish_targets, target
    manager = service.update_manager
    state = service.state['updates']
    if (manager.task is not None or manager.lock.locked() or state.get('pendingApp')
            or state['application'].get('canInstall') is not True):
        raise RuntimeError('Use an owned installed host with background replacement disabled')
    state.update(phase='app-staged', pendingApp={
        'revision': 'b' * 40, 'generation': uuid.uuid4().hex,
        'attemptId': 'synthetic-target-' + uuid.uuid4().hex})
    publish_targets(manager)
    service._publish(global_keys={'updates'})
    return target(manager)


async def exercise_wait_actions(app, port, workspace, inference, result):
    import copy
    import runpy
    from aiohttp import ClientSession, ClientTimeout
    from amplifier_web.state_records import load as saved_state
    Host = runpy.run_path(str(Path(__file__).with_name('consumer_api_model.py')))['Host']
    service = app['service']
    manager = service.runtime
    host = Host(service.data_dir)
    # This existing reader validates the actual numeric-loopback endpoint before
    # reading the private credential. This is not browser sign-in evidence.
    health = await asyncio.to_thread(host.http, 'GET', '/api/health')
    result['hostInstanceId'] = health['instanceId']

    async def until(predicate, description, seconds=90):
        async with asyncio.timeout(seconds):
            while not predicate():
                if inference.timed_out:
                    raise RuntimeError('Synthetic response hold expired before ' + description)
                await asyncio.sleep(.05)

    base = 'http://127.0.0.1:' + str(port)
    async with ClientSession(timeout=ClientTimeout(total=150), headers={
            'Authorization': 'Bearer ' + app['control_token'],
            'X-Amplifier-State-Transport': 'delta-v1'}) as client:
        async def request(method, path, body=None, *, status=200):
            async with client.request(method, base + path, json=body, allow_redirects=False) as response:
                raw = bytearray()
                async for chunk in response.content.iter_chunked(65536):
                    raw.extend(chunk)
                    if len(raw) > 8 * 1024 * 1024:
                        raise RuntimeError('The lifecycle response exceeded its bounded size')
                if response.status != status:
                    result['unexpectedHttp'] = {'method': method, 'path': path,
                        'status': response.status, 'expectedStatus': status,
                        'action': body.get('action') if isinstance(body, dict) else None}
                    raise RuntimeError('Unexpected lifecycle HTTP response: ' + str(response.status))
                return json.loads(raw)

        async def action(identity, name, args, *, status=200):
            value = await request('POST', '/api/actions',
                {'id': identity, 'action': name, 'args': args}, status=status)
            if status == 200 and value.get('accepted') is not True:
                raise RuntimeError('The original lifecycle action was not accepted: ' + name)
            return value

        active, protected = str(uuid.uuid4()), str(uuid.uuid4())
        for identity in (active, protected):
            await action('create-' + identity, 'session.create', {'id': identity,
                'title': 'Owned lifecycle test', 'workspace': str(workspace), 'bundle': 'work', 'select': False})
            await action('naming-' + identity, 'session.naming', {'id': identity, 'automatic': False})
        await action('protect-stop', 'conversation.stop', {'sessionId': protected})
        await action('protect-held', 'conversation.send', {'sessionId': protected,
            'deliveryMode': 'after_turn', 'text': 'Keep this original held input unsent.',
            'expectedInterruptionRevision': service._session(protected)['interruptionRevision']})
        protected_before = host.session(protected)
        if (protected_before['queuedMessages']['status'] != 'held'
                or len(protected_before['queuedMessages']['items']) != 1):
            raise RuntimeError('The original stopped chat has no held input')
        selected = manager._consumer_runtime(None, home=service.data_dir, session=service._session(active))
        if selected is None:
            raise RuntimeError('Work did not select the real packaged runtime')
        result['workerCommand'] = manager._command(None, home=service.data_dir, packaged=selected)
        if result['workerCommand'][0] != str(selected.python):
            raise RuntimeError('The worker did not use the selected packaged interpreter')
        await action('original-input', 'conversation.send',
            {'sessionId': active, 'text': 'Reply briefly to verify the owned lifecycle test.'})
        await until(inference.entered.is_set, 'actual provider request')
        await until(lambda: bool((service._session(active).get('collaborationGeneration') or {}).get('id')),
                    'original generation')
        worker = manager.workers[active]
        original_process = worker['process']
        result['workerReadyReport'] = worker['ready'].result()
        generation = service._session(active)['collaborationGeneration']['id']
        result.update(workerPid=original_process.pid, runtimeOwnerId=worker['runtimeOwnerId'],
                      originalGenerationId=generation, sessionId=active, protectedSessionId=protected)
        draft = 'Keep this unsent draft while waiting to update.'
        await action('save-draft', 'view.update', {'patch': {'draft': draft}})
        policy = copy.deepcopy(service.state['settings']['updates'])
        target = controlled_prepared_target(service)
        result['controlledTarget'] = target
        public = (await request('GET', '/api/state'))['updates']['updateAction']
        if not public['canWait'] or public['blockingWorkCount'] != 1:
            raise RuntimeError('The actual worker was not the single published update blocker')

        def preserved():
            saved = saved_state(service.db)
            if (host.session(protected) != protected_before
                    or saved['view']['draft'] != draft
                    or saved['settings']['updates'] != policy
                    or manager.workers.get(active) is not worker
                    or original_process.returncode is not None):
                raise RuntimeError('The wait changed original work, held input, draft or policy')
            return saved

        await action('wait-original', 'updates.waitForIdle', target)
        persisted = preserved()
        if persisted['updates']['drain']['waitForIdle'] != {'requestId': 'wait-original'}:
            raise RuntimeError('The wait intent was not persisted')
        if host.command('wait-original')[1].get('requestId') != 'wait-original':
            raise RuntimeError('The durable wait receipt is missing')
        # Independent HTTP requests race at the service admission lock. Both
        # new sends must remain unadmitted while the wait owns the fence.
        refusals = await asyncio.gather(*(action('rejected-' + str(index), 'conversation.send',
            {'sessionId': protected, 'text': draft}, status=409) for index in range(2)))
        if any(row.get('code') != 'update_waiting_for_idle' for row in refusals):
            raise RuntimeError('A new send was rejected for a different reason')
        if any(host.command('rejected-' + str(index))[0] for index in range(2)):
            raise RuntimeError('A refused send acquired a command receipt')
        preserved()
        duplicate = await action('wait-original', 'updates.waitForIdle', target)
        if not duplicate.get('duplicate'):
            raise RuntimeError('The original wait receipt was not observed idempotently')
        await action('cancel-original', 'updates.cancelWait', {**target, 'requestId': 'wait-original'})
        persisted = preserved()
        deferred = persisted['updates']['pendingApp'].get('cancelledWait')
        if (persisted['updates']['drain'].get('result') != 'cancelled'
                or deferred != {key: target[key] for key in ('revision', 'generation', 'attemptId')}
                    | {'requestId': 'wait-original'}):
            raise RuntimeError('The exact cancel was not persisted')
        await action('wait-successor', 'updates.waitForIdle', target)
        # A delayed earlier Cancel cannot release the later wait.
        await action('stale-cancel', 'updates.cancelWait', {**target, 'requestId': 'wait-original'}, status=409)
        persisted = preserved()
        if (persisted['updates']['drain']['waitForIdle'] != {'requestId': 'wait-successor'}
                or host.command('stale-cancel')[0]):
            raise RuntimeError('A stale cancellation changed the later wait')
        inference.release.set()
        await until(lambda: (service._session(active).get('collaborationGeneration') or {}).get('completed')
                    is True and service._session(active).get('status') in {'idle', 'ready'}, 'original completion')
        final = host.session(active)
        replies = [row for row in final['messages'] if row.get('role') == 'assistant' and MARKER in row.get('text', '')]
        completed = [row for row in final['generations'] if row.get('event') == 'generation.finished'
                     and row.get('generation_id') == generation]
        calls = [row for row in inference.requests if row['method'] == 'POST' and row['path'].endswith('/responses')]
        if len(replies) != 1 or len(completed) != 1 or len(calls) != 1:
            raise RuntimeError('The original generation did not finish exactly once')
        preserved()
        # The background replacement loop is deliberately absent. Invoke only
        # its ordinary read-model publication after the real work settles.
        await service.update_manager.publish()
        public = (await request('GET', '/api/state'))['updates']['updateAction']
        if public['phase'] != 'waiting' or public['blockingWorkCount'] != 0:
            raise RuntimeError('The completed original work did not leave the wait idle')
        await action('cancel-successor', 'updates.cancelWait', {**target, 'requestId': 'wait-successor'})
        preserved()
        if service.update_manager.task is not None or service.state['updates'].get('pendingRestart'):
            raise RuntimeError('This action-only fixture started replacement')
        result.update(completedGenerations=1, providerRequestCount=1,
            admissionRefusals=2, staleCancelRefused=True, originalGenerationPreserved=True,
            protectedStopAndQueueUnchanged=True, draftUnchanged=True, policyUnchanged=True,
            requestIds=['wait-original', 'cancel-original', 'wait-successor', 'cancel-successor'])


async def lifecycle_wait(state, workspace, payload, digest, task, inference, isolation,
                         fixture_diagnostics, payload_before):
    """Actual HTTP/worker/persistence, controlled target; no installed update."""
    from aiohttp import web
    from amplifier_web.consumer_bundles import validate_bundle
    from amplifier_web.deployment import load_server_config, save_server_config
    from amplifier_web.server import create_app
    result = {'schemaVersion': 1, 'ok': False,
        'scope': 'authenticated lifecycle actions with a real packaged Work worker',
        'inference': 'synthetic OpenAI-protocol fixture on loopback',
        'selectedTargetSynthetic': True, 'backgroundReplacementDisabled': True,
        'installationQualified': False, 'replacementQualified': False,
        'externalNetworkBlocked': True, 'isolation': isolation,
        'source': json.loads((payload / 'bundle.json').read_text())['source']}
    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    listener.bind(('127.0.0.1', 0)); listener.listen(); listener.setblocking(False)
    port = listener.getsockname()[1]
    app = runner = None
    started = time.monotonic()
    try:
        config = load_server_config(state)
        config['port'] = port
        save_server_config(state, config)
        app = await create_app(state, workspace=workspace, voice=False,
            background_updates=False, background_work=False, preload_providers=False)
        runner = web.AppRunner(app)
        await runner.setup()
        await web.SockSite(runner, listener).start()
        await exercise_wait_actions(app, port, workspace, inference, result)
        result['ok'] = True
    except BaseException as error:
        result.update(ok=False, errorType=type(error).__name__, error=str(error))
        raise
    finally:
        inference.release.set()
        result.update(elapsedSeconds=round(time.monotonic() - started, 3), requests=inference.requests)
        processes = ({sid: row['process'] for sid, row in app['service'].runtime.workers.items()}
                     if app is not None else {})
        if app is not None:
            result['workerStderr'] = {sid: row.get('stderr', [])[-32:]
                for sid, row in app['service'].runtime.workers.items()}
        receipt = task / 'lifecycle-wait-result.json'
        receipt.write_text(json.dumps(result, indent=2, default=str))
        try:
            if runner is not None:
                await asyncio.wait_for(runner.cleanup(), 45)
            elif app is not None:
                await asyncio.wait_for(app['service'].close(), 45)
            listener.close()
            result['workerExitCodes'] = {sid: process.returncode for sid, process in processes.items()}
            result['workersExited'] = all(process.returncode is not None for process in processes.values())
            payload_after = fixture_diagnostics['payload_snapshot'](payload)
            (task / 'payload-after.json').write_text(json.dumps(payload_after, indent=2))
            result['payloadChanges'] = fixture_diagnostics['payload_changes'](payload_before, payload_after)
            validate_bundle(payload, expected_sha256=digest)
            result['payloadUnchanged'] = True
            if not result['workersExited']:
                raise RuntimeError('The owned lifecycle worker did not exit')
        except BaseException as error:
            result.update(ok=False, cleanupErrorType=type(error).__name__, cleanupError=str(error))
            raise
        finally:
            receipt.write_text(json.dumps(result, indent=2, default=str))


def arguments(argv=None):
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--payload',type=Path,required=True)
    parser.add_argument('--manifest-sha256',required=True)
    parser.add_argument('--output',type=Path,required=True)
    parser.add_argument('--archive',type=Path,help='Exact original POSIX archive for canonical fresh preparation')
    parser.add_argument('--archive-sha256',help='Original archive digest')
    parser.add_argument('--configuration',type=Path,help='Exact producer feature declaration for additional offline closure proof')
    parser.add_argument('--configuration-sha256',help='Original producer declaration digest')
    parser.add_argument('--qualified-home',type=Path,help='Existing canonical POSIX installation or owned staged generation')
    parser.add_argument('--windows-firewall-group',help='Existing exact group owned by the native installation fixture')
    parser.add_argument('--linux-host-network-namespace',help='Original namespace observed before unshare by the owning fixture')
    parser.add_argument('--lifecycle-wait',action='store_true',help='Linux HTTP wait/cancel proof with a controlled target; never installation or replacement')
    args=parser.parse_args(argv)
    if bool(args.configuration) != bool(args.configuration_sha256):
        parser.error('Configuration proof requires its exact producer digest')
    if bool(args.archive) != bool(args.archive_sha256):
        parser.error('Fresh POSIX preparation requires the original archive and digest')
    if args.archive and (sys.platform not in {'linux','darwin'} or args.qualified_home or args.lifecycle_wait):
        parser.error('Fresh POSIX preparation cannot replace an existing qualification')
    if args.lifecycle_wait and (sys.platform!='linux' or not args.qualified_home):
        parser.error('Lifecycle action proof requires an owned, qualified Linux generation')
    return args


def packaged_main(args):
    payload=args.payload.resolve(); digest=args.manifest_sha256; task=args.output.resolve()
    configuration = (configuration_tools()['read_configuration'](args.configuration,
                     expected_sha256=args.configuration_sha256) if getattr(args, 'configuration', None) else None)
    if args.lifecycle_wait and (args.payload.absolute()!=payload or args.output.absolute()!=task):
        raise ValueError('Lifecycle payload and output paths must not contain links or aliases')
    if sys.platform in {'linux','darwin'} and not (args.qualified_home or getattr(args,'archive',None)):
        raise ValueError('POSIX Work proof requires canonical preparation or an installed qualified home')
    if sys.platform=='win32' and not args.qualified_home:
        raise ValueError('Windows Work proof requires an existing owned qualified home')
    # Prove the maintained platform boundary, not just one failed website request.
    # Linux uses a fresh namespace; Mac uses a process-tree Seatbelt policy.
    # Windows proves active rules for every shipped executable and states that
    # narrower per-program boundary explicitly in the result.
    if sys.platform=='linux':
        import runpy
        proof=runpy.run_path(str(Path(__file__).with_name('consumer_linux_network.py')))['prove']
        isolation=proof(args.linux_host_network_namespace)
    elif sys.platform=='darwin':
        isolation='macos-seatbelt-loopback-only'
        for family,address in ((socket.AF_INET,'1.1.1.1'),(socket.AF_INET6,'2606:4700:4700::1111')):
            for kind in (socket.SOCK_STREAM,socket.SOCK_DGRAM):
                with socket.socket(family,kind) as probe:
                    probe.settimeout(1)
                    try:
                        if kind==socket.SOCK_STREAM: probe.connect((address,443))
                        else: probe.sendto(b'consumer-isolation-probe',(address,443))
                    except OSError as error:
                        if error.errno!=errno.EPERM:
                            raise RuntimeError('External IP access was not positively denied by macOS') from error
                    else: raise RuntimeError('Run under the consumer loopback-only macOS profile')
    elif sys.platform=='win32':
        import runpy
        proof=runpy.run_path(str(Path(__file__).with_name('consumer_windows_network.py')))['prove']
        isolation=proof(payload,args.windows_firewall_group)
    else:
        raise RuntimeError('No qualified process network isolation for this platform')
    if getattr(args,'archive',None):
        prepare_posix_installation(args,payload,digest,task)
        raise RuntimeError('The installed interpreter did not replace the preparation process')
    if sys.platform=='win32':
        from amplifier_web.windows_files import directory
        if task.exists(): raise RuntimeError('Use a new owned first-chat folder')
        with directory(task,owned_root=task,create=True): pass
    else:
        task.mkdir(parents=True,exist_ok=False)
    diagnostic_started=time.monotonic(); result={'ok':False,'manifestSha256':digest}
    def phase(name):
        if not args.lifecycle_wait:
            record_work_phase(task,result,diagnostic_started,name)
    phase('payload-validation')
    from amplifier_web.consumer_bundles import validate_bundle
    initial=validate_bundle(payload,expected_sha256=digest)
    import runpy
    fixture_diagnostics=runpy.run_path(str(Path(__file__).with_name('consumer_fixture_diagnostics.py')))
    phase('payload-snapshot')
    payload_before=fixture_diagnostics['payload_snapshot'](payload)
    (task/'payload-before.json').write_text(json.dumps(payload_before,indent=2))
    if Path(sys.executable).resolve()!=(payload/initial['python']).resolve():
        raise RuntimeError('Run using this payload private interpreter')
    if sys.platform=='darwin':
        phase('local-browser-boundary')
        local_browser_boundary(payload,digest,task)
    for key in list(os.environ):
        if key.lower() in {'http_proxy','https_proxy','all_proxy'}: os.environ.pop(key)
    phase('home-validation')
    state=(qualified_home(args.qualified_home,payload,digest,task,lifecycle=args.lifecycle_wait)
           if args.qualified_home else task/'first-chat-home')
    shared=task/'first-chat-shared'; workspace=task/'first-chat-workspace'
    for path in ((shared,workspace) if args.qualified_home else (state,shared,workspace)):
        if sys.platform=='win32':
            with directory(path,owned_root=task,create=True): pass
        else: path.mkdir(parents=True,exist_ok=True)
    os.environ.update(AMPLIFIER_WEB_HOME=str(state),AMPLIFIER_HOME=str(shared),AMPLIFIER_CONSUMER_BUNDLE=str(payload),AMPLIFIER_CONSUMER_BUNDLE_SHA256=digest,AMPLIFIER_RUNTIME_IMMUTABLE='1',PYTHONDONTWRITEBYTECODE='1',NO_PROXY='127.0.0.1,localhost')
    phase('network-check'); network_blocked=False
    try:
        with socket.create_connection(('1.1.1.1',443),timeout=1): pass
    except OSError: network_blocked=True
    if not network_blocked: raise RuntimeError('Run only in the isolated network namespace')
    phase('configuration-closure')
    closure = (asyncio.run(qualify_configuration(configuration, args.configuration_sha256,
               shared, workspace, task, payload, digest)) if configuration is not None else None)
    phase('inference-setup')
    inference=InferenceFixture(held=args.lifecycle_wait).start()
    requests=inference.requests
    server=inference.server
    write_synthetic_settings(shared, server.server_port)
    async def main():
        phase('initialization')
        from amplifier_web.runtime import RuntimeManager
        from amplifier_web.service import AppService
        from amplifier_web.management import Management
        manager=RuntimeManager(startup_timeout=120,preparation_timeout=120)
        app=AppService(state,manager,workspace=workspace); app.management=Management(app)
        manager.app_bridge=app.app_bridge
        phase('session-create')
        await app.dispatch('session.create',{'workspace':str(workspace),'bundle':'work'})
        session=app._session()
        events=[];done=asyncio.Event();start=time.monotonic()
        if closure is not None:
            result['configurationClosure'] = {'ok': closure['ok'], 'configurationSha256': args.configuration_sha256,
                                               'scope': closure['scope']}
        async def emit(kind,data):
            events.append({'type':kind,**data})
            await app.on_runtime_event(kind,data)
            if kind=='runtime.status' and data.get('status')=='ready': phase('worker-ready')
            if kind=='runtime.generation' and data.get('event') in {'generation.finished','generation.failed'}: done.set()
        try:
            phase('worker-selection')
            selected=manager._consumer_runtime(None,home=state,session=session)
            if selected is None: raise RuntimeError('Ordinary Work/OpenAI settings did not select packaged runtime')
            result['command']=manager._command(None,home=state,packaged=selected)
            if result['command'][0]!=str(selected.python): raise RuntimeError('Worker did not select packaged Python')
            result['initialSessionConfigurationExists']=(state/'sessions'/session['id']/'configuration.json').exists()
            input_id='packaged-first-chat-'+uuid.uuid4().hex
            phase('send')
            result['ack']=await asyncio.wait_for(manager.send(session,'Reply briefly to verify the installed Work chat.',input_id,emit),150)
            phase('generation-wait')
            await asyncio.wait_for(done.wait(),90)
            phase('result-validation')
            finished=[e for e in events if e['type']=='runtime.generation' and e.get('event')=='generation.finished']
            replies=[e for e in events if e['type']=='assistant.message']
            if not finished or not any(MARKER in e.get('text','') for e in replies): raise RuntimeError('Worker did not report the synthetic response and completed generation')
            result.update(ok=True,elapsedSeconds=round(time.monotonic()-start,3),source=json.loads((payload/'bundle.json').read_text())['source'],profile='work',provider='provider-openai',inference='synthetic OpenAI-protocol fixture on loopback',externalNetworkBlocked=True,isolation=isolation,workerIdentity=manager.workers[session['id']].get('native_worker_pid'),readyReports=[e.get('report') for e in events if e['type']=='runtime.status' and e.get('status')=='ready'],requests=requests,completedGenerations=len(finished),assistantTexts=[e['text'] for e in replies],sessionId=session['id'])
        except BaseException as exc:
            result.update(ok=False,errorType=type(exc).__name__,error=str(exc),requests=requests)
            raise
        finally:
            phase('cleanup-diagnostics')
            result['events']=events
            result['workerStderr']={sid:row.get('stderr',[]) for sid,row in manager.workers.items()}
            import runpy
            capture=runpy.run_path(str(Path(__file__).with_name('consumer_fixture_diagnostics.py')))['startup_diagnostics']
            result['startupDiagnostics']=capture(state,events)
            # Keep startup evidence even if later cleanup or inventory validation
            # itself fails. This fixture has only synthetic state and credentials.
            (task/'first-chat-result.json').write_text(json.dumps(result,indent=2,default=str))
            phase('app-close')
            await asyncio.wait_for(app.close(),45)
            result['workersExited']=all(row['process'].returncode is not None for row in manager.workers.values())
            phase('payload-after')
            payload_after=fixture_diagnostics['payload_snapshot'](payload)
            (task/'payload-after.json').write_text(json.dumps(payload_after,indent=2))
            result['payloadChanges']=fixture_diagnostics['payload_changes'](payload_before,payload_after)
            (task/'first-chat-result.json').write_text(json.dumps(result,indent=2,default=str))
            phase('payload-revalidation')
            validate_bundle(payload,expected_sha256=digest)
            result['payloadUnchanged']=True
            if not result['workersExited']: raise RuntimeError('Owned worker did not exit')
            (task/'first-chat-result.json').write_text(json.dumps(result,indent=2,default=str))
            print(json.dumps({k:v for k,v in result.items() if k not in {'events','workerStderr'}},default=str),flush=True)
    try:
        if args.lifecycle_wait:
            asyncio.run(lifecycle_wait(state,workspace,payload,digest,task,inference,isolation,
                                       fixture_diagnostics,payload_before))
        else:
            asyncio.run(main())
    finally:
        phase('inference-close')
        inference.close()
    phase('complete')


if __name__ == "__main__":
    packaged_main(arguments())
