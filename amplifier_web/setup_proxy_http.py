"""HTTP outer frame and opaque sandboxed loopback proxy routes for U-4 (LH2-LH3)."""

from __future__ import annotations

import asyncio
import html
import json
import re
import secrets
from urllib.parse import urljoin, urlsplit

import aiohttp
from aiohttp import web
import yarl

from .setup_proxy import SESSION_PATH_PREFIX, LiveProxySession, SetupProxyManager, inspect_listening_process

_ALLOWED_REQ_HEADERS = frozenset({
    'accept',
    'accept-language',
    'content-type',
    'x-csrf-token',
    'x-csrftoken',
    'x-xsrf-token',
    'x-requested-with',
    'if-none-match',
    'if-modified-since',
})

_ALLOWED_RESP_HEADERS = frozenset({
    'content-type',
    'etag',
    'last-modified',
    'vary',
    'content-disposition',
})

_MAX_PROXY_BODY_BYTES = 4 * 1024 * 1024  # 4 MiB bounded proxy payload
_UPSTREAM_TIMEOUT_SECONDS = 20.0
_PID_RECHECK_INTERVAL_SECONDS = 1.0

# Reject encoded path separators (%2f, %5c), NUL (%00), backslashes, or dot segments (including %2e).
_FORBIDDEN_RAW_PATH_RE = re.compile(r'(?i)(?:%2f|%5c|%00|\\)')
_DOT_SEGMENT_RE = re.compile(r'(?i)^(?:\.|%2e){1,2}$')

# Rewrite root-relative href="/...", src="/...", action="/..." inside HTML bodies
# while leaving protocol-relative "//...", http(s):, data:, #, and already-prefixed paths untouched.
_HTML_ROOT_ATTR_RE = re.compile(
    r"""(?i)\b(href|src|action)\s*=\s*(["'])(/(?!/|api/setup-proxy-session/)[^"']*)\2"""
)


def _session_origin_and_prefix(request: web.Request, token: str) -> tuple[str, str, str]:
    origin = f'{request.scheme}://{request.host}'
    prefix = f'{SESSION_PATH_PREFIX}{token}'
    return origin, prefix, f'{origin}{prefix}'


def _sandbox_csp(full_prefix: str) -> str:
    """Exact LH3 opaque-sandbox CSP ratified in contracts/local-app-setup-handoff.v1.md.

    Trailing slash on full_prefix ensures W3C CSP3 prefix matching covers all subpaths
    under the session token (forms, fetch, images, scripts) while blocking outside paths.
    """
    scoped = f'{full_prefix}/'
    return (
        f"sandbox allow-scripts allow-forms; "
        f"default-src {scoped}; "
        f"script-src {scoped} 'unsafe-inline'; "
        f"style-src {scoped} 'unsafe-inline'; "
        f"img-src {scoped} data:; "
        f"font-src {scoped} data:; "
        f"connect-src {scoped}; "
        f"form-action {scoped}; "
        f"object-src 'none'; "
        f"base-uri 'none'; "
        f"frame-ancestors 'self'"
    )


def _sandbox_headers(request: web.Request, token: str) -> dict[str, str]:
    _, _, full_prefix = _session_origin_and_prefix(request, token)
    return {
        'Content-Security-Policy': _sandbox_csp(full_prefix),
        'Referrer-Policy': 'no-referrer',
        'Cache-Control': 'no-store',
        'X-Content-Type-Options': 'nosniff',
        'Permissions-Policy': 'camera=(), microphone=(), geolocation=(), clipboard-read=(), clipboard-write=()',
        'Access-Control-Allow-Origin': 'null',
        'Vary': 'Origin',
    }


def _rewrite_html_for_prefix(body_text: str, prefix: str) -> str:
    """Rewrite root-relative HTML attributes and inject an opaque-sandbox fetch/XHR prefix shim."""
    rewritten = _HTML_ROOT_ATTR_RE.sub(lambda m: f'{m.group(1)}={m.group(2)}{prefix}{m.group(3)}{m.group(2)}', body_text)
    prefix_js = json.dumps(prefix).replace('<', '\\u003c')
    shim = (
        '<script>(function(){'
        f'var P={prefix_js};'
        'function rw(u){'
        'if(typeof u==="string"&&u.charAt(0)==="/"&&u.charAt(1)!=="/"&&u.indexOf(P+"/")!==0&&u!==P){return P+u;}'
        'return u;}'
        'var of=window.fetch;'
        'if(typeof of==="function"){window.fetch=function(i,n){'
        'if(typeof i==="string"){return of.call(this,rw(i),n);}'
        'return of.call(this,i,n);};}'
        'var ox=XMLHttpRequest.prototype.open;'
        'XMLHttpRequest.prototype.open=function(m,u){'
        'var a=Array.prototype.slice.call(arguments);a[1]=rw(u);return ox.apply(this,a);};'
        '})();</script>'
    )
    head_match = re.search(r'(?i)<head\b[^>]*>', rewritten)
    if head_match:
        idx = head_match.end()
        return rewritten[:idx] + shim + rewritten[idx:]
    return shim + rewritten


def _intercepted_redirect_html(request_id: str, dest_origin: str, dest_url: str | None) -> str:
    safe_origin = html.escape(dest_origin)
    payload = json.dumps({'type': 'setup-proxy-redirect', 'requestId': request_id, 'origin': dest_origin, 'url': dest_url}).replace('<', '\\u003c')
    note = (
        f'Use Amplifier\'s <strong>Continue at {safe_origin}</strong> button above to continue in your browser.'
        if dest_url
        else f'Navigation to <code>{safe_origin}</code> was blocked by Amplifier\'s local setup boundary.'
    )
    return (
        '<!doctype html><html><head><meta charset="utf-8">'
        '<style>body{font-family:system-ui,sans-serif;margin:24px;color:#1f2328;background:#fff;line-height:1.5}'
        '.box{max-width:520px;border:1px solid #d0d7de;border-radius:8px;padding:16px 20px;background:#f6f8fa}</style>'
        '</head><body><div class="box">'
        f'<h2>External redirect intercepted</h2><p>This local setup page attempted to redirect to <strong>{safe_origin}</strong>.</p>'
        f'<p>{note}</p></div>'
        f'<script>try{{window.parent.postMessage({payload},"*");}}catch(e){{}}</script>'
        '</body></html>'
    )


def _validate_raw_upstream_path(raw_path: str) -> str | None:
    """Validate a raw (still percent-encoded) upstream path against traversal & separator smuggling (LH2).

    Returns normalized raw path starting with '/' or None if invalid/unsafe.
    """
    if not raw_path:
        return '/'
    if not raw_path.startswith('/'):
        raw_path = '/' + raw_path
    if '?' in raw_path or '#' in raw_path or _FORBIDDEN_RAW_PATH_RE.search(raw_path):
        return None
    for seg in raw_path.split('/'):
        if seg and _DOT_SEGMENT_RE.fullmatch(seg):
            return None
    return raw_path


def _extract_raw_upstream_target(request: web.Request, token: str) -> tuple[str | None, str]:
    """Extract raw (percent-encoded) upstream path and raw query string without double-decoding."""
    raw = request.raw_path or '/'
    raw_path_part, _, raw_query = raw.partition('?')
    prefix = f'{SESSION_PATH_PREFIX}{token}'
    if raw_path_part == prefix:
        raw_tail = '/'
    elif raw_path_part.startswith(prefix + '/'):
        raw_tail = raw_path_part[len(prefix):]
    else:
        return None, ''
    return _validate_raw_upstream_path(raw_tail), raw_query


def _build_upstream_url(scheme: str, host: str, port: int, raw_upstream_path: str, raw_query: str) -> yarl.URL:
    """Build an encoded yarl.URL preserving raw percent-encoding for both IPv4 and bracketed IPv6 loopback."""
    authority = f'[{host}]:{port}' if host == '::1' else f'{host}:{port}'
    raw_url = f'{scheme}://{authority}{raw_upstream_path}' + (f'?{raw_query}' if raw_query else '')
    return yarl.URL(raw_url, encoded=True)


def _classify_redirect(location: str, live: LiveProxySession, current_upstream_path: str) -> tuple[str, str, str | None]:
    """Classify an upstream Location header as ('same_target', path, None) or ('external', origin, https_url_or_None)."""
    base_authority = f'[{live.host}]:{live.port}' if live.host == '::1' else f'{live.host}:{live.port}'
    base_url = f'{live.scheme}://{base_authority}{current_upstream_path}'
    resolved = urljoin(base_url, location.strip())
    parsed = urlsplit(resolved)
    scheme = (parsed.scheme or '').lower()

    # Safely parse port (invalid/out-of-range ports must fail closed, never raise 400 with app CSP!).
    try:
        parsed_port = parsed.port
    except ValueError:
        return 'blocked', f'{scheme}://invalid-port' if scheme else 'invalid-port', None

    # Check exact same-target loopback authority (same scheme, host, port, no userinfo)
    target_host = '::1' if parsed.hostname in {'::1', '[::1]'} else (parsed.hostname or '')
    target_port = parsed_port or (443 if scheme == 'https' else 80 if scheme == 'http' else None)
    if (
        scheme == live.scheme
        and not parsed.username
        and not parsed.password
        and target_host == live.host
        and target_port == live.port
    ):
        raw_path = _validate_raw_upstream_path(parsed.path or '/')
        if raw_path is None:
            return 'blocked', f'{scheme}://{base_authority}', None
        rewritten = f'{raw_path}?{parsed.query}' if parsed.query else raw_path
        return 'same_target', rewritten, None

    if scheme == 'https' and parsed.hostname and not parsed.username and not parsed.password:
        origin = f'https://{parsed.netloc}'
        return 'external', origin, resolved

    origin = f'{scheme}://{parsed.netloc}' if parsed.netloc else (scheme or 'unknown')
    return 'blocked', origin, None


def _route_allowed(upstream_path: str, allowed_routes: tuple[str, ...]) -> bool:
    for prefix in allowed_routes:
        if prefix == '/':
            return True
        if upstream_path == prefix or upstream_path.startswith(prefix.rstrip('/') + '/'):
            return True
    return False


def _outer_frame_response(live: LiveProxySession, request: web.Request) -> web.Response:
    """Trusted host-owned outer frame whose CSP locks frame-src strictly to <session-prefix> (LH3)."""
    origin, prefix, full_prefix = _session_origin_and_prefix(request, live.token)
    inner_src = f'{prefix}{live.initial_path_full}'
    nonce = secrets.token_urlsafe(24)
    rid_js = json.dumps(live.request_id).replace('<', '\\u003c')
    src_js = json.dumps(inner_src).replace('<', '\\u003c')
    parent_origin_js = json.dumps(origin).replace('<', '\\u003c')
    script = (
        '(() => {\n'
        '  "use strict";\n'
        f'  const requestId = {rid_js};\n'
        f'  const parentOrigin = {parent_origin_js};\n'
        '  const child = document.createElement("iframe");\n'
        '  child.title = "Local setup page — not Amplifier";\n'
        '  child.sandbox = "allow-scripts allow-forms";\n'
        '  window.addEventListener("message", (event) => {\n'
        '    if (event.source !== child.contentWindow) return;\n'
        '    const data = event.data;\n'
        '    if (!data || data.type !== "setup-proxy-redirect" || data.requestId !== requestId) return;\n'
        '    window.parent.postMessage(data, parentOrigin);\n'
        '  });\n'
        f'  child.src = {src_js};\n'
        '  document.body.append(child);\n'
        '})();'
    )
    doc = (
        '<!doctype html><html><head><meta charset="utf-8">'
        '<style>html,body,iframe{margin:0;border:0;width:100%;height:100%;display:block;overflow:hidden;background:#fff}</style>'
        f'</head><body><script nonce="{nonce}">{script}</script></body></html>'
    )
    return web.Response(
        text=doc,
        content_type='text/html',
        headers={
            'Content-Security-Policy': (
                f"default-src 'none'; script-src 'nonce-{nonce}'; style-src 'unsafe-inline'; "
                f"frame-src {full_prefix}/ {full_prefix}; "
                "connect-src 'none'; object-src 'none'; form-action 'none'; base-uri 'none'; frame-ancestors 'self'"
            ),
            'Permissions-Policy': 'camera=(), microphone=(), geolocation=(), clipboard-read=(), clipboard-write=()',
            'Referrer-Policy': 'no-referrer',
            'Cache-Control': 'no-store',
            'X-Content-Type-Options': 'nosniff',
        },
    )


def setup_routes(app: web.Application) -> None:
    """Register outer trusted frame and opaque sandboxed loopback proxy routes."""
    service = app['service']

    def manager() -> SetupProxyManager:
        return service.setup_proxy

    async def outer_frame(request: web.Request) -> web.Response:
        request_id = request.match_info['request_id']
        live = await manager().get_live_by_id_async(request_id)
        if live is None:
            return web.Response(
                text='<!doctype html><html><body><p>This local setup session has ended or expired.</p></body></html>',
                status=410,
                content_type='text/html',
                headers={
                    'Content-Security-Policy': "default-src 'none'; frame-ancestors 'self'",
                    'Cache-Control': 'no-store',
                    'Referrer-Policy': 'no-referrer',
                    'X-Content-Type-Options': 'nosniff',
                },
            )
        return _outer_frame_response(live, request)

    async def proxy_request(request: web.Request) -> web.StreamResponse:
        token = request.match_info['token']
        base_headers = _sandbox_headers(request, token)
        try:
            return await _handle_proxy_request(request, token, base_headers)
        except asyncio.CancelledError:
            return web.Response(text='Setup session ended.', status=410, content_type='text/plain', headers=base_headers)
        except Exception:
            return web.Response(
                text='Local setup proxy encountered an upstream error.',
                status=502,
                content_type='text/plain',
                headers=base_headers,
            )

    async def _handle_proxy_request(request: web.Request, token: str, base_headers: dict[str, str]) -> web.StreamResponse:
        mgr = manager()
        live, status_code = await mgr.lookup_token_async(token)
        if live is None:
            msg = 'This local setup session has ended or expired.' if status_code == 410 else 'Local setup session not found.'
            return web.Response(text=msg, status=status_code, content_type='text/plain', headers=base_headers)

        # Refuse WebSocket / upgrade and SSE streaming upgrades (LH2).
        upgrade_hdr = (request.headers.get('Upgrade') or '').strip()
        conn_hdr = (request.headers.get('Connection') or '').lower()
        accept_hdr = (request.headers.get('Accept') or '').lower()
        if upgrade_hdr or 'upgrade' in conn_hdr or 'text/event-stream' in accept_hdr:
            return web.Response(
                text='WebSocket and streaming upgrades are not supported in local setup proxy v1.',
                status=501,
                content_type='text/plain',
                headers=base_headers,
            )

        # Proxy-owned CORS preflight for opaque-origin fetch() inside the sandbox (LH3).
        if request.method == 'OPTIONS':
            return web.Response(
                status=204,
                headers={
                    **base_headers,
                    'Access-Control-Allow-Methods': ', '.join(live.allowed_methods),
                    'Access-Control-Allow-Headers': 'Content-Type, X-CSRF-Token, X-CSRFToken, X-XSRF-TOKEN, X-Requested-With, Accept',
                    'Access-Control-Max-Age': '60',
                },
            )

        if request.method.upper() not in live.allowed_methods:
            return web.Response(text='Method not permitted for this setup session.', status=405, content_type='text/plain', headers=base_headers)

        # Extract raw path & raw query without double-decoding or traversal bypass (LH2).
        raw_upstream_path, raw_query = _extract_raw_upstream_target(request, token)
        if raw_upstream_path is None or not _route_allowed(raw_upstream_path, live.allowed_routes):
            return web.Response(text='Route not permitted for this setup session.', status=403, content_type='text/plain', headers=base_headers)

        # Re-verify port is not Amplifier's own port and check listener PID continuity (with 1s cache) (LH2).
        if live.port in mgr._amplifier_own_ports():
            await mgr.terminate_unavailable(live.request_id, 'self_ssrf_forbidden')
            return web.Response(text='Target port is forbidden.', status=403, content_type='text/plain', headers=base_headers)
        now_ts = mgr._now()
        if live.listener_pid is not None and (now_ts - live.last_pid_check_at) >= _PID_RECHECK_INTERVAL_SECONDS:
            cur_pid, _ = await asyncio.to_thread(inspect_listening_process, live.host, live.port)
            live.last_pid_check_at = mgr._now()
            if cur_pid is not None and cur_pid != live.listener_pid:
                await mgr.terminate_unavailable(live.request_id, 'listener_identity_changed')
                return web.Response(
                    text='Local setup listener changed; session terminated for safety.',
                    status=503,
                    content_type='text/plain',
                    headers=base_headers,
                )

        # Read bounded request body.
        body = await request.read()
        if len(body) > _MAX_PROXY_BODY_BYTES:
            return web.Response(text='Request body exceeds setup proxy limit.', status=413, content_type='text/plain', headers=base_headers)

        # Build sanitized upstream request headers (LH2/LH3: NEVER forward browser Cookie/Authorization/X-Amplifier-*).
        authority = f'[{live.host}]:{live.port}' if live.host == '::1' else f'{live.host}:{live.port}'
        upstream_headers: dict[str, str] = {
            'Host': authority,
            'Origin': f'{live.scheme}://{authority}',
        }
        for key, value in request.headers.items():
            lower = key.lower()
            if lower in _ALLOWED_REQ_HEADERS and not lower.startswith('x-amplifier-'):
                upstream_headers[key] = value
        jar_cookie = live.cookie_header_for(raw_upstream_path, is_https=(live.scheme == 'https'), now=mgr._now())
        if jar_cookie:
            upstream_headers['Cookie'] = jar_cookie

        upstream_url = _build_upstream_url(live.scheme, live.host, live.port, raw_upstream_path, raw_query)

        async def _forward() -> tuple[int, dict[str, str], list[str], bytes, str]:
            timeout = aiohttp.ClientTimeout(total=_UPSTREAM_TIMEOUT_SECONDS)
            # trust_env=False ignores HTTP_PROXY/HTTPS_PROXY/ALL_PROXY (LH2).
            async with aiohttp.ClientSession(trust_env=False, timeout=timeout, cookie_jar=aiohttp.DummyCookieJar()) as client:
                async with client.request(
                    request.method,
                    upstream_url,
                    headers=upstream_headers,
                    data=body if body else None,
                    allow_redirects=False,
                    ssl=False if live.scheme == 'https' else None,
                ) as resp:
                    resp_ct = (resp.headers.get('Content-Type') or '').lower()
                    if 'text/event-stream' in resp_ct:
                        return 501, {}, [], b'Streaming responses are not supported in local setup proxy v1.', 'text/plain'
                    raw_set_cookies = resp.headers.getall('Set-Cookie', [])
                    safe_hdrs: dict[str, str] = {}
                    for k, v in resp.headers.items():
                        if k.lower() in _ALLOWED_RESP_HEADERS:
                            safe_hdrs[k] = v
                    loc = resp.headers.get('Location')
                    if loc:
                        safe_hdrs['Location'] = loc
                    chunks = bytearray()
                    async for chunk in resp.content.iter_chunked(65536):
                        chunks.extend(chunk)
                        if len(chunks) > _MAX_PROXY_BODY_BYTES:
                            return 413, {}, [], b'Upstream response exceeded setup proxy size limit.', 'text/plain'
                    return resp.status, safe_hdrs, list(raw_set_cookies), bytes(chunks), resp.content_type or 'application/octet-stream'

        task = asyncio.create_task(_forward())
        live.in_flight.add(task)
        try:
            up_status, safe_hdrs, raw_set_cookies, resp_body, content_type = await task
        except asyncio.CancelledError:
            return web.Response(text='Setup session ended.', status=410, content_type='text/plain', headers=base_headers)
        except (TimeoutError, asyncio.TimeoutError):
            return web.Response(text='Local setup service timed out.', status=504, content_type='text/plain', headers=base_headers)
        except (aiohttp.ClientConnectorError, OSError):
            await mgr.terminate_unavailable(live.request_id, 'upstream_connection_refused')
            return web.Response(
                text='Local setup service is no longer reachable; session terminated.',
                status=503,
                content_type='text/plain',
                headers=base_headers,
            )
        except aiohttp.ClientError:
            return web.Response(
                text='Local setup service closed the connection unexpectedly.',
                status=502,
                content_type='text/plain',
                headers=base_headers,
            )
        finally:
            live.in_flight.discard(task)

        # Check session is still active after upstream await (may have been ended concurrently).
        if (await mgr.lookup_token_async(token))[0] is None:
            return web.Response(text='Setup session ended.', status=410, content_type='text/plain', headers=base_headers)

        # Consume ALL upstream Set-Cookie into the ephemeral server-side jar — NEVER forward to browser (LH3)!
        now = mgr._now()
        for cookie_hdr in raw_set_cookies:
            live.store_set_cookie(cookie_hdr, raw_upstream_path, now)

        _, prefix, _ = _session_origin_and_prefix(request, token)
        out_headers = dict(base_headers)
        for k, v in safe_hdrs.items():
            if k.lower() in {'location', 'content-type'}:
                continue
            out_headers[k] = v

        # Handle redirects manually (LH2): rewrite same-target, intercept cross-port / external!
        if up_status in {301, 302, 303, 307, 308} and 'Location' in safe_hdrs:
            kind, dest, https_url = _classify_redirect(safe_hdrs['Location'], live, raw_upstream_path)
            if kind == 'same_target':
                if not _route_allowed(dest.split('?', 1)[0], live.allowed_routes):
                    return web.Response(
                        text=_intercepted_redirect_html(live.request_id, dest, None),
                        status=200,
                        content_type='text/html',
                        headers=out_headers,
                    )
                out_headers['Location'] = f'{prefix}{dest}'
                return web.Response(status=up_status, headers=out_headers)
            return web.Response(
                text=_intercepted_redirect_html(live.request_id, dest, https_url),
                status=200,
                content_type='text/html',
                headers=out_headers,
            )

        # Rewrite root-relative links/forms/fetch inside HTML responses so local /setup pages work cleanly.
        if content_type.lower().startswith('text/html'):
            decoded = resp_body.decode('utf-8', errors='replace')
            rewritten = _rewrite_html_for_prefix(decoded, prefix)
            return web.Response(text=rewritten, status=up_status, content_type='text/html', headers=out_headers)

        return web.Response(body=resp_body, status=up_status, content_type=content_type, headers=out_headers)

    app.router.add_get('/api/setup-proxy/{request_id}/frame', outer_frame)
    app.router.add_route('*', f'{SESSION_PATH_PREFIX}{{token}}', proxy_request)
    app.router.add_route('*', f'{SESSION_PATH_PREFIX}{{token}}/{{tail:.*}}', proxy_request)
