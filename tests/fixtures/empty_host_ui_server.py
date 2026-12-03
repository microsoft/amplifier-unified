"""Production host/assets, empty storage, synthetic runtime; no provider calls."""
import asyncio
import hashlib
import time
import json
import os
from pathlib import Path
import signal
import sys
import tempfile

installed_mode = os.environ.get('AMPLIFIER_TEST_INSTALLED') == '1'
pr36_mode = os.environ.get('AMPLIFIER_TEST_PR36') == '1'
sys.path.insert(0, str(Path(__file__).resolve().parent if installed_mode else Path(__file__).resolve().parents[2]))


def pr36_installed_inputs():
    """Strict opt-in: bind wheel files before any application/discovery import."""
    import importlib.metadata
    assert installed_mode and sys.flags.isolated and sys.dont_write_bytecode
    assert 'PYTHONPATH' not in os.environ and 'PYTHONHOME' not in os.environ
    assert '--synthetic-discovery' in sys.argv and '--appearance-records' in sys.argv
    assert not os.environ.get('AMPLIFIER_TEST_SHARED_WORK_HOME')
    expected = json.loads(Path(os.environ['AMPLIFIER_TEST_INSTALLED_IDENTITY']).read_text())
    package = Path(os.environ['AMPLIFIER_TEST_PACKAGE_ROOT']).resolve(strict=True)
    prefix = Path(sys.prefix).resolve()
    dist = importlib.metadata.distribution('amplifier-unified')
    base = Path(dist.locate_file('')).resolve()
    assert package == Path(dist.locate_file('amplifier_web')).resolve()
    assert base.is_relative_to(prefix) and package.is_relative_to(prefix)
    assert dist.read_text('WHEEL')
    assert not json.loads(dist.read_text('direct_url.json') or '{}').get('dir_info', {}).get('editable')
    files = expected['files']
    assert files and len(expected['wheelSha256']) == 64
    owned = {str(path) for path in dist.files or ()}
    assert set(files) <= owned
    for name, digest in files.items():
        relative = Path(name)
        path = base / relative
        assert not relative.is_absolute() and '..' not in relative.parts
        assert not path.is_symlink() and path.resolve().is_relative_to(base)
        assert hashlib.sha256(path.read_bytes()).hexdigest() == digest, name
    shipped = {str(path.relative_to(base)) for path in package.rglob('*')
               if path.is_file() and (path.suffix == '.py' or 'static' in path.relative_to(package).parts)}
    assert shipped <= set(files), 'Identity must cover every package Python/static file'
    roots = {Path(name).parts[0] for name in files
             if name.endswith('.py') and len(Path(name).parts) > 1}
    origins = {}
    for name, module in tuple(sys.modules.items()):
        if name.split('.')[0] not in roots:
            continue
        if getattr(module, '__file__', None):
            path = Path(module.__file__).resolve()
            assert path.is_relative_to(base), (name, path)
            relative = str(path.relative_to(base))
            assert relative in files, (name, relative)
            origins[name] = {'file': relative, 'sha256': files[relative]}
        for path in getattr(module, '__path__', ()):
            assert Path(path).resolve().is_relative_to(base), (name, path)
    return {'verified': True, 'isolated': True, 'noPythonPath': True,
            'fileCount': len(files), 'modules': origins}


class Runtime:
    def __init__(self):
        self.sent = []
        self.stopped = []
        self.started = []

    async def start(self, session, emit):
        self.started.append(session["id"])
        await emit("runtime.status", {"sessionId": session["id"], "status": "ready"})

    async def send(self, session, text, input_id, emit):
        if hasattr(self, 'provider_scenario'):
            resolved = await self.provider_scenario.dispatch(session)
            await emit("runtime.status", {"sessionId": session["id"], "status": "ready",
                       "report": {"effective_selection": resolved['effective']}})
        if '--startup-failure' in sys.argv and not self.sent:
            from amplifier_web.runtime import RuntimeStartupError
            await self.start_gate.wait()
            raise RuntimeStartupError('The conversation worker could not start. This attempt did not send your message.')
        self.sent.append({"sessionId": session["id"], "text": text})
        if '--chat-controls' in sys.argv:
            self.sent[-1].update(workspace=session['workspace'], bundle=session['bundle'],
                                 selection=session.get('selection'), attachments=session['messages'][-1].get('attachments', []))
        if hasattr(self, 'service'):
            binding = session.get('surfaceInputs', {}).get(input_id, {})
            context = self.service.surface_context.manifest(session['id'], [binding])
            if context['surfaces']:
                self.sent[-1]['surfaceContext'] = context
        await emit("assistant.message", {"sessionId": session["id"],
                   "inputId": input_id, "text": text if "--canvas-versions" in sys.argv else "Synthetic first response"})
        await emit("runtime.status", {"sessionId": session["id"], "status": "idle"})

    async def control(self, *args):
        return {}

    async def stop(self, sid, *, reason="stopped"):
        self.stopped.append(sid)
        await self.service.on_runtime_event("runtime.status", {"sessionId": sid, "status": "idle"})

    async def close(self):
        pass


async def seed_appearance_records(home, workspace):
    """Cold-start canaries, confined to this synthetic fixture's private home."""
    from amplifier_web.service import AppService
    from amplifier_web import appearance_packages
    service = AppService(home / 'app', workspace=str(workspace))
    try:
        service._state['theme'] = {'name': 'Retained legacy canary',
                                   'css': '#amp-one{--a-accent:#e94a9f}'}
        old = {'owner': 'retained-not-production', 'revision': 19,
               'values': {'appearanceId': 'reference', 'scheme': 'dark', 'accent': '#e94a9f'}}
        for key in ('appearance', 'reference-v1', 'shared-reference-v1', 'appearance-experiment-0801-v1'):
            service.shell.put('preferences', key, old)
        for kind in ('client', 'experiment-client-0801'):
            service.db.execute('INSERT OR REPLACE INTO shell_records VALUES (?,?,?)',
                               (kind, 'legacy-canary', json.dumps({'revision': 19, 'legacy': True})))
        if '--appearance-malformed' in sys.argv:
            service.shell.put('preferences', 'shared-reference-v2',
                              {'owner': 'invalid-owner', 'revision': 1, 'values': {}})
        root = home / 'app/themes'
        root.mkdir(exist_ok=True)
        (root / 'legacy.css').write_text('#amp-one{--a-accent:#e94a9f}')
        for version in (1, 2):
            manifest = {'type': 'appearance', 'formatVersion': version, 'name': 'Retained canary',
                        'stylesheet': 'theme.css'}
            if version == 2:
                manifest['base'] = 'reference-v1'
            (root / f'legacy-format{version}.zip').write_bytes(appearance_packages.encode({
                'appearance.json': json.dumps(manifest).encode(),
                'theme.css': b'#amp-one{--a-accent:#e94a9f}'}))
        service._save()
        (home / 'appearance-canary-sha256').write_text(appearance_record_hash(service))
    finally:
        await service.close()


def appearance_record_hash(service):
    """Only fixed synthetic canaries, never user records or a whole DB dump."""
    from amplifier_web.state_records import load
    rows = list(service.db.execute(
        "SELECT kind,id,value FROM shell_records WHERE (kind='preferences' AND id IN "
        "('appearance','reference-v1','shared-reference-v1','appearance-experiment-0801-v1')) "
        "OR kind IN ('client','experiment-client-0801') ORDER BY kind,id"))
    value = {'theme': load(service.db).get('theme'), 'rows': rows,
             'files': {p.name: hashlib.sha256(p.read_bytes()).hexdigest()
                       for p in sorted((service.data_dir / 'themes').iterdir()) if p.is_file()}}
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


def reservation_retirement_records(home, *, seed=False):
    """Upgrade canaries in this disposable fixture only, never a product API."""
    import sqlite3
    data = home / 'app'
    target = data / 'workspace-resources/reservations.sqlite3'
    if seed:
        from amplifier_web import task_resources, test_execution_settings
        from types import SimpleNamespace
        row, fresh = task_resources.prepare(data, 'historical-workspace', 'historical-owner',
            {'sessionId': 'historical-owner', 'principal': 'historical-owner'},
            {'kind': 'scratch-directory'}, 'historical-allocation')
        if fresh:
            task_resources.allocate(data, row)
        test_execution_settings.write(SimpleNamespace(data_dir=data), {
            'version': 1, 'queue': {'maxPending': 19},
            'profiles': {'browser-test': {'cpus': 3}},
            'concurrency': {'maxOwnedResources': 21, 'maxEnvironmentsPerChat': 4,
                'maxResourceReservations': 1, 'maxResourceReservationsPerChat': 1}})
        with sqlite3.connect(target) as db:
            db.execute('CREATE TABLE claims(id TEXT PRIMARY KEY, workspace TEXT, resource_key TEXT, root TEXT, status TEXT, body TEXT)')
            for status in ('held', 'uncertain'):
                db.execute('INSERT INTO claims VALUES(?,?,?,?,?,?)',
                    (status, 'historical-workspace', status, 'closed-chat', status, 'private malformed historical body'))
            db.execute('INSERT INTO commands VALUES(?,?,?)',
                ('historical-claim', 'original-fingerprint', '{"outcome":"reserved"}'))
    with sqlite3.connect(target) as db:
        retained = {table: db.execute(query).fetchall() for table, query in (
            ('claims', 'SELECT * FROM claims ORDER BY id'),
            ('command', "SELECT * FROM commands WHERE id='historical-claim'"),
            ('allocation', "SELECT * FROM allocations WHERE root='historical-owner'"))}
    return {'sha256': hashlib.sha256(json.dumps(retained, sort_keys=True).encode()).hexdigest(),
            'claims': len(retained['claims']), 'allocations': len(retained['allocation'])}


async def main(home):
    from contextlib import nullcontext
    synthetic = '--synthetic-discovery' in sys.argv
    if any(flag in sys.argv for flag in ('--appearance-records', '--appearance-malformed')):
        if not synthetic or '--appearance-records' not in sys.argv:
            raise ValueError('Appearance record fixtures require --appearance-records --synthetic-discovery')
    if synthetic and any(flag in sys.argv for flag in ('--chat-controls', '--provider-resolution')):
        raise ValueError('--synthetic-discovery cannot replace a provider scenario')
    if '--voice-settings' in sys.argv:
        # Credential storage only; never inherit usable provider credentials.
        os.environ.pop('OPENAI_API_KEY', None)
        os.environ.pop('AMPLIFIER_VOICE_API_KEY', None)
    os.environ.update(
        AMPLIFIER_HOME=str(home / "shared-settings"),
        AMPLIFIER_WEB_HOME=str(home / "app"),
        AMPLIFIER_SESSION_STATE_HOME=str(home / "sessions"),
        AMPLIFIER_UNIFIED_IMPORT_HOME=str(home / "import-home"),
    )
    pre_import = None
    if pr36_mode:
        user_home = home / 'user'
        user_home.mkdir()
        os.environ.update(HOME=str(user_home), XDG_CACHE_HOME=str(home / 'cache'),
                          XDG_CONFIG_HOME=str(home / 'config'), XDG_DATA_HOME=str(home / 'data'))
        pre_import = pr36_installed_inputs()
        assert not pre_import['modules'], 'No wheel application module may precede isolated homes/input checks'
    # This sibling helper remains importable with -I and a fixture staged outside
    # the source checkout. Its application imports occur only after isolated homes.
    from configured_browser import synthetic_discovery
    # Set isolated homes before importing discovery owners. Keep replacements
    # installed through create_app, requests and full cleanup, including errors;
    # other browser scenarios retain their own probes.
    with synthetic_discovery() if synthetic else nullcontext():
        if '--appearance-records' in sys.argv:
            workspace = home / 'workspace'
            workspace.mkdir(exist_ok=True)
            await seed_appearance_records(home, workspace)
        await serve(home, pre_import=pre_import)


async def serve(home, *, pre_import=None):
    from configured_browser import seed_connection
    seed_connection(home / 'shared-settings')
    from aiohttp import web
    from amplifier_web.server import create_app
    installed_identity = None
    if installed_mode:
        import importlib.metadata
        import amplifier_web.server
        expected = json.loads(Path(os.environ['AMPLIFIER_TEST_INSTALLED_IDENTITY']).read_text())
        prefix = Path(sys.prefix).resolve()
        package = Path(amplifier_web.server.__file__).resolve().parent
        assert package.is_relative_to(prefix), (package, prefix)
        assert not package.is_relative_to('/workspace')
        assert not any(Path(p).resolve().is_relative_to('/workspace') for p in sys.path if p)
        dist = importlib.metadata.distribution('amplifier-unified')
        assert Path(dist.locate_file('')).resolve().is_relative_to(prefix)
        for name, digest in expected['files'].items():
            source = Path(dist.locate_file(name)).resolve()
            assert source.is_relative_to(prefix) and hashlib.sha256(source.read_bytes()).hexdigest() == digest, name
        installed_identity = {'verified': True, 'wheelSha256': expected['wheelSha256'],
            'fileCount': len(expected['files']), 'prefix': str(prefix),
            'server': str(package / 'server.py'), 'static': expected['static']}
    import amplifier_web
    package_root = Path(amplifier_web.__file__).resolve().parent
    expected_package_root = os.environ.get('AMPLIFIER_TEST_PACKAGE_ROOT')
    installed_package_verified = bool(expected_package_root) and package_root == Path(expected_package_root).resolve()
    if expected_package_root:
        assert installed_package_verified, 'Fixture imported source instead of the installed wheel'
    static_identity = {str(p.relative_to(package_root / 'static')): hashlib.sha256(p.read_bytes()).hexdigest()
                       for p in (package_root / 'static').rglob('*') if p.is_file()} if expected_package_root else None

    workspace = home / "workspace"
    workspace.mkdir(exist_ok=True)
    stored_copy_path = None
    if '--canvas-versions' in sys.argv:
        stored_copy_path = workspace / 'stored-copy.html'
        stored_copy_path.write_text('<p>Saved source α😀</p>\r\n<!--' + 'x' * 1000100 + '-->\r\n')
    runtime = Runtime()
    runtime.start_gate = asyncio.Event()
    if '--provider-resolution' in sys.argv:
        from provider_selection_scenario import Scenario
        runtime.provider_scenario = Scenario(home)
    elif '--chat-controls' in sys.argv:
        preferred_model = ['first']
        from amplifier_web.setup import SetupManager
        from amplifier_web.host.config import write_private
        def save_provider_settings():
            write_private(home / 'shared-settings/settings.yaml', json.dumps({'config': {'providers': [
                {'id': 'test-provider', 'module': 'provider-test', 'label': 'Test provider',
                 'config': {'model': preferred_model[0]}, 'enabled': True}]}}))
        save_provider_settings()
        discovery = {'mode': 'ready', 'calls': 0}
        async def probe(self,action,args,workspace):
            # Only the external provider boundary is synthetic. Configured
            # rows, connection identities, cached_probe and ProviderCatalog
            # remain production code for both draft and existing-chat reads.
            assert action in {'providers.models', 'providers.schema'}, action
            assert args.get('id') == 'test-provider' or args.get('module') == 'provider-test'
            if action == 'providers.models':
                discovery['calls'] += 1
                if discovery['mode'] == 'error':
                    raise ValueError('Synthetic model discovery failure')
            return {'models':[{'id':'first'},{'id':'chosen-model'}],
                    'modelsSupported': True, 'modelsProvenance': 'provider-api',
                    'providerMetadata':{'module':'provider-test','info':{'display_name':'Test provider'},
                    'configSchema':{'fields':[{'id':'reasoning_effort','choices':['low','high']}]}}}
        SetupManager.probe=probe
        import amplifier_web.draft_defaults as draft_defaults
        original_resolve_defaults = draft_defaults.resolve_defaults
        async def resolve_defaults(home,workspace,bundle=None,app_bundle=None,**kwargs):
            if kwargs.get('catalog'):
                return await original_resolve_defaults(home,workspace,bundle,app_bundle,**kwargs)
            return {'bundle':bundle or 'work','effective':{'instance':'test-provider','model':preferred_model[0]},
                    'providers':[{'id':'test-provider','info':{'display_name':'Test provider','defaults':{'model':preferred_model[0]}},
                    'configSchema':{'fields':[{'id':'reasoning_effort','choices':['low','high']}]}}]}
        draft_defaults.resolve_defaults=resolve_defaults
    if '--retention' in sys.argv:
        from amplifier_web.runtime import RuntimeManager
        # Settings exercise the actual manager policy without starting a model.
        runtime = RuntimeManager(command=[sys.executable, '-c', 'raise RuntimeError("Unexpected worker start in settings fixture")'])
    isolated_appearance = installed_mode and '--appearance-records' in sys.argv
    retirement_before = (reservation_retirement_records(home, seed=True)
                         if '--reservation-retirement' in sys.argv else None)
    app = await create_app(home / "app", workspace=str(workspace), runtime=runtime,
                           voice='--voice-settings' in sys.argv, background_updates=False,
                           **({'background_work': False, 'preload_providers': False}
                              if isolated_appearance else {}))
    app["control_token"] = "fixture-browser-control-token"
    runtime.service = app['service']
    appearance_before = (home / 'appearance-canary-sha256').read_text() if '--appearance-records' in sys.argv else None
    stalled_body_release = asyncio.Event()
    stalled_body_transports = []
    stalled_body_mode = os.environ.get('CANVAS_RENDERER_STALLED_BODY') == '1'
    if stalled_body_mode:
        # Test-only, one exact request marked by the renderer journey's route.
        # Run the complete production handler/auth first; never fabricate acceptance.
        @web.middleware
        async def stall_canvas_details_body(request, handler):
            response = await handler(request)
            identity = request.headers.get('X-Canvas-Renderer-Stall')
            if not identity or request.method != 'POST' or request.path != '/api/actions':
                return response
            payload = await request.json()
            assert request.headers.get('Authorization') == 'Bearer fixture-browser-control-token'
            assert identity == payload['id'] and payload['action'] == 'view.update'
            assert set(payload['args']) == {'sessionId', 'patch'}
            assert payload['args']['patch'] == {'canvasControlsExpanded': True}
            assert not stalled_body_transports, 'Only one stalled response is permitted'
            receipt = json.loads(response.body)
            assert response.status == 200 and receipt['accepted'] is True
            print(json.dumps({'canvasRendererStalledBody': {
                'event': 'accepted', 'id': identity, 'clientId': request.headers['X-Amplifier-Client'],
                'args': payload['args'], 'hostInstanceId': receipt['hostInstanceId'],
                'accepted': receipt['accepted'], 'status': response.status}}), flush=True)
            headers = response.headers.copy()
            headers['Content-Length'] = str(len(response.body))
            headers['X-Canvas-Renderer-Stalled-Request'] = identity
            stream = web.StreamResponse(status=response.status, headers=headers)
            stalled_body_transports.append(request.transport)
            await stream.prepare(request)
            await stream.write(response.body[:1])
            print(json.dumps({'canvasRendererStalledBody': {
                'event': 'headers-sent', 'id': identity, 'bodyBytesSent': 1,
                'bodyBytesTotal': len(response.body)}}), flush=True)
            await stalled_body_release.wait()
            # Shutdown aborts the transport before releasing this wait. Do not
            # send EOF or the remaining bytes and turn a stall into success.
            raise asyncio.CancelledError
        app.middlewares.insert(0, stall_canvas_details_body)
    if '--first-use' not in sys.argv:
        await runtime.service.dispatch('view.update', {'patch': {'setupJourney': 'done'}})
    if '--shared-work-seed-only' in sys.argv:
        from shared_work_scenario import install
        assert '--shared-work' in sys.argv and not (home / 'shared-work-manifest.json').exists()
        try:
            await install(app, runtime, manifest_path=home / 'shared-work-manifest.json')
        finally:
            await runtime.service.close()
        print(json.dumps({'sharedWorkSeed': {'complete': True, 'pid': os.getpid()}}), flush=True)
        return

    async def inspect(request):
        return web.json_response({"installedIdentity": installed_identity,
            "reservationRetirement": {'before': retirement_before,
                'current': reservation_retirement_records(home)} if retirement_before else None,
            "foundationCachePresent": (home / "app/foundation").exists(),
            "installedPackageVerified": installed_package_verified, "staticSha256": static_identity,
            "storedCopyPath": str(stored_copy_path) if stored_copy_path else None,
            "registeredWorkspaces": app["service"]._state["workspaces"], "sent": getattr(runtime, 'sent', []),
            "retention": getattr(getattr(runtime, 'retention', None), 'settings', None),
            "workerCount": len(getattr(runtime, 'workers', {})), "started": getattr(runtime, "started", []), "stopped": getattr(runtime, "stopped", [])})

    app.router.add_get("/fixture", inspect)
    if '--appearance-records' in sys.argv:
        async def appearance_records(request):
            if request.headers.get('Authorization') != 'Bearer fixture-browser-control-token':
                raise web.HTTPForbidden()
            service = app['service']
            current = appearance_record_hash(service)
            snapshot = service.appearance.read()
            saved = service.shell.get('preferences', 'shared-reference-v2')
            root = service.data_dir / 'appearance-library-v1'
            return web.json_response({
                'legacy': {'beforeSha256': appearance_before, 'currentSha256': current,
                           'unchanged': current == appearance_before},
                'production': {'present': saved is not None, 'revision': (saved or {}).get('revision', 0),
                               'values': snapshot.get('shared', {}).get('values'),
                               'namespace': snapshot.get('namespace'),
                               'availability': snapshot['availability'], 'error': snapshot.get('error'),
                               'code': snapshot.get('code')},
                'library': {'legacyNames': sorted(p.name for p in (service.data_dir / 'themes').iterdir()),
                            'newNames': sorted(p.name for p in root.iterdir()) if root.exists() else []},
                'sent': getattr(runtime, 'sent', []), 'started': getattr(runtime, 'started', [])})
        app.router.add_get('/fixture/appearance-records', appearance_records)
    if '--appearance-states' in sys.argv:
        async def appearance_status(request):
            # Synthetic lifecycle input to the real publication/projection path.
            # Never start a runtime or send a provider request for appearance QA.
            if request.headers.get('Authorization') != 'Bearer fixture-browser-control-token':
                raise web.HTTPForbidden()
            data = await request.json()
            if set(data) != {'sessionId', 'status'} or data['status'] not in {'idle', 'working', 'starting', 'stopping'}:
                raise web.HTTPBadRequest()
            await app['service'].on_runtime_event('runtime.status', data)
            return web.json_response({'ok': True})
        app.router.add_post('/fixture/appearance-status', appearance_status)
    if hasattr(runtime, 'provider_scenario'):
        runtime.provider_scenario.routes(app)
    if '--navigation-history' in sys.argv:
        async def history_message(request):
            service = app['service']
            session = service._session((await request.json())['sessionId'])
            await service.on_runtime_event('assistant.message', {
                'sessionId': session['id'], 'text': 'Open the related conversation.',
                'generationId': 'history-fixture-generation',
            })
            return web.json_response({'messageId': session['messages'][-1]['id']})
        app.router.add_post('/fixture/history-message', history_message)
    if '--startup-failure' in sys.argv:
        async def fail_startup(request):
            runtime.start_gate.set()
            return web.json_response({'ok': True})
        app.router.add_post('/fixture/fail-startup', fail_startup)
        async def report_selection(request):
            data = await request.json()
            await app['service'].on_runtime_event('runtime.status', {
                'sessionId': data['sessionId'], 'status': 'ready',
                'report': {'effective_selection': {'instance': 'test-provider', 'model': 'reported-model'}}})
            return web.json_response({'ok': True})
        app.router.add_post('/fixture/report-selection', report_selection)
    if '--chat-controls' in sys.argv:
        async def composer_eligibility(request):
            # Synthetic history classification only. Publish through the real
            # installed host so React/ProseMirror receive their actual props.
            if request.headers.get('Authorization') != 'Bearer fixture-browser-control-token':
                raise web.HTTPForbidden()
            data = await request.json()
            if (set(data) != {'sessionId', 'readOnlyReason'}
                    or not isinstance(data['readOnlyReason'], (str, type(None)))):
                raise web.HTTPBadRequest()
            service = app['service']
            service._session(data['sessionId'])['historyReadOnlyReason'] = data['readOnlyReason']
            service._publish()
            return web.json_response({'ok': True})
        app.router.add_post('/fixture/composer-eligibility', composer_eligibility)

        async def conversation_error(request):
            if request.headers.get('Authorization') != 'Bearer fixture-browser-control-token':
                raise web.HTTPForbidden()
            data = await request.json()
            if set(data) != {'sessionId'}:
                raise web.HTTPBadRequest()
            service = app['service']
            session = service._session(data['sessionId'])
            # Presentation seed only, confined to disposable test history.
            # No recovery, retry, provider or feedback operation runs.
            session.update(status='error', error='Synthetic context-limit failure.',
                           errorAt=time.time(), failure={
                'category': 'context_limit',
                'summary': 'Synthetic conversation reached its context limit.',
                'guidance': 'Saved messages are kept. Review recovery options. ' + 'long-provider-detail-' * 25,
                'recordedAt': time.time(),
            })
            service._publish()
            return web.json_response({'ok': True})
        app.router.add_post('/fixture/conversation-error', conversation_error)

        async def layout_status(request):
            if request.headers.get('Authorization') != 'Bearer fixture-browser-control-token':
                raise web.HTTPForbidden()
            data = await request.json()
            if set(data) != {'sessionId', 'status'} or data['status'] not in {'loading', 'retrying', 'ready'}:
                raise web.HTTPBadRequest()
            service = app['service']
            session = service._session(data['sessionId'])
            session['messages'] = []
            # TranscriptWindows owns the published history-error field. Seed its
            # synthetic unavailable entry rather than a session field that its
            # normal saved-history projection would overwrite.
            session['historyManaged'] = data['status'] == 'retrying'
            service.history.windows.initial[session['id']] = ({
                'status': 'unavailable',
                'error': 'Synthetic history read is unavailable. Original files are unchanged.',
            } if data['status'] == 'retrying' else {})
            service.event_log_view.windows.status[session['id']] = {
                'status': data['status'], 'current': data['status'] == 'ready'}
            session['workProjection'] = dict(service.event_log_view.windows.status[session['id']])
            service._publish()
            return web.json_response({'ok': True})
        app.router.add_post('/fixture/layout-status', layout_status)

        async def provider_preference(request):
            preferred_model[0] = (await request.json())['model']
            save_provider_settings()
            await app['service'].management.invalidate_configuration()
            return web.json_response({'ok': True})

        if '--provider-resolution' not in sys.argv:
            app.router.add_post('/fixture/provider-preference', provider_preference)
            async def model_discovery(request):
                if request.headers.get('Authorization') != 'Bearer fixture-browser-control-token':
                    raise web.HTTPForbidden()
                if request.method == 'POST':
                    data = await request.json()
                    if set(data) != {'mode'} or data['mode'] not in {'ready', 'error'}:
                        raise web.HTTPBadRequest()
                    # Change only the next external response. Do not clear or
                    # republish the cache: the UI must explicitly refresh it.
                    discovery['mode'] = data['mode']
                return web.json_response(discovery)
            app.router.add_get('/fixture/model-discovery', model_discovery)
            app.router.add_post('/fixture/model-discovery', model_discovery)

        async def activity(request):
            data = await request.json()
            service = app['service']
            session = service._session(data['sessionId'])
            session['status'] = data.get('status', 'working')
            session['workers'] = data.get('workers', [])
            service._publish()
            return web.json_response({'ok': True})

        plan_reports = {}

        async def plan_report(request):
            # The Plan section shows the checklist the agent last reported. It
            # cannot be seeded by writing session state: send one root todo
            # call and its result through the product's own observation path.
            from amplifier_web.execution_events import ExecutionEvents
            from amplifier_web.runtime import normalize_event
            data = await request.json()
            service, sid, op = app['service'], data['sessionId'], data.get('op', 'success')
            if op not in {'success', 'failure', 'malformed', 'clear'}:
                raise web.HTTPBadRequest()
            emitted, observer, count = plan_reports.setdefault(sid, None) or ([], None, 0)
            if observer is None:
                observer = ExecutionEvents(sid, emitted.append)
            count += 1
            plan_reports[sid] = (emitted, observer, count)
            call = f'fixture-plan-{count}'
            observer.hook(sid, 'tool:pre', {'session_id': sid, 'tool_name': 'todo', 'tool_call_id': call,
                'tool_input': {'action': 'update', 'todos': data.get('items', [])}})
            output = {'todos': 'invalid'} if op == 'malformed' else {'todos': []} if op == 'clear' else {'status': 'updated'}
            observer.hook(sid, 'tool:post', {'session_id': sid, 'tool_name': 'todo', 'tool_call_id': call,
                'result': {'success': op != 'failure', 'output': output}})
            for event in emitted:
                await service.on_runtime_event(*normalize_event(event, sid, 'fixture-plan-input'))
            emitted.clear()
            return web.json_response({'ok': True, 'plan': service._session(sid).get('_reportedPlan')})

        async def damage(request):
            from amplifier_web.resource_files import root
            service = app['service']
            aid = (await request.json())['artifactId']
            row = next(row for row in service.state['canvasArtifacts'] if row['id'] == aid)
            identity = row['body']['$resource']
            (root(service.db) / (identity + '.json')).unlink()
            service.db.execute('DELETE FROM state_resources WHERE id=?', (identity,))
            for record in service.clients.records.values():
                if record.get('canvas', {}).get('id') == aid:
                    record['canvas'] = {'id': 'stale', 'sessionId': 'different-chat', 'open': False}
            service._last_storage_sweep = 0
            service._publish()
            return web.json_response({'ok': True})

        app.router.add_post('/fixture/activity', activity)
        app.router.add_post('/fixture/plan-report', plan_report)
        app.router.add_post('/fixture/damage', damage)
    if '--shared-work' in sys.argv:
        from shared_work_scenario import install
        await install(app, runtime, manifest_path=home / 'shared-work-manifest.json')
    release_query_gate = lambda: None
    if '--scoped-query-control' in sys.argv:
        # Only this synthetic browser opts in. Target its visible Chats search,
        # not the independent Workspaces instance's queued search. A global
        # counter mistakes that second legitimate query for an automatic retry.
        # Delegate to the real process owner after release; no replacement pages.
        query_owner = app['service'].shell.resources.queries
        original_factory = query_owner.factory
        gate = asyncio.Event(); gate.set()
        catalog_paused = False
        def release_query_gate():
            nonlocal catalog_paused
            gate.set()
            if catalog_paused:
                catalog_paused = False
                app['service'].history.lock.release()
        query_mode, entered, target_client, target_resource = 'release', 0, None, 'sidebarSearch'
        query_events, query_invalidations = [], []
        original_invalidate = query_owner.resources.invalidate
        def record_invalidation(global_keys=None):
            original_invalidate(global_keys)
            task = asyncio.current_task()
            query_invalidations.append({"at": time.monotonic(), "fields": sorted(global_keys) if global_keys is not None else None,
                "task": task.get_coro().__qualname__ if task else None})
            del query_invalidations[:-32]
        query_owner.resources.invalidate = record_invalidation
        digest = lambda value: hashlib.sha256(repr(value).encode()).hexdigest()[:16]
        def controlled_factory(*args, **kwargs):
            projector = original_factory(*args, **kwargs)
            original_project = projector.project
            async def project(inputs, **options):
                nonlocal entered
                if inputs['operation'] == 'chats' and inputs['args']['section'] == ('recent' if target_resource == 'workHome' else 'search'):
                    job = query_owner.jobs.get(query_owner.active, {})
                    event = {'key': options.get('key'), 'at': time.monotonic(), 'fence': [digest(part) for part in job.get('fence', ())], 'mode': query_mode, 'interests': sorted({(item[2], item[3]) for item in job.get('interests', {}).values()})}
                    query_events.append(event)
                    del query_events[:-16]
                    targeted = any(item[0] == target_client and item[2:4] == ('chats', target_resource)
                                   for item in job.get('interests', {}).values())
                    event['targeted'] = targeted
                    if not targeted:
                        return await original_project(inputs, **options)
                    if query_mode == 'hold':
                        entered += 1
                        await gate.wait()
                    if query_mode == 'fail':
                        event['failureFenceCurrent'] = query_owner._fence(inputs['operation']) == job.get('fence')
                        event['failureAt'] = time.monotonic()
                        event['currentInterests'] = sum(query_owner._current(item) for item in job.get('interests', {}).values())
                        return {'status': 'retry', 'reason': 'worker_failed'}
                return await original_project(inputs, **options)
            projector.project = project
            return projector
        query_owner.factory = controlled_factory
        async def query_control(request):
            nonlocal query_mode, target_client, target_resource, catalog_paused
            if request.headers.get('Authorization') != 'Bearer fixture-browser-control-token':
                raise web.HTTPForbidden()
            if request.method == 'POST':
                payload = await request.json()
                mode, identity = payload.get('mode'), payload.get('clientId')
                resource = payload.get('resource', 'sidebarSearch')
                if not isinstance(identity, str) or identity not in app['service'].clients.records:
                    raise web.HTTPBadRequest()
                if mode not in {'hold', 'release', 'fail'}:
                    raise web.HTTPBadRequest()
                if resource not in {'sidebarSearch', 'workHome'}:
                    raise web.HTTPBadRequest()
                if mode == 'hold' and not catalog_paused:
                    # This phase proves retry suppression for one unchanged data
                    # generation. Wait for discovery already in flight, then
                    # defer its next reconciliation until the phase releases.
                    # Explicit canonical commands and query workers remain live.
                    await app['service'].history.lock.acquire()
                    catalog_paused = True
                target_client = identity
                target_resource = resource
                query_mode = mode
                if mode == 'hold':
                    gate.clear()
                elif mode == 'release':
                    release_query_gate()
                else:
                    gate.set()
            return web.json_response({'mode': query_mode, 'entered': entered, 'events': query_events,
                'catalogPaused': catalog_paused, 'invalidations': query_invalidations, 'epochs': query_owner.resources.epochs, 'at': time.monotonic(), 'currentFence': [digest(part) for part in query_owner._fence('chats')],
                'jobs': [{'key': digest(key), 'currentInterests': sum(query_owner._current(item) for item in job['interests'].values())} for key, job in query_owner.jobs.items()],
                'failures': [{'key': digest(key), 'until': value['until'], 'automatic': key in query_owner.retries,
                    'currentInterests': sum(query_owner._current(item) for item in value['interests'].values())} for key, value in list(query_owner.failures.items())[-16:]]})
        app.router.add_get('/fixture/scoped-query', query_control)
        app.router.add_post('/fixture/scoped-query', query_control)

        async def project_path(request):
            # A race at the command boundary, confined to disposable fixture folders.
            if request.headers.get('Authorization') != 'Bearer fixture-browser-control-token':
                raise web.HTTPForbidden()
            data = await request.json()
            path = Path(data['path']).resolve()
            if not path.is_relative_to(home.resolve()) or not path.is_dir():
                raise web.HTTPBadRequest()
            service = app['service']
            workspace = next(row for row in service.state['workspaces'] if row['id'] == data['workspaceId'])
            workspace['path'] = str(path)
            service._publish()
            return web.json_response({'ok': True})

        app.router.add_post('/fixture/project-path', project_path)
    if '--canvas-download-cookie' in sys.argv:
        async def browser_session(request):
            # Native browser downloads use the normal session cookie; the
            # fixture's injected renderer Authorization header is insufficient.
            if request.headers.get('Authorization') != 'Bearer fixture-browser-control-token':
                raise web.HTTPForbidden()
            from amplifier_web.auth import SESSION_COOKIE, new_session
            response = web.json_response({'issued': True})
            response.set_cookie(SESSION_COOKIE, new_session(app['session_secret']),
                                httponly=True, samesite='Strict', path='/')
            return response
        app.router.add_post('/fixture/browser-session', browser_session)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]
    url = f"http://127.0.0.1:{port}"
    app["allowed_origins"] = app["allowed_origins"] | {url}
    installed_proof = None
    if installed_mode and '--appearance-records' in sys.argv:
        # The installed lifecycle must exercise this listener's bundled entry,
        # not merely a source declaration or a filesystem manifest.
        import re
        from urllib.parse import urlsplit
        from aiohttp import ClientSession, ClientTimeout
        served = {}
        async with ClientSession(timeout=ClientTimeout(total=20),
                                 headers={'Authorization': 'Bearer fixture-browser-control-token'}) as client:
            async def fetched(path, relative):
                async with client.get(url + path) as response:
                    assert response.status == 200, (path, response.status)
                    body = await response.read()
                assert body == (package_root / 'static' / relative).read_bytes(), path
                served[relative] = {'bytes': len(body), 'sha256': hashlib.sha256(body).hexdigest()}
                return body
            index = await fetched('/', 'index.html')
            paths = re.findall(r'''(?:src|href)=["'](/[^"']+\.(?:js|css)(?:\?[^"']*)?)["']''',
                               index.decode())
            assert any(urlsplit(path).path.endswith('.js') for path in paths)
            assert any(urlsplit(path).path.endswith('.css') for path in paths)
            for path in paths:
                await fetched(path, urlsplit(path).path.lstrip('/'))
            for name in ('client-component.json', 'build.json'):
                await fetched('/' + name, name)
        installed_proof = {'installedIdentity': installed_identity, 'served': served,
                           'sourceMode': False, 'syntheticRuntime': True,
                           'case': 'malformed' if '--appearance-malformed' in sys.argv else 'normal',
                           'payloadAfterCleanup': False}
        if pr36_mode:
            installed_proof['strictPreImport'] = pre_import
            installed_proof['strictBefore'] = pr36_installed_inputs()
        proof_path = Path(os.environ['AMPLIFIER_TEST_ARTIFACTS']) / (
            'installed-host-' + installed_proof['case'] + '.json')
        assert not proof_path.exists()
        proof_path.write_text(json.dumps(installed_proof, sort_keys=True) + '\n')
    stopped = asyncio.Event()
    loop = asyncio.get_running_loop()
    # Windows event loops cannot register Unix signals; preserve fixture startup
    # there while POSIX qualification exercises graceful application teardown.
    shutdown_signals = (signal.SIGTERM, signal.SIGINT) if os.name == 'posix' else ()
    def stop_requested(signum):
        if '--shared-work' in sys.argv:
            print(json.dumps({'sharedWorkSignal': {
                'signal': signal.Signals(signum).name, 'at': time.monotonic()}}), flush=True)
        stopped.set()

    for signum in shutdown_signals:
        if '--shared-work' in sys.argv:
            loop.add_signal_handler(signum, stop_requested, signum)
        else:
            loop.add_signal_handler(signum, stopped.set)
    print(json.dumps({"url": url, "fixture": "empty-host-ui", "pid": os.getpid(), "base": url}), flush=True)
    try:
        await stopped.wait()
    finally:
        try:
            release_query_gate()
            if stalled_body_mode:
                for transport in stalled_body_transports:
                    transport.abort()
                stalled_body_release.set()
            await runner.cleanup()
            if installed_proof is not None:
                for name, digest in expected['files'].items():
                    source = Path(dist.locate_file(name)).resolve()
                    assert source.is_relative_to(prefix)
                    assert hashlib.sha256(source.read_bytes()).hexdigest() == digest, name
                installed_proof['payloadAfterCleanup'] = True
                if pr36_mode:
                    installed_proof['strictAfter'] = pr36_installed_inputs()
                proof_path.write_text(json.dumps(installed_proof, sort_keys=True) + '\n')
            if stalled_body_mode:
                print(json.dumps({'canvasRendererStalledBody': {
                    'event': 'cleanup-complete', 'stalledResponses': len(stalled_body_transports)}}), flush=True)
            if '--shared-work' in sys.argv:
                print(json.dumps({'sharedWorkCleanup': {'complete': True,
                    'at': time.monotonic(), **app['shared_work_wait_snapshot']()}}), flush=True)
        finally:
            for signum in shutdown_signals:
                loop.remove_signal_handler(signum)


if __name__ == "__main__":
    retained_home = os.environ.get('AMPLIFIER_TEST_SHARED_WORK_HOME')
    if retained_home:
        assert '--shared-work' in sys.argv
        directory = Path(retained_home).resolve(strict=True)
        assert directory.is_dir()
        asyncio.run(main(directory))
    else:
        with tempfile.TemporaryDirectory(prefix="amplifier-empty-host-") as directory:
            asyncio.run(main(Path(directory)))
