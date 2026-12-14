from argparse import Namespace
import asyncio
import json
import ssl
from types import SimpleNamespace
import aiohttp
from aiohttp import web
import pytest
from amplifier_web.auth import data_identity
from amplifier_web.server import create_app
from amplifier_web.headless import _connection_context, _existing_host, run
from test_service import Runtime

async def test_access_command_saves_without_chat_or_work_and_respects_overrides(aiohttp_server, tmp_path, capsys):
    runtime = Runtime()
    app = await create_app(tmp_path, preload_providers=False, workspace=tmp_path,
                           runtime=runtime, voice=False, background_updates=False)
    service = app['service']
    server = await aiohttp_server(app)
    args = Namespace(port=server.port, data_dir=str(tmp_path), workspace=str(tmp_path),
                     command='access', mode='full', scope='app', session=None, json=True)
    before = [row['id'] for row in service.state['sessions']]
    assert await run(args) == 0
    result = json.loads(capsys.readouterr().out)
    assert result['mode'] == 'full' and result['source'] == 'app'
    assert [row['id'] for row in service.state['sessions']] == before
    assert not runtime.sent
    await service.dispatch('session.create', {'title': 'Explicit Ask'})
    target = service._session()['id']
    args.scope, args.session, args.mode = 'session', target, 'ask'
    assert await run(args) == 0
    assert json.loads(capsys.readouterr().out)['mode'] == 'ask'
    args.scope, args.mode = 'app', 'full'
    assert await run(args) == 0
    result = json.loads(capsys.readouterr().out)
    assert result['mode'] == 'ask' and result['source'] == 'session'
    args.scope, args.mode = 'session', 'inherit'
    assert await run(args) == 0
    result = json.loads(capsys.readouterr().out)
    assert result['mode'] == 'full' and result['source'] == 'app'
    args.scope, args.session, args.mode = 'app', None, 'ask'
    assert await run(args) == 0
    assert json.loads(capsys.readouterr().out)['mode'] == 'ask'
    assert not runtime.sent


@pytest.mark.parametrize('resume', [False, True])
async def test_run_full_preference_precedes_work_and_remains_saved(aiohttp_server, tmp_path, capsys, resume):
    class InspectRuntime(Runtime):
        async def send(self, session, *args):
            assert service.access_mode.full(session)
            await super().send(session, *args)

    runtime = InspectRuntime()
    app = await create_app(tmp_path, preload_providers=False, workspace=tmp_path,
                           runtime=runtime, voice=False, background_updates=False)
    service = app['service']
    target = None
    if resume:
        await service.dispatch('session.create', {'title': 'Existing task'})
        target = service._session()['id']
    server = await aiohttp_server(app)
    args = Namespace(port=server.port, data_dir=str(tmp_path), workspace=str(tmp_path),
                     command='run', resume=target, access='full', prompt='Work unattended',
                     bundle=None, provider=None, model=None, max_tokens=None, timeout=5, output_format='json')
    assert await run(args) == 0
    result = json.loads(capsys.readouterr().out)
    assert result['response'] == 'Test transport result'
    assert target is None or result['sessionId'] == target
    mode = service.access_mode.snapshot(service._session(result['sessionId']))
    assert mode['mode'] == 'full' and mode['source'] == 'session'


async def test_headless_json_is_same_runtime_with_target_session(aiohttp_server,tmp_path,capsys):
    runtime=Runtime()
    app=await create_app(tmp_path, preload_providers=False,workspace=tmp_path,runtime=runtime,voice=False,background_updates=False)
    server=await aiohttp_server(app)
    args=Namespace(port=server.port,data_dir=str(tmp_path),workspace=str(tmp_path),resume=None,command='run',prompt='One shot',bundle='anchors',provider=None,model=None,max_tokens=None,timeout=5,output_format='json')
    assert await run(args)==0
    result=json.loads(capsys.readouterr().out)
    assert result['response']=='Test transport result'
    assert runtime.sent[0][0]==result['sessionId']
    assert app['service']._session()['messages'][0]['text']=='One shot'

async def test_headless_uses_verified_configured_https_origin_without_creating_runner(aiohttp_server, tmp_path, capsys, monkeypatch):
    from amplifier_web.deployment import load_server_config
    from amplifier_web.tls import setup_local_ca, ssl_context

    configured = setup_local_ca(tmp_path, load_server_config(tmp_path))
    runtime = Runtime()
    app = await create_app(tmp_path, preload_providers=False, workspace=tmp_path, runtime=runtime, voice=False,
                           background_updates=False, server_config=configured)
    server = await aiohttp_server(app, ssl=ssl_context(tmp_path, configured))
    config = {**configured, "public_origins": [f"https://127.0.0.1:{server.port}"]}
    args = Namespace(port=server.port, data_dir=str(tmp_path), workspace=str(tmp_path), resume=None, command="run",
                     prompt="Remote task", bundle="anchors", provider=None, model=None, max_tokens=None, timeout=5,
                     output_format="json")
    monkeypatch.setattr("amplifier_web.headless.web.AppRunner",
                        lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError("remote host must not create AppRunner")))
    assert await run(args, config=config) == 0
    assert json.loads(capsys.readouterr().out)["response"] == "Test transport result"
    assert runtime.sent


def _supplied_tls(tmp_path, monkeypatch, *, wrong_hostname=False):
    from amplifier_web.deployment import load_server_config
    from amplifier_web.tls import setup_local_ca

    issuer, home = tmp_path / 'issuer', tmp_path / 'host'
    with monkeypatch.context() as patch:
        if wrong_hostname:
            patch.setattr('amplifier_web.tls._names', lambda config: (['wrong.example'], []))
        setup_local_ca(issuer, load_server_config(issuer))
    config = load_server_config(home)
    config['tls'] = {'method': 'ca', 'cert': str(issuer / 'config/tls/leaf.crt'),
                     'key': str(issuer / 'config/tls/leaf.key')}
    monkeypatch.setenv('SSL_CERT_FILE', str(issuer / 'config/tls/ca.crt'))
    return home, config


@pytest.mark.parametrize('stale_ca', [False, True])
async def test_supplied_tls_uses_normal_trust_without_app_ca(aiohttp_server, tmp_path, capsys, monkeypatch, stale_ca):
    from amplifier_web.deployment import load_server_config
    from amplifier_web.tls import setup_local_ca, ssl_context

    home, config = _supplied_tls(tmp_path, monkeypatch)
    if stale_ca:
        setup_local_ca(home, load_server_config(home))
    runtime = Runtime()
    app = await create_app(home, preload_providers=False, workspace=home, runtime=runtime, voice=False,
                           background_updates=False, server_config=config)
    server = await aiohttp_server(app, ssl=ssl_context(home, config))
    config['public_origins'] = [f'https://127.0.0.1:{server.port}']
    args = Namespace(port=server.port, data_dir=str(home), workspace=str(home),
                     command='access', mode='full', scope='app', session=None, json=True)
    before = [row['id'] for row in app['service'].state['sessions']]
    monkeypatch.setattr('amplifier_web.headless.web.AppRunner',
                        lambda *args, **kwargs: pytest.fail('Verified host must not create AppRunner'))
    assert await run(args, config=config) == 0
    result = json.loads(capsys.readouterr().out)
    assert result['mode'] == 'full' and result['source'] == 'app'
    assert [row['id'] for row in app['service'].state['sessions']] == before
    assert not runtime.sent


@pytest.mark.parametrize('failure', ['issuer', 'hostname'])
async def test_supplied_tls_verification_failure_never_starts_local_host(aiohttp_server, tmp_path, monkeypatch, failure):
    from amplifier_web.deployment import load_server_config
    from amplifier_web.tls import setup_local_ca, ssl_context

    home, config = _supplied_tls(tmp_path, monkeypatch, wrong_hostname=failure == 'hostname')
    if failure == 'issuer':
        other = tmp_path / 'other-issuer'
        setup_local_ca(other, load_server_config(other))
        monkeypatch.setenv('SSL_CERT_FILE', str(other / 'config/tls/ca.crt'))
    requests = []
    app = web.Application()
    async def health(request):
        requests.append(request.path)
        return web.json_response({'app': 'amplifier-unified', 'dataIdentity': data_identity(home)})
    app.router.add_get('/api/health', health)
    server = await aiohttp_server(app, ssl=ssl_context(home, config))
    config['public_origins'] = [f'https://127.0.0.1:{server.port}']
    args = Namespace(port=server.port, data_dir=str(home), workspace=str(home),
                     command='access', mode='full', scope='app', session=None, json=True)
    monkeypatch.setattr('amplifier_web.headless.web.AppRunner',
                        lambda *args, **kwargs: pytest.fail('Certificate failure must not create AppRunner'))
    with pytest.raises(aiohttp.ClientConnectorCertificateError):
        await run(args, config=config)
    assert requests == []


def test_app_owned_tls_still_requires_its_ca(tmp_path):
    config = {'tls': {'method': 'ca', 'cert': 'config/tls/leaf.crt', 'key': 'config/tls/leaf.key'}}
    with pytest.raises(ValueError, match='app-owned local CA'):
        _connection_context(tmp_path, config)


@pytest.mark.parametrize('later', ['matching', 'wrong_identity', 'absent', 'cancelled'])
async def test_certificate_error_keeps_later_origin_and_cancellation_semantics(later):
    error = aiohttp.ClientConnectorCertificateError(
        SimpleNamespace(host='untrusted.example', port=443, is_ssl=True), ssl.CertificateError('Test issuer'))
    cancelled = asyncio.CancelledError()
    calls = []
    class Reply:
        status = 200
        async def __aenter__(self):
            return self
        async def __aexit__(self, *args):
            pass
        async def json(self):
            return {'app': 'amplifier-unified', 'dataIdentity': 'wanted' if later == 'matching' else 'other'}
    class Client:
        def get(self, url, **kwargs):
            calls.append(url)
            if url.startswith('https://untrusted.example'):
                raise error
            if later == 'absent':
                raise aiohttp.ClientConnectionError('Unavailable')
            if later == 'cancelled':
                raise cancelled
            return Reply()
    origins = ['https://untrusted.example', 'https://later.example']
    if later == 'matching':
        assert await _existing_host(Client(), origins, 'wanted') == origins[1]
    elif later == 'wrong_identity':
        with pytest.raises(ValueError, match='different or older host'):
            await _existing_host(Client(), origins, 'wanted')
    else:
        with pytest.raises(type(cancelled if later == 'cancelled' else error)) as caught:
            await _existing_host(Client(), origins, 'wanted')
        assert caught.value is (cancelled if later == 'cancelled' else error)
    assert calls == [base + '/api/health' for base in origins]


async def test_unreachable_host_keeps_passive_local_access_fallback(tmp_path, unused_tcp_port, capsys, monkeypatch):
    runtime, created = Runtime(), []
    async def local_app(*args, **kwargs):
        assert kwargs['background_work'] is kwargs['preload_providers'] is kwargs['voice'] is False
        app = await create_app(*args, runtime=runtime, **kwargs)
        created.append(app)
        return app
    monkeypatch.setattr('amplifier_web.server.create_app', local_app)
    args = Namespace(port=unused_tcp_port, data_dir=str(tmp_path), workspace=str(tmp_path),
                     command='access', mode='full', scope='app', session=None, json=True)
    assert await run(args) == 0
    assert json.loads(capsys.readouterr().out)['mode'] == 'full'
    assert len(created) == 1 and not runtime.sent


async def test_explicit_target_not_changed_by_selected_conversation(tmp_path):
    from amplifier_web.service import AppService
    service=AppService(tmp_path,Runtime(),workspace=tmp_path)
    await service.dispatch('session.create',{'title':'Target'})
    target=service._session()['id']
    await service.dispatch('session.create',{'title':'Other'})
    await service.dispatch('conversation.send',{'sessionId':target,'text':'Targeted'})
    await asyncio.gather(*service.tasks)
    assert not service._session()['messages']
    assert service._session(target)['messages'][0]['text']=='Targeted'
    await service.close()


async def test_headless_result_survives_browser_switching_to_another_chat(aiohttp_server, tmp_path, capsys):
    class SwitchingRuntime(Runtime):
        async def send(self, session, text, input_id, emit):
            await app['service'].dispatch('session.select', {'id': other})
            await super().send(session, text, input_id, emit)

    runtime = SwitchingRuntime()
    app = await create_app(tmp_path, preload_providers=False, workspace=tmp_path,
                           runtime=runtime, voice=False, background_updates=False)
    service = app['service']
    await service.dispatch('session.create', {'title': 'Terminal target'})
    target = service._session()['id']
    await service.dispatch('session.create', {'title': 'Browser conversation'})
    other = service._session()['id']
    server = await aiohttp_server(app)
    args = Namespace(port=server.port, data_dir=str(tmp_path), workspace=str(tmp_path),
                     resume=target, command='run', prompt='Keep working here', bundle=None,
                     provider=None, model=None, max_tokens=None, timeout=3, output_format='json')
    assert await run(args) == 0
    result = json.loads(capsys.readouterr().out)
    assert result['sessionId'] == target
    assert result['response'] == 'Test transport result'
    assert service.state['selectedSessionId'] == other
    public = next(row for row in service.browser_state()['sessions'] if row['id'] == target)
    assert public['messages'] == []  # Browser summaries intentionally omit inactive messages.
    assert not service._session(other)['messages']


async def test_headless_approval_stays_scoped_when_browser_switches(aiohttp_server, tmp_path, capsys, monkeypatch):
    import io
    from amplifier_web.service import AppError

    class ApprovalRuntime(Runtime):
        async def send(self, session, text, input_id, emit):
            self.admitted = (session, text, input_id, emit)
            await service.dispatch('session.select', {'id': other})
            await emit('approval.requested', {'sessionId': session['id'], 'id': 'permission', 'prompt': 'Allow target tool?'})
            with pytest.raises(AppError, match='answered by the user'):
                await service.dispatch('approval.respond', {'sessionId': session['id'], 'id': 'permission', 'decision': 'allow'},
                                       origin='agent', caller_session_id=session['id'])

        async def approval(self, session_id, approval_id, decision):
            self.response = (session_id, approval_id, decision)
            await super().send(*self.admitted)

    runtime = ApprovalRuntime()
    app = await create_app(tmp_path, preload_providers=False, workspace=tmp_path,
                           runtime=runtime, voice=False, background_updates=False)
    service = app['service']
    await service.dispatch('session.create', {'title': 'Terminal target'})
    target = service._session()['id']
    await service.dispatch('session.create', {'title': 'Browser conversation'})
    other = service._session()['id']
    await service.on_runtime_event('approval.requested', {'sessionId': other, 'id': 'permission', 'prompt': 'A different pending permission'})
    server = await aiohttp_server(app)
    monkeypatch.setattr('sys.stdin', io.StringIO(''))
    args = Namespace(port=server.port, data_dir=str(tmp_path), workspace=str(tmp_path),
                     resume=target, command='run', prompt='Need a tool', bundle=None,
                     provider=None, model=None, max_tokens=None, timeout=3, output_format='json')
    assert await run(args) == 0
    assert json.loads(capsys.readouterr().out)['response'] == 'Test transport result'
    assert runtime.response == (target, 'permission', 'deny')
    assert service._session(target)['approvals'][0]['status'] == 'deny'
    assert service._session(other)['approvals'][0]['status'] == 'pending'
    assert service.state['selectedSessionId'] == other

@pytest.mark.parametrize('interactive', [False, True])
async def test_full_access_headless_leaves_pending_decisions_to_host(aiohttp_server, tmp_path, capsys, monkeypatch, interactive):
    import io

    class NoInput(io.StringIO):
        def isatty(self):
            return interactive

        def readline(self, *args):
            raise AssertionError('Full access must not ask for terminal input')

    class ApprovalRuntime(Runtime):
        def __init__(self):
            super().__init__()
            self.responses = []

        async def send(self, session, text, input_id, emit):
            self.admitted = (session, text, input_id, emit)
            await emit('approval.requested', {'sessionId': session['id'], 'id': 'permission',
                'prompt': 'Allow target tool?', 'options': ['allow', 'deny']})

        async def approval(self, session_id, approval_id, decision):
            self.responses.append((session_id, approval_id, decision))
            await super().send(*self.admitted)

    runtime = ApprovalRuntime()
    app = await create_app(tmp_path, preload_providers=False, workspace=tmp_path,
                           runtime=runtime, voice=False, background_updates=False)
    service = app['service']
    await service.dispatch('session.create', {'title': 'Unattended task'})
    target = service._session()['id']
    access = (await service.dispatch('access.get', {'sessionId': target}))['result']
    await service.dispatch('access.set', {'sessionId': target, 'scope': 'session',
        'mode': 'full', 'expectedRevision': access['revision']})
    settled = await asyncio.gather(*list(service.tasks), return_exceptions=True)
    assert all(result is None or isinstance(result, asyncio.CancelledError) for result in settled)
    observed = asyncio.Event()
    responses = []
    dispatch, settle = service.dispatch, service.access_mode.settle

    async def observe(action, args, *positional, **kwargs):
        result = await dispatch(action, args, *positional, **kwargs)
        if action == 'access.get':
            observed.set()
        elif action == 'approval.respond':
            responses.append(args)
        return result

    async def pending_settle(sid):
        # Hold the host decision until the terminal sees the pending request.
        # The terminal must consult standing mode rather than answer it itself.
        await asyncio.wait_for(observed.wait(), 2)
        await settle(sid)

    monkeypatch.setattr(service, 'dispatch', observe)
    monkeypatch.setattr(service.access_mode, 'settle', pending_settle)
    monkeypatch.setattr('sys.stdin', NoInput())
    server = await aiohttp_server(app)
    args = Namespace(port=server.port, data_dir=str(tmp_path), workspace=str(tmp_path),
        resume=target, command='run', prompt='Unattended work', bundle=None,
        provider=None, model=None, max_tokens=None, timeout=3, output_format='json')
    assert await run(args) == 0
    output = capsys.readouterr()
    assert json.loads(output.out)['response'] == 'Test transport result'
    assert 'Allow this operation?' not in output.err
    assert responses == []
    assert runtime.responses == [(target, 'permission', 'allow')]
    approval = service._session(target)['approvals'][0]
    assert approval['status'] == 'allow' and approval['approvedBy'] == 'full-access'


async def test_management_result_correlates_exact_command(tmp_path):
    from amplifier_web.service import AppService
    from amplifier_web.management import Management
    service=AppService(tmp_path,Runtime(),workspace=tmp_path);service.management=Management(service)
    await service.dispatch('notifications.get',{},command_id='fresh')
    await asyncio.gather(*service.tasks)
    assert service.state['managementResults']['fresh']['phase']=='ready'
    await service.close()


async def test_existing_host_refuses_another_data_directory(aiohttp_server, tmp_path):
    app=web.Application()
    async def health(request):
        return web.json_response({'app':'amplifier-unified','dataIdentity':data_identity(tmp_path/'other')})
    app.router.add_get('/api/health',health)
    server=await aiohttp_server(app)
    async with aiohttp.ClientSession() as client:
        with pytest.raises(ValueError,match='different or older host'):
            await _existing_host(client,[str(server.make_url('')).rstrip('/')],data_identity(tmp_path/'wanted'))


async def test_headless_continue_uses_catalog_when_browser_page_is_empty(aiohttp_server, tmp_path, capsys):
    runtime = Runtime()
    app = await create_app(tmp_path, preload_providers=False, workspace=tmp_path,
                           runtime=runtime, voice=False, background_updates=False)
    service = app['service']
    await service.dispatch('session.create', {'title': 'Saved independent chat'})
    target = service._session()['id']
    empty = tmp_path / 'empty-workspace'
    empty.mkdir()
    service.state['workspaces'].append({'id': 'empty', 'name': 'Empty', 'path': str(empty), 'available': True})
    service.state.update(selectedWorkspaceId='empty', selectedSessionId=None)
    service.state['view'].update(navChatScope='workspace', navFilter='no matching titles')
    service._publish()
    assert service.browser_state()['sessions'] == []
    server = await aiohttp_server(app)
    args = Namespace(port=server.port, data_dir=str(tmp_path), workspace=str(tmp_path),
                     resume=None, command='continue', prompt='Continue the saved chat', bundle=None,
                     provider=None, model=None, max_tokens=None, timeout=3, output_format='json')
    assert await run(args) == 0
    assert json.loads(capsys.readouterr().out)['sessionId'] == target
    assert len(service.state['sessions']) == 1


@pytest.mark.parametrize('selected_kind', ['worker', 'root', 'none'])
@pytest.mark.parametrize('dormant', [False, True])
async def test_headless_continue_selects_only_roots_implicitly(aiohttp_server, tmp_path, capsys, selected_kind, dormant):
    runtime = Runtime()
    app = await create_app(tmp_path, preload_providers=False, workspace=tmp_path, runtime=runtime, voice=False,
                           background_updates=False)
    service = app['service']
    await service.dispatch('session.create', {'title': 'Older independent chat'})
    older_root = service._session()['id']
    await service.dispatch('session.create', {'title': 'Recent independent chat'})
    recent_root = service._session()['id']
    await service.dispatch('session.create', {'title': 'Saved subagent'})
    worker = service._session()
    worker.update(sessionKind='worker', parentId=recent_root, nativeParentId=recent_root)
    assert service.state['sessions'][0]['id'] == worker['id']
    service.state['selectedSessionId'] = {'worker': worker['id'], 'root': older_root, 'none': None}[selected_kind]
    if dormant:
        service._save()
        service._state['sessions'] = [worker]
    service._publish()
    server = await aiohttp_server(app)
    args = Namespace(port=server.port, data_dir=str(tmp_path), workspace=str(tmp_path), resume=None,
                     command='continue', prompt='Continue the chat', bundle=None, provider=None, model=None,
                     max_tokens=None, timeout=5, output_format='json')
    assert await run(args) == 0
    result = json.loads(capsys.readouterr().out)
    expected = older_root if selected_kind == 'root' else recent_root
    assert result['sessionId'] == expected
    assert runtime.sent == [(expected, 'Continue the chat', service._session(expected)['messages'][0]['inputId'])]
    assert worker['messages'] == []


async def test_headless_run_keeps_automatic_naming(aiohttp_server, tmp_path, capsys):
    from amplifier_web.naming import automatic
    runtime = Runtime()
    app = await create_app(tmp_path, preload_providers=False, workspace=tmp_path, runtime=runtime, voice=False,
                           background_updates=False)
    server = await aiohttp_server(app)
    prompt = "Use the bash tool to run 'git status' here, then tell me in one sentence what it says"
    args = Namespace(port=server.port, data_dir=str(tmp_path), workspace=str(tmp_path), resume=None, command='run',
                     prompt=prompt, bundle='anchors', provider=None, model=None, max_tokens=None, timeout=5,
                     output_format='json')
    assert await run(args) == 0
    session = app['service']._session(json.loads(capsys.readouterr().out)['sessionId'])
    assert session['titleSource'] != 'manual'
    assert automatic(session)
    assert session['title'] == "Use the bash tool to run 'git status' here, then tell me in…"


async def test_headless_tool_uses_one_hidden_internal_session(aiohttp_server, tmp_path, capsys):
    from amplifier_web.session_navigation import is_top_level

    class ToolRuntime(Runtime):
        def __init__(self):
            super().__init__()
            self.calls = []

        async def control(self, sid, operation, values):
            self.calls.append((sid, operation, values.get('name')))
            return {'ok': True}

    runtime = ToolRuntime()
    app = await create_app(tmp_path, preload_providers=False, workspace=tmp_path, runtime=runtime, voice=False,
                           background_updates=False)
    service = app['service']
    await service.dispatch('session.create', {})
    visible = service._session()['id']
    server = await aiohttp_server(app)
    for _ in range(2):
        args = Namespace(port=server.port, data_dir=str(tmp_path), workspace=str(tmp_path), resume=None,
                         command='tool', name='read_file', args='{"path": "x"}', bundle=None, timeout=5, access='full')
        assert await run(args) == 0
        assert json.loads(capsys.readouterr().out) == {'ok': True}
    internal = [row for row in service.state['sessions'] if row.get('sessionPurpose') == 'terminal-tool']
    assert len(internal) == 1
    assert internal[0]['sessionKind'] == 'internal'
    assert service.access_mode.full(internal[0])
    assert not is_top_level(internal[0])
    assert [call[0] for call in runtime.calls] == [internal[0]['id']] * 2
    assert service.state['selectedSessionId'] == visible
    assert [row['id'] for row in service.state['sessions'] if is_top_level(row)] == [visible]

async def test_hidden_tool_permission_uses_operator_access_lookup(aiohttp_server, tmp_path, capsys, monkeypatch):
    import io

    class ToolRuntime(Runtime):
        async def control(self, sid, operation, values):
            self.waiter = asyncio.get_running_loop().create_future()
            await service.on_runtime_event('approval.requested', {'sessionId': sid,
                'id': 'tool-permission', 'prompt': 'Allow tool?', 'options': ['allow', 'deny']})
            decision = await asyncio.wait_for(self.waiter, 2)
            return {'decision': decision}

        async def approval(self, sid, identity, decision):
            assert service._session(sid)['sessionKind'] == 'internal'
            assert identity == 'tool-permission'
            self.waiter.set_result(decision)

    runtime = ToolRuntime()
    app = await create_app(tmp_path, preload_providers=False, workspace=tmp_path,
                           runtime=runtime, voice=False, background_updates=False)
    service = app['service']
    server = await aiohttp_server(app)
    monkeypatch.setattr('sys.stdin', io.StringIO(''))
    args = Namespace(port=server.port, data_dir=str(tmp_path), workspace=str(tmp_path),
                     command='tool', name='read_file', args='{}', bundle=None, resume=None, timeout=3)
    assert await run(args) == 0
    assert json.loads(capsys.readouterr().out) == {'decision': 'deny'}


async def test_headless_discovers_running_ipv6_local_host_without_starting_second_app(tmp_path, capsys, monkeypatch):
    import socket
    from amplifier_web.deployment import load_server_config, save_server_config
    try:
        probe = socket.socket(socket.AF_INET6, socket.SOCK_STREAM)
        probe.bind(('::1', 0))
        port = probe.getsockname()[1]
        probe.close()
    except OSError:
        pytest.skip('IPv6 loopback unavailable in this test environment')
    config = {**load_server_config(tmp_path), 'bind': ['::1'], 'port': port}
    save_server_config(tmp_path, config)
    runtime = Runtime()
    app = await create_app(tmp_path, preload_providers=False, workspace=tmp_path, runtime=runtime,
                           voice=False, background_updates=False, server_config=config)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, '::1', port)
    await site.start()
    try:
        args = Namespace(port=None, data_dir=str(tmp_path), workspace=str(tmp_path),
                         command='access', mode='full', scope='app', session=None, json=True)
        monkeypatch.setattr('amplifier_web.headless.web.AppRunner',
                            lambda *args, **kwargs: pytest.fail('Running ::1 host must be discovered without AppRunner'))
        assert await run(args) == 0
        result = json.loads(capsys.readouterr().out)
        assert result['mode'] == 'full' and result['source'] == 'app'
        assert not runtime.sent
    finally:
        await runner.cleanup()


async def test_headless_discovers_running_non_127_0_0_1_loopback_and_app_tls_host(tmp_path, capsys, monkeypatch):
    import socket
    from amplifier_web.deployment import load_server_config, save_server_config
    from amplifier_web.tls import setup_local_ca, ssl_context
    bind_host = '127.0.0.2'
    try:
        probe = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        probe.bind((bind_host, 0))
        port = probe.getsockname()[1]
        probe.close()
    except OSError:
        pytest.skip('127.0.0.2 loopback unavailable in this test environment')
    config = load_server_config(tmp_path)
    config = {**config, 'bind': [bind_host], 'port': port,
              'tls': {'method': 'ca', 'cert': 'config/tls/leaf.crt', 'key': 'config/tls/leaf.key'}}
    save_server_config(tmp_path, config)
    # Generate a local leaf certificate without 127.0.0.2 in its SANs so only exact
    # leaf pinning + configured local bind discovery + Host header can authenticate it.
    with monkeypatch.context() as patch:
        patch.setattr('amplifier_web.tls._names', lambda cfg: (['localhost'], ['127.0.0.1']))
        setup_local_ca(tmp_path, config)
    runtime = Runtime()
    app = await create_app(tmp_path, preload_providers=False, workspace=tmp_path, runtime=runtime,
                           voice=False, background_updates=False, server_config=config)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, bind_host, port, ssl_context=ssl_context(tmp_path, config))
    await site.start()
    try:
        args = Namespace(port=None, data_dir=str(tmp_path), workspace=str(tmp_path),
                         command='access', mode='full', scope='app', session=None, json=True)
        monkeypatch.setattr('amplifier_web.headless.web.AppRunner',
                            lambda *args, **kwargs: pytest.fail('Running configured bind host must not start AppRunner'))
        assert await run(args) == 0
        result = json.loads(capsys.readouterr().out)
        assert result['mode'] == 'full' and result['source'] == 'app'
        assert not runtime.sent
    finally:
        await runner.cleanup()


async def test_headless_discovers_supplied_tls_non_127_0_0_1_bind_without_public_origins(tmp_path, capsys, monkeypatch):
    import socket
    from amplifier_web.deployment import load_server_config, save_server_config
    from amplifier_web.tls import setup_local_ca, ssl_context
    bind_host = '127.0.0.2'
    try:
        probe = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        probe.bind((bind_host, 0))
        port = probe.getsockname()[1]
        probe.close()
    except OSError:
        pytest.skip('127.0.0.2 loopback unavailable in this test environment')
    issuer = tmp_path / 'supplied-issuer'
    with monkeypatch.context() as patch:
        patch.setattr('amplifier_web.tls._names', lambda cfg: (['custom.internal.example'], []))
        setup_local_ca(issuer, load_server_config(issuer))
    home = tmp_path / 'home'
    config = load_server_config(home)
    config = {**config, 'bind': [bind_host], 'port': port,
              'tls': {'method': 'ca', 'cert': str(issuer / 'config/tls/leaf.crt'),
                      'key': str(issuer / 'config/tls/leaf.key')}}
    save_server_config(home, config)
    runtime = Runtime()
    app = await create_app(home, preload_providers=False, workspace=home, runtime=runtime,
                           voice=False, background_updates=False, server_config=config)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, bind_host, port, ssl_context=ssl_context(home, config))
    await site.start()
    try:
        args = Namespace(port=None, data_dir=str(home), workspace=str(home),
                         command='access', mode='full', scope='app', session=None, json=True)
        monkeypatch.setattr('amplifier_web.headless.web.AppRunner',
                            lambda *args, **kwargs: pytest.fail('Running supplied-TLS bind host must not start AppRunner'))
        assert await run(args) == 0
        result = json.loads(capsys.readouterr().out)
        assert result['mode'] == 'full' and result['source'] == 'app'
        assert not runtime.sent
    finally:
        await runner.cleanup()


async def test_headless_discovers_non_loopback_bind_via_local_probe_targets(aiohttp_server, tmp_path, capsys, monkeypatch):
    from amplifier_web.deployment import load_server_config
    from amplifier_web.tls import setup_local_ca, ssl_context
    config = {**load_server_config(tmp_path), 'bind': ['10.20.30.40'],
              'public_origins': ['https://unreachable.invalid'],
              'tls': {'method': 'ca', 'cert': 'config/tls/leaf.crt', 'key': 'config/tls/leaf.key'}}
    setup_local_ca(tmp_path, config)
    runtime = Runtime()
    app = await create_app(tmp_path, preload_providers=False, workspace=tmp_path, runtime=runtime,
                           voice=False, background_updates=False, server_config=config)
    seen_hosts = []
    @web.middleware
    async def capture_host(request, handler):
        seen_hosts.append((request.path, request.headers.get('Host')))
        return await handler(request)
    app.middlewares.insert(0, capture_host)
    server = await aiohttp_server(app, ssl=ssl_context(tmp_path, config))
    config['port'] = server.port
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes
    pin = aiohttp.Fingerprint(x509.load_pem_x509_certificate((tmp_path / 'config/tls/leaf.crt').read_bytes()).fingerprint(hashes.SHA256()))
    monkeypatch.setattr('amplifier_web.headless._local_probe_targets',
                        lambda data_dir, cfg: ([f'https://127.0.0.1:{server.port}/api/health'], pin))
    monkeypatch.setattr('amplifier_web.headless.web.AppRunner',
                        lambda *args, **kwargs: pytest.fail('Discovered local target must not start AppRunner'))
    args = Namespace(port=server.port, data_dir=str(tmp_path), workspace=str(tmp_path),
                     command='access', mode='full', scope='app', session=None, json=True)
    assert await run(args, config=config) == 0
    assert json.loads(capsys.readouterr().out)['mode'] == 'full'
    assert ('/api/health', f'localhost:{server.port}') in seen_hosts
    assert ('/api/actions', f'localhost:{server.port}') in seen_hosts


async def test_headless_windows_app_owned_https_uses_owner_probe_targets(aiohttp_server, tmp_path, capsys, monkeypatch):
    from amplifier_web.deployment import load_server_config
    from amplifier_web.tls import setup_local_ca, ssl_context
    config = {**load_server_config(tmp_path),
              'tls': {'method': 'ca', 'cert': 'config/tls/leaf.crt', 'key': 'config/tls/leaf.key'}}
    setup_local_ca(tmp_path, config)
    runtime = Runtime()
    app = await create_app(tmp_path, preload_providers=False, workspace=tmp_path, runtime=runtime,
                           voice=False, background_updates=False, server_config=config)
    server = await aiohttp_server(app, ssl=ssl_context(tmp_path, config))
    config['port'] = server.port
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes
    pin = aiohttp.Fingerprint(
        x509.load_pem_x509_certificate((tmp_path / 'config/tls/leaf.crt').read_bytes()).fingerprint(hashes.SHA256())
    )
    called = []
    def fake_owner_probe_targets(data_dir, cfg):
        called.append((data_dir, cfg['port']))
        return [f'https://127.0.0.1:{server.port}/api/health'], pin
    monkeypatch.setattr('amplifier_web.browser_entry.is_windows', lambda: True)
    monkeypatch.setattr('amplifier_web.browser_entry._owner_probe_targets', fake_owner_probe_targets)
    monkeypatch.setattr('amplifier_web.headless.web.AppRunner',
                        lambda *args, **kwargs: pytest.fail('Windows owner probe target must not start AppRunner'))
    args = Namespace(port=server.port, data_dir=str(tmp_path), workspace=str(tmp_path),
                     command='access', mode='full', scope='app', session=None, json=True)
    assert await run(args, config=config) == 0
    assert called == [(tmp_path, server.port)]
    assert json.loads(capsys.readouterr().out)['mode'] == 'full'


async def test_headless_windows_http_attaches_without_browser_entry_unavailable(aiohttp_server, tmp_path, capsys, monkeypatch):
    from amplifier_web.deployment import load_server_config
    config = load_server_config(tmp_path)
    runtime = Runtime()
    app = await create_app(tmp_path, preload_providers=False, workspace=tmp_path, runtime=runtime,
                           voice=False, background_updates=False, server_config=config)
    server = await aiohttp_server(app)
    config['port'] = server.port
    monkeypatch.setattr('amplifier_web.browser_entry.is_windows', lambda: True)
    monkeypatch.setattr('amplifier_web.headless.web.AppRunner',
                        lambda *args, **kwargs: pytest.fail('Windows HTTP server must attach without AppRunner'))
    args = Namespace(port=server.port, data_dir=str(tmp_path), workspace=str(tmp_path),
                     command='access', mode='full', scope='app', session=None, json=True)
    assert await run(args, config=config) == 0
    assert json.loads(capsys.readouterr().out)['mode'] == 'full'


def test_headless_windows_supplied_tls_with_public_origins_keeps_origin_targets(tmp_path, monkeypatch):
    from amplifier_web.deployment import load_server_config
    from amplifier_web.headless import _connection_context, _connection_targets
    from amplifier_web.tls import setup_local_ca
    issuer = tmp_path / 'supplied-issuer'
    setup_local_ca(issuer, load_server_config(issuer))
    home = tmp_path / 'home'
    config = {**load_server_config(home),
              'public_origins': ['https://team.example:8941'],
              'tls': {'method': 'ca', 'cert': str(issuer / 'config/tls/leaf.crt'),
                      'key': str(issuer / 'config/tls/leaf.key')}}
    ctx = _connection_context(home, config)
    monkeypatch.setattr('amplifier_web.browser_entry.is_windows', lambda: True)
    targets = _connection_targets(home, config, ctx)
    assert targets[0].base == 'https://team.example:8941'
    assert not targets[0].local_bind and targets[0].ssl_option is ctx
    assert len(targets) == 2 and targets[1].local_bind and isinstance(targets[1].ssl_option, aiohttp.Fingerprint)
    # If the supplied leaf file is absent, the public origin is still preserved cleanly.
    missing_config = {**config, 'tls': {'method': 'ca', 'cert': str(tmp_path / 'missing.crt'),
                                        'key': str(tmp_path / 'missing.key')}}
    missing_targets = _connection_targets(home, missing_config, ctx)
    assert [target.base for target in missing_targets] == ['https://team.example:8941']


def test_headless_windows_owner_probe_failure_fails_closed_without_public_origins(tmp_path, monkeypatch):
    from amplifier_web.browser_entry import BrowserEntryUnavailable
    from amplifier_web.deployment import load_server_config
    from amplifier_web.headless import _connection_context, _connection_targets
    from amplifier_web.tls import setup_local_ca
    config = setup_local_ca(tmp_path, load_server_config(tmp_path))
    ctx = _connection_context(tmp_path, config)
    monkeypatch.setattr('amplifier_web.browser_entry.is_windows', lambda: True)
    monkeypatch.setattr('amplifier_web.browser_entry._owner_probe_targets',
                        lambda data_dir, cfg: (_ for _ in ()).throw(BrowserEntryUnavailable('Private boundary refused')))
    with pytest.raises(BrowserEntryUnavailable, match='Private boundary refused'):
        _connection_targets(tmp_path, config, ctx)
    # Explicit public_origins still work even if the local Windows private leaf probe is unavailable.
    public_targets = _connection_targets(tmp_path, {**config, 'public_origins': ['https://team.example:8941']}, ctx)
    assert [target.base for target in public_targets] == ['https://team.example:8941']


@pytest.mark.parametrize('missing_leaf', [False, True])
async def test_headless_staged_or_missing_leaf_tls_does_not_crash_with_oserror(tmp_path, capsys, missing_leaf):
    from amplifier_web.deployment import load_server_config, save_server_config
    from amplifier_web.tls import setup_local_ca
    if missing_leaf:
        config = setup_local_ca(tmp_path, load_server_config(tmp_path))
        (tmp_path / 'config' / 'tls' / 'leaf.crt').unlink()
    else:
        config = {**load_server_config(tmp_path), 'tls': {'method': 'ca', 'cert': '', 'key': ''}}
        save_server_config(tmp_path, config)
    args = Namespace(port=None, data_dir=str(tmp_path), workspace=str(tmp_path),
                     command='access', mode='status', scope='app', session=None, json=True)
    assert await run(args) == 0
    assert json.loads(capsys.readouterr().out)['source'] == 'default'


async def test_headless_supplied_tls_with_unreachable_public_origin_uses_pinned_local_bind(tmp_path, capsys, monkeypatch):
    import socket
    from amplifier_web.deployment import load_server_config, save_server_config
    from amplifier_web.tls import setup_local_ca, ssl_context
    bind_host = '127.0.0.2'
    try:
        probe = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        probe.bind((bind_host, 0))
        port = probe.getsockname()[1]
        probe.close()
    except OSError:
        pytest.skip('127.0.0.2 loopback unavailable in this test environment')
    issuer = tmp_path / 'supplied-issuer'
    with monkeypatch.context() as patch:
        patch.setattr('amplifier_web.tls._names', lambda cfg: (['team.internal.example'], []))
        setup_local_ca(issuer, load_server_config(issuer))
    home = tmp_path / 'home'
    config = load_server_config(home)
    config = {**config, 'bind': [bind_host], 'port': port,
              'public_origins': ['https://team.internal.invalid'],
              'tls': {'method': 'ca', 'cert': str(issuer / 'config/tls/leaf.crt'),
                      'key': str(issuer / 'config/tls/leaf.key')}}
    save_server_config(home, config)
    runtime = Runtime()
    app = await create_app(home, preload_providers=False, workspace=home, runtime=runtime,
                           voice=False, background_updates=False, server_config=config)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, bind_host, port, ssl_context=ssl_context(home, config))
    await site.start()
    try:
        args = Namespace(port=None, data_dir=str(home), workspace=str(home),
                         command='access', mode='full', scope='app', session=None, json=True)
        monkeypatch.setattr('amplifier_web.headless.web.AppRunner',
                            lambda *args, **kwargs: pytest.fail('Running local bind host must be reached via leaf pin'))
        assert await run(args) == 0
        result = json.loads(capsys.readouterr().out)
        assert result['mode'] == 'full' and result['source'] == 'app'
        assert not runtime.sent
    finally:
        await runner.cleanup()


async def test_headless_public_origin_cert_error_is_not_bypassed_by_pinned_local_bind(tmp_path, monkeypatch):
    import socket
    from amplifier_web.deployment import load_server_config, save_server_config
    from amplifier_web.tls import setup_local_ca, ssl_context
    bind_host = '127.0.0.2'
    try:
        probe = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        probe.bind((bind_host, 0))
        port = probe.getsockname()[1]
        probe.close()
    except OSError:
        pytest.skip('127.0.0.2 loopback unavailable in this test environment')
    issuer = tmp_path / 'supplied-issuer'
    with monkeypatch.context() as patch:
        patch.setattr('amplifier_web.tls._names', lambda cfg: (['team.internal.example'], []))
        setup_local_ca(issuer, load_server_config(issuer))
    home = tmp_path / 'home'
    config = load_server_config(home)
    # Public origin points at a hostname that reaches the server on 127.0.0.1/localhost
    # or the same IP, causing an untrusted-CA/hostname certificate error.
    config = {**config, 'bind': [bind_host], 'port': port,
              'public_origins': [f'https://127.0.0.2:{port}'],
              'tls': {'method': 'ca', 'cert': str(issuer / 'config/tls/leaf.crt'),
                      'key': str(issuer / 'config/tls/leaf.key')}}
    save_server_config(home, config)
    runtime = Runtime()
    app = await create_app(home, preload_providers=False, workspace=home, runtime=runtime,
                           voice=False, background_updates=False, server_config=config)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, bind_host, port, ssl_context=ssl_context(home, config))
    await site.start()
    try:
        # Also bind a second target with a different URL so a pinned fallback would
        # exist if _existing_host did not stop pinned bypasses after a cert error.
        from cryptography import x509
        from cryptography.hazmat.primitives import hashes
        pin = aiohttp.Fingerprint(
            x509.load_pem_x509_certificate((issuer / 'config/tls/leaf.crt').read_bytes()).fingerprint(hashes.SHA256())
        )
        monkeypatch.setattr('amplifier_web.headless._local_probe_targets',
                            lambda data_dir, cfg: ([f'https://localhost:{port}/api/health'], pin))
        monkeypatch.setattr('amplifier_web.headless.web.AppRunner',
                            lambda *args, **kwargs: pytest.fail('Cert error must not fall back to local AppRunner'))
        args = Namespace(port=None, data_dir=str(home), workspace=str(home),
                         command='access', mode='full', scope='app', session=None, json=True)
        with pytest.raises(aiohttp.ClientConnectorCertificateError):
            await run(args)
    finally:
        await runner.cleanup()


async def test_headless_local_https_wrong_cert_fails_closed_without_starting_runner(aiohttp_server, tmp_path, monkeypatch):
    from amplifier_web.deployment import load_server_config, save_server_config
    from amplifier_web.tls import setup_local_ca, ssl_context
    home = tmp_path / 'home'
    other = tmp_path / 'other'
    home_config = setup_local_ca(home, load_server_config(home))
    other_config = setup_local_ca(other, load_server_config(other))
    requests = []
    foreign_app = web.Application()
    async def health(request):
        requests.append(request.path)
        return web.json_response({'app': 'amplifier-unified', 'dataIdentity': data_identity(home)})
    foreign_app.router.add_get('/api/health', health)
    server = await aiohttp_server(foreign_app, ssl=ssl_context(other, other_config))
    home_config = {**home_config, 'port': server.port, 'public_origins': []}
    save_server_config(home, home_config)
    monkeypatch.setattr('amplifier_web.headless.web.AppRunner',
                        lambda *args, **kwargs: pytest.fail('Fingerprint mismatch must not fall back to AppRunner'))
    args = Namespace(port=None, data_dir=str(home), workspace=str(home),
                     command='access', mode='full', scope='app', session=None, json=True)
    with pytest.raises(aiohttp.ServerFingerprintMismatch):
        await run(args)
    assert requests == []


async def test_headless_rotated_local_leaf_raises_fingerprint_mismatch_not_root_busy(aiohttp_server, tmp_path, monkeypatch):
    from amplifier_web.deployment import load_server_config, save_server_config
    from amplifier_web.tls import setup_local_ca, ssl_context
    home = tmp_path / 'home'
    config = setup_local_ca(home, load_server_config(home))
    runtime = Runtime()
    app = await create_app(home, preload_providers=False, workspace=home, runtime=runtime,
                           voice=False, background_updates=False, server_config=config)
    server = await aiohttp_server(app, ssl=ssl_context(home, config))
    config = {**config, 'port': server.port, 'public_origins': []}
    save_server_config(home, config)
    # Rotate leaf.crt on disk while the running server still presents the previous leaf.
    setup_local_ca(home, config, force=True)
    monkeypatch.setattr('amplifier_web.headless.web.AppRunner',
                        lambda *args, **kwargs: pytest.fail('Rotated leaf must fail with ServerFingerprintMismatch, not start AppRunner'))
    args = Namespace(port=None, data_dir=str(home), workspace=str(home),
                     command='access', mode='full', scope='app', session=None, json=True)
    with pytest.raises(aiohttp.ServerFingerprintMismatch):
        await run(args)


async def test_headless_local_fingerprint_mismatch_still_checks_other_local_binds():
    from amplifier_web.headless import _HostTarget
    mismatch = aiohttp.ServerFingerprintMismatch(b'\x00' * 32, b'\x11' * 32, '127.0.0.1', 8941)
    calls = []
    class Reply:
        status = 200
        async def __aenter__(self):
            return self
        async def __aexit__(self, *args):
            pass
        async def json(self):
            return {'app': 'amplifier-unified', 'dataIdentity': 'wanted'}
    class Client:
        def get(self, url, **kwargs):
            calls.append(url)
            if '127.0.0.1' in url:
                raise mismatch
            return Reply()
    targets = [
        _HostTarget('https://127.0.0.1:8941', ssl_option=aiohttp.Fingerprint(b'\x00' * 32), trust_env=False, local_bind=True),
        _HostTarget('https://[::1]:8941', ssl_option=aiohttp.Fingerprint(b'\x00' * 32), trust_env=False, local_bind=True),
    ]
    selected = await _existing_host(Client(), targets, 'wanted')
    assert selected == targets[1]
    assert calls == ['https://127.0.0.1:8941/api/health', 'https://[::1]:8941/api/health']
