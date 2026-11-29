"""Actual AppService suggestion journey; scripted provider, private disposable state.

Adapted from the retained durable-pair PASS004 fixture. Production authentication,
capture, claim, result cache and parser stay intact. Only external discovery/PAM
and the provider completion are synthetic. Reopen never reseeds the saved home.
"""
from pathlib import Path
import asyncio
import copy
import hashlib
import json
import os
import signal
import sys
from contextlib import ExitStack
from types import SimpleNamespace
from unittest.mock import patch

ROOT, RUN, PHASE = Path(sys.argv[1]).resolve(), Path(sys.argv[2]).resolve(), sys.argv[3]
INSTALLED = os.environ.get('AMPLIFIER_TEST_INSTALLED_STATIC') == '1'
if not INSTALLED:
    sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / 'tests/fixtures'))
from configured_browser import synthetic_discovery, PROVIDER_ID, PROVIDER_MODULE, MODEL_ID
from aiohttp import web
from amplifier_core.message_models import TextBlock
from amplifier_web import server
from amplifier_web.setup import SetupManager
from amplifier_web.provider_catalog import model_key
from amplifier_web.suggestion_provider import complete, INSTRUCTION

SUGGESTION = 'Please review the next step.'


class NoTurns:
    def __init__(self):
        self.effects = []
        self.jobs = {}

    async def start(self, *args, **kwargs):
        self.effects.append('start')
        raise AssertionError('No conversation runtime may start')

    async def send(self, *args, **kwargs):
        self.effects.append('send')
        raise AssertionError('No conversation input may be sent')

    async def close(self):
        pass


async def main():
    assert PHASE in {'bootstrap', 'reopen'}
    package = Path(server.__file__).resolve().parent
    if INSTALLED:
        assert package == Path(os.environ['AMPLIFIER_TEST_INSTALLED_PACKAGE']).resolve()
        assert not package.is_relative_to(ROOT)
    else:
        assert package == ROOT / 'amplifier_web'
    component_path = package / 'static/client-component.json'
    component = json.loads(component_path.read_text())
    assert component['source']['revision'] == os.environ['AMPLIFIER_EXPECTED_CLIENT']
    if PHASE == 'bootstrap':
        RUN.mkdir(parents=True, exist_ok=False)
        (RUN / 'journal.jsonl').touch()
    else:
        assert json.loads((RUN / 'bootstrap-final.json').read_text())['cleaned'] is True
    home, workspace = RUN / 'home', RUN / 'workspace'
    workspace.mkdir(exist_ok=True)
    home.mkdir(exist_ok=True)
    os.environ.update(AMPLIFIER_HOME=str(home/'native'), AMPLIFIER_WEB_HOME=str(home/'app'),
                      AMPLIFIER_SESSION_STATE_HOME=str(home/'sessions'),
                      AMPLIFIER_UNIFIED_IMPORT_HOME=str(home/'legacy'))
    journal_path = RUN / 'journal.jsonl'

    def journal(kind, **values):
        with journal_path.open('a') as stream:
            stream.write(json.dumps({'event': kind, 'phase': PHASE, 'pid': os.getpid(), **values})+'\n')
            stream.flush()
            os.fsync(stream.fileno())

    def events():
        return [json.loads(line) for line in journal_path.read_text().splitlines()]

    runtime = NoTurns()
    stopped, release_unknown = asyncio.Event(), asyncio.Event()
    for sig in (signal.SIGINT, signal.SIGTERM):
        asyncio.get_running_loop().add_signal_handler(sig, stopped.set)
    seed = {} if PHASE == 'bootstrap' else json.loads((RUN/'seed.json').read_text())
    service = runner = None
    requests, writes = [], []
    readiness_held = False
    catalog = {'models': [{'id': MODEL_ID}], 'modelsSupported': True, 'modelsProvenance': 'fixture',
               'providerMetadata': {'module': PROVIDER_MODULE,
                                    'info': {'defaults': {'model': MODEL_ID}}, 'configSchema': {'fields': []}}}
    with ExitStack() as stack:
        stack.enter_context(synthetic_discovery())
        external_probe = SetupManager.probe

        async def probe(manager, action, args, probe_workspace):
            if action != 'suggestion.complete':
                return await external_probe(manager, action, args, probe_workspace)
            assert args['id'] == PROVIDER_ID and args['model'] == MODEL_ID
            assert callable(args['_admit']) and args['_admit']()
            records = [row for row in service.prompt_suggestions.records.values()
                       if row.get('task') is asyncio.current_task()]
            assert len(records) == 1
            record = records[0]
            sid = record['sessionId']
            assert PHASE == 'bootstrap', 'Reopen must restore without inference'
            assert not any(row['event'] == 'probe' and row['sessionId'] == sid for row in events())
            assert service.db.execute('SELECT source FROM suggestion_requests WHERE identity=?',
                                      (record['identity'],)).fetchone() == (record['_inputSource'],)
            assert not service.db.in_transaction
            journal('probe', sessionId=sid, requestId=record['requestId'], dispatchState=record['dispatchState'])
            if sid == seed['sessions']['unknown']:
                await release_unknown.wait()
                # Transport started, but no result is known. The real host owns
                # failure/claim handling; the fixture never rewrites its receipt.
                raise ConnectionError('Scripted transport outcome unavailable')
            if sid == seed['sessions']['paid']:
                raise RuntimeError('Scripted provider failure after admission')

            class ScriptedProvider:
                async def complete(self, request, **options):
                    assert request.model == MODEL_ID and request.tools == []
                    assert args['transcript'] == 'Human:\nPlan the next step.\n\nAssistant:\nThe plan is ready.'
                    journal('completion', sessionId=sid)
                    return SimpleNamespace(content=[TextBlock(text=json.dumps({'suggestion': SUGGESTION}))], usage=None)

            return await complete(ScriptedProvider(), {}, MODEL_ID, args['transcript'], {},
                                  effort=args.get('effort'), prompt=args.get('prompt', INSTRUCTION))

        stack.enter_context(patch.object(SetupManager, 'probe', probe))
        stack.enter_context(patch('amplifier_web.auth.authenticate_pam',
                                 lambda username, password: username == 'fixture' and password == 'fixture'))

        @web.middleware
        async def observe(request, handler):
            nonlocal readiness_held
            row = None
            if request.path == '/api/actions' and request.method == 'POST':
                body = await request.json()
                row = {'action': body.get('action'), 'args': body.get('args')}
                requests.append(row)
                if row['action'] in {'providers.configureSuggestions', 'providers.configure', 'settings.update',
                                     'conversation.configure', 'conversation.send', 'session.create'}:
                    writes.append(row)
                    raise AssertionError('No setup or conversation mutation in the browser journey')
                if (PHASE == 'bootstrap' and not readiness_held
                        and row['action'] == 'session.suggestion.request'
                        and row['args']['sessionId'] == seed['sessions']['ready']):
                    # Model the real race: the client observed idle, but work
                    # starts before its suggestion reaches the host. Publish
                    # working -> idle through control below; other real state
                    # reads may also observe working before the deferral arrives.
                    # No receipt, guard, capture, claim or cache is replaced.
                    async with service.lock:
                        service._session(seed['sessions']['ready'])['status'] = 'working'
                        service._save()
                        readiness_held = True
                        journal('readiness', status='working', published=False)
            response = await handler(request)
            if row and row['action'].startswith('session.suggestion.'):
                row['receipt'] = json.loads(response.body).get('result')
            return response

        try:
            app = await server.create_app(home/'app', workspace=workspace, runtime=runtime, voice=False,
                                          background_updates=False, background_work=False, preload_providers=False)
            service = app['service']
            app.middlewares.append(observe)
            assert not service.prompt_suggestions.records
            manager = service.prompt_suggestions.manager
            if PHASE == 'bootstrap':
                manager.store.update(home/'app', 'global', lambda settings: settings.update(
                    config={'providers': [{'id': PROVIDER_ID, 'module': PROVIDER_MODULE,
                                           'config': {'default_model': MODEL_ID}}]},
                    prompt_suggestions={'enabled': True, 'provider': PROVIDER_ID, 'model': MODEL_ID,
                                        'prompt': INSTRUCTION, 'effort': None, 'shareRecentConversation': True}))
                await service.dispatch('settings.update', {'patch': {'suggestedMessages': True}}, include_state=False)
                seed['sessions'] = {}
                for name in ('ready', 'paid', 'unknown'):
                    await service.dispatch('session.create', {'title': 'Suggestions '+name,
                                                             'workspace': str(workspace)}, include_state=False)
                    chat = service._session(service.state['selectedSessionId'])
                    chat.update(status='idle', historyManaged=False, historyLoaded=True,
                                deferRuntimeUntilInteraction=True)
                    human = service._message(chat, 'user', 'Plan the next step.', inputOrigin='ui',
                                             delivery={'status': 'accepted'})
                    reply = service._message(chat, 'assistant', 'The plan is ready.', sourceMessageId=human['id'])
                    seed['sessions'][name] = chat['id']
                    if name == 'ready':
                        seed.update(humanId=human['id'], lastId=reply['id'])
                await service.dispatch('session.select', {'id': seed['sessions']['ready']}, include_state=False)
                await service.dispatch('view.update', {'patch': {'workSurface': 'chat', 'panel': 'settings',
                                       'settingsSection': 'chat-input', 'setupJourney': 'done'}}, include_state=False)
                service._save()
                (RUN/'seed.json').write_text(json.dumps(seed))
            manager.catalog.put(model_key(manager.catalog_key({'id': PROVIDER_ID}, str(home/'app'))), copy.deepcopy(catalog))
            settings_before = service.prompt_suggestions.settings()[0]

            def facts():
                return {'seed': seed, 'events': events(), 'requests': requests, 'writes': writes,
                        'runtimeEffects': runtime.effects, 'settings': service.prompt_suggestions.settings()[0],
                        'savedPreferences': manager.config(str(home/'app')).settings.get('prompt_suggestions'),
                        'selectionBinding': manager.catalog_key({'id': PROVIDER_ID}, str(home/'app'), binding=True),
                        'settingsUnchanged': settings_before == service.prompt_suggestions.settings()[0],
                        'records': [service.prompt_suggestions.wire(row) for row in service.prompt_suggestions.records.values()],
                        'claims': service.db.execute('SELECT COUNT(*) FROM suggestion_requests').fetchone()[0],
                        'saved': service.db.execute('SELECT COUNT(*) FROM suggestion_success_cache').fetchone()[0]}

            async def info(request):
                return web.json_response(facts())

            async def control(request):
                assert request.headers.get('X-Suggestion-Fixture') == 'synthetic-control'
                body = await request.json()
                async with service.lock:
                    if body['kind'] == 'status':
                        assert body['session'] in ('ready', 'paid', 'unknown') and body['status'] in ('working', 'idle')
                        chat = service._session(seed['sessions'][body['session']])
                        chat['status'] = body['status']
                    elif body['kind'] == 'release-unknown':
                        release_unknown.set()
                        return web.json_response({'released': True})
                    else:
                        raise AssertionError('Unknown fixture transition')
                    service._save()
                    service._publish_changes(sessions={chat['id']})
                    return web.json_response({'changed': True})

            app.router.add_get('/api/fixture/suggestions', info)
            app.router.add_post('/api/fixture/suggestions', control)
            runner = web.AppRunner(app)
            await runner.setup()
            port = 0 if PHASE == 'bootstrap' else json.loads((RUN/'listener.json').read_text())['port']
            site = web.TCPSite(runner, '127.0.0.1', port)
            await site.start()
            port = site._server.sockets[0].getsockname()[1]
            if PHASE == 'bootstrap':
                (RUN/'listener.json').write_text(json.dumps({'port': port}))
            origin = 'http://127.0.0.1:'+str(port)
            app['allowed_origins'] |= {origin}
            print(json.dumps({'origin': origin, 'pid': os.getpid(), 'phase': PHASE, 'seed': seed,
                              'package': str(package), 'installed': INSTALLED,
                              'component': {key: component[key] for key in ('source', 'build')},
                              'componentSha256': hashlib.sha256(component_path.read_bytes()).hexdigest(),
                              'initial': facts()}), flush=True)
            await stopped.wait()
            assert not writes and not runtime.effects and facts()['settingsUnchanged']
        finally:
            try:
                if service and 'facts' in locals():
                    (RUN/(PHASE+'-facts.json')).write_text(json.dumps(facts(), indent=2))
            finally:
                if runner:
                    await runner.cleanup()
                elif service:
                    await service.close()
                (RUN/(PHASE+'-final.json')).write_text(json.dumps({'cleaned': True, 'pid': os.getpid()}))


if __name__ == '__main__':
    asyncio.run(main())
