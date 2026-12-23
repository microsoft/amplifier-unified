"""Acceptance tests for U-4 ephemeral host-proxied loopback setup UI in Canvas (LH1-LH4)."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from urllib.parse import urlsplit

import aiohttp
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer
import pytest

from amplifier_web.errors import AppError
from amplifier_web.ink_overlay import setup_routes as setup_ink_routes
from amplifier_web.server import create_app
from amplifier_web.setup_proxy import DEFAULT_TTL_SECONDS, SETUP_PROXY_RECORD_KIND
from amplifier_web.service import AppService

CANARY_FORM_SECRET = 'canary-setup-secret-991122334455'
CANARY_QUERY_SECRET = 'canary-query-token-77889900'
CANARY_CSRF = 'csrf-token-fixture-aabbcc'
CANARY_UPSTREAM_COOKIE = 'upstream_sid_fixture_556677'
RECEIPT_KEYS = {'requestId', 'state', 'targetPort', 'createdAt', 'endedAt'}


def _card_for(app: AppService, sid: str, approval_id: str) -> dict:
    return next(a for a in app._session(sid)['approvals'] if a['id'] == approval_id)


def _assert_no_proxy_leakage(app: AppService, token: str | None, extra_objs: list[object]) -> None:
    forbidden = [CANARY_FORM_SECRET, CANARY_QUERY_SECRET, CANARY_CSRF, CANARY_UPSTREAM_COOKIE]
    if token:
        forbidden.append(token)
    haystacks = [json.dumps(extra_objs, default=str), json.dumps(app.state, default=str)]
    tables = [row[0] for row in app.db.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()]
    assert tables
    for table in tables:
        rows = app.db.execute(f'SELECT * FROM "{table}"').fetchall()
        haystacks.append(json.dumps([tuple(r) for r in rows], default=str))
    combined = '\n'.join(haystacks)
    for item in forbidden:
        assert item not in combined, f'Sensitive proxy material leaked into host state/SQLite: {item}'


async def _start_stateful_setup_fixture():
    """Start a real loopback stateful CSRF-protected /setup HTTP app for LH2/LH3/LH4 tests."""
    observed: dict = {'requests': [], 'saved_secret': None}

    async def setup_get(request: web.Request) -> web.Response:
        observed['requests'].append({
            'path': request.path,
            'query': request.query_string,
            'headers': dict(request.headers),
        })
        html = f"""<!doctype html>
<html>
<head>
  <meta charset="utf-8">
  <style>body {{ color: rgb(17, 34, 51); }}</style>
</head>
<body>
  <h1 id="title">Local Companion Setup</h1>
  <img id="logo" src="data:image/gif;base64,R0lGODlhAQABAIAAAAAAAP///yH5BAEAAAAALAAAAAABAAEAAAIBRAA7" alt="logo">
  <form id="setup-form" method="post" action="/setup/save">
    <input type="hidden" name="csrf" value="{CANARY_CSRF}">
    <input id="secret-input" name="secret" value="">
    <button id="save-btn" type="submit">Save</button>
  </form>
  <a id="next-link" href="/setup/step2">Step 2</a>
  <a id="ext-link" href="/setup/oauth">Connect External</a>
  <button id="fetch-btn" type="button">Check Status</button>
  <div id="fetch-out"></div>
  <div id="probe-out"></div>
  <script>
    document.getElementById('fetch-btn').addEventListener('click', async () => {{
      const r = await fetch('/api/status', {{ method: 'POST', headers: {{ 'Content-Type': 'application/json', 'X-CSRF-Token': '{CANARY_CSRF}' }}, body: JSON.stringify({{ ping: true }}) }});
      const data = await r.json();
      document.getElementById('fetch-out').textContent = data.status + ':' + data.authed;
    }});
    (async () => {{
      const res = {{}};
      try {{ res.cookie = document.cookie; }} catch (e) {{ res.cookieErr = String(e); }}
      try {{ res.parentDom = Boolean(window.parent && window.parent.document && window.parent.document.title); }} catch (e) {{ res.parentBlocked = true; }}
      try {{ const r = await fetch('/api/actions', {{ method: 'POST', body: '{{}}' }}); res.actionsStatus = r.status; }} catch (e) {{ res.actionsBlocked = true; }}
      try {{ await navigator.serviceWorker.register('/sw.js'); res.swRegistered = true; }} catch (e) {{ res.swBlocked = true; }}
      try {{ localStorage.setItem('x', '1'); res.storageOk = true; }} catch (e) {{ res.storageBlocked = true; }}
      document.getElementById('probe-out').textContent = JSON.stringify(res);
    }})();
  </script>
</body>
</html>"""
        resp = web.Response(
            text=html,
            content_type='text/html',
            headers={
                'Strict-Transport-Security': 'max-age=63072000',
                'Clear-Site-Data': '"cookies"',
                'WWW-Authenticate': 'Basic realm="upstream"',
                'X-Frame-Options': 'DENY',
                'Content-Security-Policy': "default-src 'self'",
                'Report-To': '{"group":"default"}',
            },
        )
        resp.set_cookie('setup_sid', CANARY_UPSTREAM_COOKIE, path='/', httponly=True)
        return resp

    async def setup_save(request: web.Request) -> web.Response:
        observed['requests'].append({'path': request.path, 'headers': dict(request.headers)})
        if request.cookies.get('setup_sid') != CANARY_UPSTREAM_COOKIE:
            return web.Response(text='missing upstream session cookie', status=403)
        form = await request.post()
        if form.get('csrf') != CANARY_CSRF:
            return web.Response(text='invalid csrf', status=403)
        observed['saved_secret'] = form.get('secret')
        raise web.HTTPFound('/setup/done')

    async def setup_done(request: web.Request) -> web.Response:
        observed['requests'].append({'path': request.path, 'headers': dict(request.headers)})
        if request.cookies.get('setup_sid') != CANARY_UPSTREAM_COOKIE:
            return web.Response(text='missing upstream session cookie', status=403)
        return web.Response(text='<!doctype html><html><body><h1 id="done">Saved OK</h1></body></html>', content_type='text/html')

    async def setup_step2(request: web.Request) -> web.Response:
        return web.Response(text='<!doctype html><html><body><p id="step2">Step 2 Loaded</p></body></html>', content_type='text/html')

    async def api_status(request: web.Request) -> web.Response:
        observed['requests'].append({'path': request.path, 'headers': dict(request.headers)})
        authed = request.cookies.get('setup_sid') == CANARY_UPSTREAM_COOKIE and request.headers.get('X-CSRF-Token') == CANARY_CSRF
        return web.json_response({'status': 'ok', 'authed': authed})

    async def setup_oauth(request: web.Request) -> web.Response:
        raise web.HTTPFound('https://accounts.google.com/o/oauth2/v2/auth?client_id=test')

    async def setup_cross_port(request: web.Request) -> web.Response:
        raise web.HTTPFound('http://127.0.0.1:9999/other-service')

    async def setup_sse(request: web.Request) -> web.Response:
        return web.Response(text='data: hi\n\n', content_type='text/event-stream')

    app = web.Application()
    app.router.add_get('/setup', setup_get)
    app.router.add_post('/setup/save', setup_save)
    app.router.add_get('/setup/done', setup_done)
    app.router.add_get('/setup/step2', setup_step2)
    app.router.add_post('/api/status', api_status)
    app.router.add_get('/setup/oauth', setup_oauth)
    app.router.add_get('/setup/cross-port', setup_cross_port)
    app.router.add_get('/setup/sse', setup_sse)

    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, '127.0.0.1', 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]
    return runner, port, observed


async def test_lh1_lh2_ssrf_fences_full_access_and_companion_refusal(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    runner, up_port, _ = await _start_stateful_setup_fixture()
    app = AppService(tmp_path / 'app-data', workspace=tmp_path)
    app.port = 8941
    try:
        created = await app.dispatch('session.create', {'title': 'Setup Proxy Fences'})
        sid = created['state']['selectedSessionId']

        # Real /proc/self/fd self-SSRF check refuses an in-process listener automatically on Linux!
        with pytest.raises(AppError) as e_self_proc:
            await app.dispatch(
                'setupProxy.request',
                {'sessionId': sid, 'host': '127.0.0.1', 'port': up_port, 'label': 'Own Proc', 'purpose': 'Verify self-SSRF'},
                origin='agent',
                caller_session_id=sid,
            )
        assert e_self_proc.value.code == 'self_ssrf_forbidden'

        # Now treat up_port as an external local process (keeping Amplifier's own port 8941 blocked)
        monkeypatch.setattr('amplifier_web.setup_proxy.current_process_listening_ports', lambda: {8941})

        # LH2: refuse DNS names, 0.0.0.0, other 127.x, metadata IP, LAN IP, userinfo, self-SSRF port
        for bad_host, bad_port in [
            ('localhost', up_port),
            ('0.0.0.0', up_port),
            ('::', up_port),
            ('127.0.0.2', up_port),
            ('::ffff:127.0.0.1', up_port),
            ('169.254.169.254', 80),
            ('10.0.0.5', up_port),
            ('user:pass@127.0.0.1', up_port),
            ('127.0.0.1', 8941),  # Amplifier's own listening port (self-SSRF)
        ]:
            with pytest.raises(AppError):
                await app.dispatch(
                    'setupProxy.request',
                    {'sessionId': sid, 'host': bad_host, 'port': bad_port, 'label': 'Bad', 'purpose': 'Test'},
                    origin='agent',
                    caller_session_id=sid,
                )

        # LH1: Full access sweep MUST NOT auto-approve setup-proxy card; companion ink_overlay MUST refuse with 409!
        runtime_calls: list[tuple] = []

        class FakeRuntime:
            async def approval(self, session_id, approval_id, decision):
                runtime_calls.append((session_id, approval_id, decision))

            async def close(self):
                return None

        app.runtime = FakeRuntime()
        access = (await app.dispatch('access.get', {'sessionId': sid}))['result']
        await app.dispatch('access.set', {'scope': 'session', 'sessionId': sid, 'mode': 'full', 'expectedRevision': access['revision']})

        req = await app.dispatch(
            'setupProxy.request',
            {
                'sessionId': sid,
                'host': '127.0.0.1',
                'port': up_port,
                'path': f'/setup?token={CANARY_QUERY_SECRET}',
                'label': 'Google Workspace MCP',
                'purpose': 'Connect personal Gmail account',
                'requestId': 'req-fence-1',
            },
            origin='agent',
            caller_session_id=sid,
        )
        assert 'requestHash' not in req
        assert set(req['result'].keys()) == RECEIPT_KEYS
        assert req['result']['state'] == 'pending_approval'

        card = _card_for(app, sid, req['approvalId'])
        assert card['requiresHuman'] is True
        assert card['setupProxy']['initialPath'] == '/setup'
        assert card['setupProxy']['queryRedacted'] is True
        assert card['setupProxy']['providedByAssistant'] is True
        assert CANARY_QUERY_SECRET not in json.dumps(card)

        await app.access_mode._settle_once(sid)
        assert runtime_calls == []
        assert card['status'] == 'pending'
        assert card.get('approvedBy') is None
        assert app.ink_overlay.pending_approval_payload(sid) is None

        # Companion ink_overlay endpoint refuses setup-proxy: with 409
        @web.middleware
        async def bind_native(request, handler):
            cid = request.headers.get('X-Amplifier-Client')
            try:
                with app.clients.bind(cid) if cid else __import__('contextlib').nullcontext():
                    return await handler(request)
            except AppError as exc:
                return web.json_response({'error': str(exc)}, status=exc.status)

        app.clients.attach('native-1', kind='native')
        web_app = web.Application(middlewares=[bind_native])
        web_app['service'] = app
        setup_ink_routes(web_app, set())
        async with TestClient(TestServer(web_app)) as client:
            resp = await client.post(
                '/api/ink/approval-respond',
                headers={'X-Amplifier-Client': 'native-1'},
                json={'sessionId': sid, 'id': req['approvalId'], 'decision': 'allow', 'expectedRequestHash': card['requestHash']},
            )
            assert resp.status == 409

        # Agent cannot decide; missing/stale hash refused
        with pytest.raises(AppError) as e_ag:
            await app.dispatch(
                'approval.respond',
                {'sessionId': sid, 'id': req['approvalId'], 'decision': 'allow', 'expectedRequestHash': card['requestHash']},
                origin='agent',
                caller_session_id=sid,
            )
        assert e_ag.value.status == 403

        with pytest.raises(AppError) as e_mh:
            await app.dispatch('approval.respond', {'sessionId': sid, 'id': req['approvalId'], 'decision': 'allow'}, origin='ui')
        assert e_mh.value.code == 'missing_request_hash'

        # Decline terminates cleanly without opening proxy
        dec = await app.dispatch(
            'approval.respond',
            {'sessionId': sid, 'id': req['approvalId'], 'decision': 'deny', 'expectedRequestHash': card['requestHash']},
            origin='ui',
        )
        assert dec['result']['state'] == 'declined'
        assert app.setup_proxy.get_live_by_id('req-fence-1') is None

        # Non-Canvas client reports truthful 'unavailable' (HP5)
        app.clients.attach('cli-only', kind='tui')
        with app.clients.bind('cli-only'):
            unavail = await app.dispatch(
                'setupProxy.request',
                {'sessionId': sid, 'host': '127.0.0.1', 'port': up_port, 'label': 'Local', 'purpose': 'Test', 'requestId': 'req-no-canvas'},
                origin='agent',
                caller_session_id=sid,
            )
        assert unavail['result']['state'] == 'unavailable'
        _assert_no_proxy_leakage(app, None, [req, dec, unavail])
    finally:
        await app.close()
        await runner.cleanup()


async def test_lh2_lh3_lh4_full_http_proxy_isolation_redirects_lifecycle_and_restart(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    runner, up_port, observed = await _start_stateful_setup_fixture()
    web_app = await create_app(tmp_path / 'app-data', workspace=tmp_path, voice=False, background_updates=False, preload_providers=False, background_work=False)
    service: AppService = web_app['service']
    clock = [1_800_000_000.0]
    monkeypatch.setattr(service.setup_proxy, '_now', lambda: clock[0])
    # Fixture runs in-process in pytest; keep Amplifier's own server port excluded while allowing up_port.
    monkeypatch.setattr('amplifier_web.setup_proxy.current_process_listening_ports', lambda: {service.port})

    async with TestClient(TestServer(web_app)) as client:
        try:
            # Authenticate as owner using control_token
            auth_headers = {'Authorization': f'Bearer {web_app["control_token"]}'}
            created = await service.dispatch('session.create', {'title': 'Live Setup Proxy'})
            sid = created['state']['selectedSessionId']

            req = await service.dispatch(
                'setupProxy.request',
                {
                    'sessionId': sid,
                    'host': '127.0.0.1',
                    'port': up_port,
                    'path': f'/setup?token={CANARY_QUERY_SECRET}',
                    'label': 'Google Workspace MCP',
                    'purpose': 'Connect personal Gmail account',
                    'requestId': 'req-live-1',
                },
                origin='agent',
                caller_session_id=sid,
            )
            card = _card_for(service, sid, req['approvalId'])
            approved = await service.dispatch(
                'approval.respond',
                {'sessionId': sid, 'id': req['approvalId'], 'decision': 'allow', 'expectedRequestHash': card['requestHash']},
                origin='ui',
            )
            assert approved['result']['state'] == 'active'
            assert set(approved['result'].keys()) == RECEIPT_KEYS
            assert service.state['canvas']['kind'] == 'setup-proxy'
            assert service.state['canvas']['open'] is True

            live = service.setup_proxy.get_live_by_id('req-live-1')
            assert live is not None
            token = live.token
            assert len(token) >= 24

            # Canvas observation / context.read MUST refuse proxied setup frame (LH3)!
            with pytest.raises(AppError) as e_obs:
                service.surface_context.read(sid, {'surfaceId': 'setup-proxy:req-live-1', 'representation': 'image'}, [])
            assert e_obs.value.status == 403

            # Outer trusted frame requires owner auth, sets locked frame-src CSP
            unauth_frame = await client.get('/api/setup-proxy/req-live-1/frame')
            assert unauth_frame.status in {401, 403}
            frame_resp = await client.get('/api/setup-proxy/req-live-1/frame', headers=auth_headers)
            assert frame_resp.status == 200
            frame_csp = frame_resp.headers['Content-Security-Policy']
            assert f'/api/setup-proxy-session/{token}/' in frame_csp
            assert "frame-ancestors 'self'" in frame_csp

            # Opaque-sandbox GET /setup: works with Origin: null & Sec-Fetch-Site: cross-site!
            # Strips browser Cookie / Authorization / X-Amplifier-* before forwarding upstream;
            # strips Set-Cookie / HSTS / Clear-Site-Data / WWW-Authenticate / X-Frame-Options from browser response!
            prefix = f'/api/setup-proxy-session/{token}'
            r_get = await client.get(
                f'{prefix}/setup',
                headers={
                    'Origin': 'null',
                    'Sec-Fetch-Site': 'cross-site',
                    'Cookie': 'amplifier_session=owner-secret-cookie',
                    'Authorization': 'Bearer super-secret-owner-token',
                    'X-Amplifier-Client': 'web-client-1',
                },
            )
            assert r_get.status == 200
            csp = r_get.headers['Content-Security-Policy']
            assert csp.startswith('sandbox allow-scripts allow-forms;')
            assert "style-src " in csp and "'unsafe-inline'" in csp
            assert "script-src " in csp and "'unsafe-inline'" in csp
            assert "img-src " in csp and "data:" in csp
            assert "object-src 'none'" in csp
            assert "base-uri 'none'" in csp
            assert r_get.headers['Referrer-Policy'] == 'no-referrer'
            assert r_get.headers['Cache-Control'] == 'no-store'
            assert r_get.headers['X-Content-Type-Options'] == 'nosniff'
            for stripped in ('Set-Cookie', 'Strict-Transport-Security', 'Clear-Site-Data', 'WWW-Authenticate', 'X-Frame-Options', 'Report-To'):
                assert stripped not in r_get.headers

            # Verify upstream received NO browser/Amplifier auth headers!
            first_up = observed['requests'][0]['headers']
            assert 'Authorization' not in first_up
            assert 'X-Amplifier-Client' not in first_up
            assert 'owner-secret-cookie' not in first_up.get('Cookie', '')
            assert first_up['Host'] == f'127.0.0.1:{up_port}'

            # Verify HTML root-relative action/href rewriting
            html_body = await r_get.text()
            assert f'action="{prefix}/setup/save"' in html_body
            assert f'href="{prefix}/setup/step2"' in html_body

            # Stateful CSRF POST succeeds using ONLY the server-side private cookie jar,
            # and same-target redirect is rewritten to the session prefix!
            r_post = await client.post(
                f'{prefix}/setup/save',
                headers={'Origin': 'null', 'Sec-Fetch-Site': 'cross-site'},
                data={'csrf': CANARY_CSRF, 'secret': CANARY_FORM_SECRET},
                allow_redirects=False,
            )
            assert r_post.status == 302
            assert r_post.headers['Location'] == f'{prefix}/setup/done'
            assert observed['saved_secret'] == CANARY_FORM_SECRET

            # Same-session fetch() POST with CORS preflight succeeds!
            r_opt = await client.options(f'{prefix}/api/status', headers={'Origin': 'null', 'Sec-Fetch-Site': 'cross-site'})
            assert r_opt.status == 204
            assert r_opt.headers['Access-Control-Allow-Origin'] == 'null'
            r_api = await client.post(
                f'{prefix}/api/status',
                headers={'Origin': 'null', 'Sec-Fetch-Site': 'cross-site', 'Content-Type': 'application/json', 'X-CSRF-Token': CANARY_CSRF},
                json={'ping': True},
            )
            assert r_api.status == 200
            assert await r_api.json() == {'status': 'ok', 'authed': True}

            # External https:// redirect and cross-port redirect are INTERCEPTED (never followed or raw 302)!
            r_ext = await client.get(f'{prefix}/setup/oauth', headers={'Origin': 'null'}, allow_redirects=False)
            assert r_ext.status == 200
            ext_text = await r_ext.text()
            assert 'accounts.google.com' in ext_text
            assert 'setup-proxy-redirect' in ext_text
            assert 'Location' not in r_ext.headers

            r_cp = await client.get(f'{prefix}/setup/cross-port', headers={'Origin': 'null'}, allow_redirects=False)
            assert r_cp.status == 200
            assert 'Location' not in r_cp.headers
            assert 'blocked' in (await r_cp.text()).lower()

            # WebSocket upgrade & SSE are refused with 501!
            r_ws = await client.get(f'{prefix}/setup', headers={'Upgrade': 'websocket', 'Connection': 'Upgrade'})
            assert r_ws.status == 501
            r_sse = await client.get(f'{prefix}/setup/sse', headers={'Origin': 'null'})
            assert r_sse.status == 501

            # Keep open extends TTL (owner UI only)
            ext_res = await service.dispatch('setupProxy.keepOpen', {'sessionId': sid, 'requestId': 'req-live-1'}, origin='ui')
            assert ext_res['accepted'] is True
            assert ext_res['result']['state'] == 'active'

            # Zero canary secrets or proxy path token in state, SQLite, or transcripts!
            _assert_no_proxy_leakage(service, token, [req, approved, ext_res])

            # End setup immediately destroys cookie jar and returns 410 Gone (with sandbox CSP!)
            end_res = await service.dispatch('setupProxy.end', {'sessionId': sid, 'requestId': 'req-live-1'}, origin='ui')
            assert end_res['result']['state'] == 'ended'
            assert end_res['result']['endedAt'] is not None
            r_gone = await client.get(f'{prefix}/setup', headers={'Origin': 'null'})
            assert r_gone.status == 410
            assert r_gone.headers['Content-Security-Policy'].startswith('sandbox allow-scripts allow-forms;')

            # Test canvas.close ends an active session AND host restart terminates active sessions & never auto-reopens!
            req2 = await service.dispatch(
                'setupProxy.request',
                {'sessionId': sid, 'host': '127.0.0.1', 'port': up_port, 'path': '/setup', 'label': 'Restart Test', 'purpose': 'Verify restart termination', 'requestId': 'req-restart-1'},
                origin='agent',
                caller_session_id=sid,
            )
            card2 = _card_for(service, sid, req2['approvalId'])
            await service.dispatch('approval.respond', {'sessionId': sid, 'id': req2['approvalId'], 'decision': 'allow', 'expectedRequestHash': card2['requestHash']}, origin='ui')
            assert service.setup_proxy.get_live_by_id('req-restart-1') is not None
        finally:
            await service.close()

    # Restart AppService: active session MUST transition to 'ended', transient canvas MUST NOT reopen!
    restarted = AppService(tmp_path / 'app-data', workspace=tmp_path)
    try:
        st = await restarted.dispatch('setupProxy.status', {'sessionId': sid, 'requestId': 'req-restart-1'}, origin='ui')
        assert st['result']['state'] == 'ended'
        assert restarted.state.get('canvas', {}).get('open') is not True
    finally:
        await restarted.close()
        await runner.cleanup()


async def test_upstream_connection_refused_terminates_immediately(tmp_path: Path):
    # Bind and close an ephemeral socket to get an unused loopback port guaranteed to refuse connections.
    import socket
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(('127.0.0.1', 0))
        closed_port = s.getsockname()[1]

    app = AppService(tmp_path / 'app-data', workspace=tmp_path)
    try:
        created = await app.dispatch('session.create', {'title': 'Refused Port'})
        sid = created['state']['selectedSessionId']
        req = await app.dispatch(
            'setupProxy.request',
            {'sessionId': sid, 'host': '127.0.0.1', 'port': closed_port, 'label': 'Dead App', 'purpose': 'Test refusal', 'requestId': 'req-refused'},
            origin='agent',
            caller_session_id=sid,
        )
        card = _card_for(app, sid, req['approvalId'])
        res = await app.dispatch(
            'approval.respond',
            {'sessionId': sid, 'id': req['approvalId'], 'decision': 'allow', 'expectedRequestHash': card['requestHash']},
            origin='ui',
        )
        assert res['result']['state'] == 'unavailable'
        assert app.setup_proxy.get_live_by_id('req-refused') is None
    finally:
        await app.close()


async def test_attached_client_canvas_views_projection_and_status(tmp_path: Path, monkeypatch):
    """Approving a setup proxy populates the attached browser client's canvasWorkspace and accepts canvas.views.status."""
    runner, up_port, _ = await _start_stateful_setup_fixture()
    app = AppService(tmp_path / 'app-data', workspace=tmp_path)
    monkeypatch.setattr(app.setup_proxy, '_amplifier_own_ports', lambda: set())
    try:
        cid = 'browser-client-1'
        app.clients.attach(cid)
        with app.clients.bind(cid):
            created = await app.dispatch('session.create', {'title': 'Attached Client'})
            sid = created['state']['selectedSessionId']
            req = await app.dispatch(
                'setupProxy.request',
                {
                    'sessionId': sid,
                    'host': '127.0.0.1',
                    'port': up_port,
                    'label': 'Vigil Setup',
                    'purpose': 'Verify Canvas projection',
                    'requestId': 'req-canvas-proj',
                },
                origin='agent',
                caller_session_id=sid,
            )
            card = _card_for(app, sid, req['approvalId'])
            res = await app.dispatch(
                'approval.respond',
                {'sessionId': sid, 'id': req['approvalId'], 'decision': 'allow', 'expectedRequestHash': card['requestHash']},
                origin='ui',
            )
            assert res['result']['state'] == 'active'
            proj = app.canvas_views.project()
            assert len(proj['views']) == 1
            view = proj['views'][0]
            assert view['viewId'] == 'primary'
            assert view['resourceId'] == 'setup-proxy-req-canvas-proj'
            assert view['renderer'] == 'builtin.canvas.setup-proxy'
            assert app.state.get('canvasArtifacts', []) == []

            # Browser's Mounted effect reports ready without 400 validation errors
            status_res = await app.dispatch(
                'canvas.views.status',
                {
                    'viewId': view['viewId'],
                    'resourceId': view['resourceId'],
                    'resourceRevision': view['resourceRevision'],
                    'generation': view['generation'],
                    'status': 'ready',
                    'message': 'Renderer mounted',
                },
                origin='ui',
            )
            assert status_res['result']['status'] == 'updated'

            # Keep open updates expiresAt without changing resourceRevision (no iframe remount!)
            keep_res = await app.dispatch(
                'setupProxy.keepOpen',
                {'sessionId': sid, 'requestId': 'req-canvas-proj'},
                origin='ui',
            )
            assert keep_res['result']['state'] == 'active'
            proj2 = app.canvas_views.project()
            assert proj2['views'][0]['resourceRevision'] == view['resourceRevision']

            # Surface context read & observe must remain refused for setup-proxy-<id>
            with pytest.raises(AppError) as read_exc:
                app.surface_context.read(sid, {'surfaceId': 'setup-proxy-req-canvas-proj'}, [])
            assert read_exc.value.status == 403

            # End setup closes Canvas cleanly on the attached client
            await app.dispatch('setupProxy.end', {'sessionId': sid, 'requestId': 'req-canvas-proj'}, origin='ui')
            assert app.clients.records[cid]['canvas']['open'] is False
    finally:
        await app.close()
        await runner.cleanup()
