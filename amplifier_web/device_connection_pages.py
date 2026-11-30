"""Bundled setup presentation over the public connection contract."""
from __future__ import annotations

import html
import re
from pathlib import Path

from aiohttp import web

from .device_capabilities import GRANTS
from .device_connections import browser_cookie, csrf
from .terminal_setup import require_safe_transport

ASSETS = Path(__file__).parent / 'device_client'


def page(title, content, *, script=None):
    text = ('<!doctype html><html lang="en"><head><meta charset="utf-8">'
            '<meta name="viewport" content="width=device-width,initial-scale=1">'
            '<title>' + html.escape(title) + ' · Amplifier</title>'
            '<link rel="stylesheet" href="/connect/assets/connect.css"></head><body>'
            '<main><a class="back" href="/">← Amplifier</a>' + content + '</main>'
            + (f'<script type="module" src="/connect/assets/{script}"></script>' if script else '')
            + '</body></html>')
    return web.Response(text=text, content_type='text/html')


def setup_routes(app):
    manager = app['device_connections']

    async def connect(request):
        require_safe_transport(request)
        browser_cookie(request)
        from .browser_entry import password_card
        return page('Devices & apps',
            '<h1>Devices &amp; apps</h1>' + password_card(request)
            + '<section class="card"><h2>Connect an app</h2>'
            '<p>Enter the app’s connection code to review its requested access.</p>'
            '<a class="button" href="/connect/code">Enter a connection code</a></section>'
            '<section class="card"><h2>Connected apps</h2>'
            '<p>See connected apps and remove their access.</p>'
            '<a class="button" href="/devices">Manage connected apps</a></section>'
            '<section class="card"><h2>Computer access</h2>'
            '<p>Use Computers in Amplifier to connect through Amplifier Reach.</p>'
            '<a class="button" href="/">Return to Amplifier</a></section>')

    async def verify(request):
        require_safe_transport(request)
        browser_cookie(request)
        identity = request.query.get('id', '')
        row = manager.pairings.find(identity)
        enrollment = row.get('enrollment')
        if not enrollment:
            raise web.HTTPSeeOther('/devices/pair?id=' + identity)
        if request.method == 'POST':
            form = await request.post()
            import hmac
            if not hmac.compare_digest(str(form.get('csrf', '')), csrf(request)):
                raise web.HTTPForbidden(text='This approval page expired. Reload and try again.')
            if form.get('decision') not in {'allow', 'deny'}:
                raise web.HTTPBadRequest()
            manager.pairings.decide(identity, form['decision'] == 'allow')
        if row['state'] != 'pending':
            allowed = row['state'] == 'approved'
            return page('Connection ' + ('approved' if allowed else 'denied'),
                        '<h1>' + ('Connected' if allowed else 'Connection denied') + '</h1><p>'
                        + ('The app will finish connecting automatically. You can close this page.'
                           if allowed else 'No new access was granted.') + '</p><a class="button" href="/">Return to Amplifier</a>')
        access = ''.join('<li>' + html.escape(GRANTS.get(g, 'Retired access — start a new connection')) + '</li>' for g in enrollment['grants'])
        upgrading = bool(enrollment.get('upgradeDevice'))
        return page('Allow this connection?', '<p class="eyebrow">DEVICE CONNECTION</p><h1>'
            + ('Add access for this app?' if upgrading else 'Connect this app?') + '</h1>'
            '<p>Approve only if you started this connection and the code matches the app.</p><div class="code">'
            + html.escape(row['code']) + '</div><p><strong>' + html.escape(row['name']) + '</strong> is asking to connect to <strong>'
            + html.escape(request.host) + '</strong>.</p><p class="muted">App label: '
            + html.escape(enrollment['appId']) + ' · supplied by the app</p><ul>' + access
            + '</ul><p>This connection can check availability. Computer control is configured separately in Amplifier Reach.</p>'
            '<form method="post"><input type="hidden" name="csrf" value="' + csrf(request) + '">'
            '<button class="primary" name="decision" value="allow">' + ('Allow added access' if upgrading else 'Allow connection')
            + '</button><button name="decision" value="deny">Deny</button></form>')

    async def code(request):
        require_safe_transport(request)
        browser_cookie(request)
        supplied = request.query.get('code', '').strip().upper()
        if supplied:
            if not re.fullmatch(r'[A-Z2-9]{4}-?[A-Z2-9]{4}', supplied):
                raise web.HTTPBadRequest(text='Enter the eight-character code displayed in the app.')
            supplied = supplied.replace('-', '')
            manager.pairings.clean()
            for identity, row in manager.pairings.pending.items():
                if row.get('enrollment') and row['code'].replace('-', '') == supplied:
                    raise web.HTTPSeeOther('/connect/verify?id=' + identity)
            return page('Code not found', '<h1>That code expired or was not found.</h1><p>Start a new connection in the app.</p>'
                        '<a href="/connect/code">Try another code</a>')
        return page('Enter a connection code', '<h1>Connect another device</h1><p>Enter the code shown in the app you are connecting.</p>'
                    '<form method="get"><label for="code">Connection code</label><input id="code" name="code" '
                    'placeholder="ABCD-2345" maxlength="9" autocomplete="off" required><button class="primary">Continue</button></form>')

    async def asset(request):
        name = request.match_info['name']
        types = {'connect.css': 'text/css'}
        if name not in types:
            raise web.HTTPNotFound()
        return web.Response(text=(ASSETS / 'web' / name).read_text(encoding='utf-8'), content_type=types[name])



    async def reference(request):
        require_safe_transport(request)
        browser_cookie(request)
        return web.Response(body=(ASSETS / 'reference_client.py').read_bytes(), content_type='text/x-python',
            headers={'Content-Disposition': 'attachment; filename="amplifier-connect.py"'})


    app.router.add_get('/connect', connect, allow_head=False)
    app.router.add_get('/connect/code', code, allow_head=False)
    app.router.add_get('/connect/verify', verify, allow_head=False)
    app.router.add_post('/connect/verify', verify)
    app.router.add_get('/connect/assets/{name}', asset)
    app.router.add_get('/connect/download/reference', reference)
