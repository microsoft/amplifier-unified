"""Ephemeral host-proxied loopback setup UI coordinator (U-4).

Implements LH1, LH2, and LH4 of ``contracts/local-app-setup-handoff.v1.md``:
- Once-only owner consent via Amplifier's user-only ``approval.respond`` owner
  with mandatory ``expectedRequestHash`` and hard Full-access / headless / companion fences.
- Immutable binding to one literal numeric loopback host (``127.0.0.1`` or ``::1`` only),
  one port (refusing Amplifier's own listening ports), scheme (``http`` or ``https``),
  permitted routes/methods, owner, conversation, and finite TTL (default 15 minutes).
- Ephemeral >=128-bit session path token (192 bits) and private server-side cookie jar
  kept strictly in memory — NEVER written to SQLite, transcripts, logs, or model context.
- Durable receipts record strictly the five LH4 fields:
  ``{requestId, state, targetPort, createdAt, endedAt}``.
"""

from __future__ import annotations

import asyncio
import email.utils
import hashlib
import http.cookies
import json
import os
import re
import secrets
import socket
import time
import uuid
from dataclasses import dataclass, field
from datetime import timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from .errors import AppError

SETUP_PROXY_RECORD_KIND = 'setup_proxy'
APPROVAL_PREFIX = 'setup-proxy:'
CANVAS_ID_PREFIX = 'setup-proxy-'
SESSION_PATH_PREFIX = '/api/setup-proxy-session/'
DEFAULT_TTL_SECONDS = 15 * 60
MAX_TOTAL_LIFETIME_SECONDS = 2 * 60 * 60
MAX_PENDING_PER_SESSION = 5
ALLOWED_METHODS_DEFAULT = ('GET', 'HEAD', 'POST', 'PUT', 'PATCH', 'DELETE', 'OPTIONS')
VALID_HTTP_METHODS = frozenset(ALLOWED_METHODS_DEFAULT)
TERMINAL_STATES = frozenset({'ended', 'declined', 'expired', 'unavailable', 'unknown'})

_STRICT_PATH_RE = re.compile(r'^/[A-Za-z0-9._~/%@:+=-]*$')
_STRICT_REQUEST_ID_RE = re.compile(r'^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$')

# Cross-platform registry of Amplifier's own listening ports (Linux, macOS, Windows).
_REGISTERED_AMPLIFIER_PORTS: set[int] = set()


def register_amplifier_port(port: int | None) -> None:
    """Register a listening port owned by Amplifier so setupProxy refuses self-SSRF on all OSes."""
    if isinstance(port, int) and 1 <= port <= 65535:
        _REGISTERED_AMPLIFIER_PORTS.add(port)


def unregister_amplifier_port(port: int | None) -> None:
    """Remove an Amplifier-owned listening port from the self-SSRF exclusion registry."""
    if isinstance(port, int):
        _REGISTERED_AMPLIFIER_PORTS.discard(port)


def definitions(schema_fn: Any, string_fn: Any) -> dict[str, tuple[str, dict[str, Any]]]:
    """Return action definitions for AppService registration."""
    return {
        'setupProxy.request': (
            'Request once-only owner consent to open a host-local loopback setup UI (literal 127.0.0.1 or [::1]) '
            'inside an isolated Canvas sandbox frame. Refuses DNS names, non-loopback IPs, and Amplifier\'s own ports.',
            schema_fn(
                {
                    'sessionId': string_fn(200),
                    'host': string_fn(64),
                    'port': {'type': 'integer', 'minimum': 1, 'maximum': 65535},
                    'scheme': {'type': 'string', 'enum': ['http', 'https']},
                    'path': string_fn(512),
                    'label': string_fn(120),
                    'purpose': string_fn(400),
                    'requestId': string_fn(64),
                    'allowedRoutes': {'type': 'array', 'items': string_fn(200), 'maxItems': 16},
                    'allowedMethods': {'type': 'array', 'items': string_fn(16), 'maxItems': 10},
                },
                ['host', 'port', 'label', 'purpose'],
            ),
        ),
        'setupProxy.status': (
            'Read the non-sensitive receipt status of a local setup proxy session.',
            schema_fn(
                {
                    'sessionId': string_fn(200),
                    'requestId': string_fn(64),
                },
                ['requestId'],
            ),
        ),
        'setupProxy.keepOpen': (
            'Owner-only: extend an active local setup proxy session lifetime by 15 minutes.',
            schema_fn(
                {
                    'sessionId': string_fn(200),
                    'requestId': string_fn(64),
                },
                ['requestId'],
            ),
        ),
        'setupProxy.end': (
            'Owner-only: immediately end an active local setup proxy session and destroy its cookie jar and path token.',
            schema_fn(
                {
                    'sessionId': string_fn(200),
                    'requestId': string_fn(64),
                },
                ['requestId'],
            ),
        ),
    }


def validate_loopback_host(raw_host: Any) -> str:
    """Accept ONLY literal '127.0.0.1' or '::1' (optionally bracketed '[::1]') per LH2."""
    if not isinstance(raw_host, str):
        raise AppError('Loopback host must be literal 127.0.0.1 or [::1].', 400, code='invalid_loopback_target')
    host = raw_host.strip()
    if any(ch in host for ch in ('/', '\\', '@', '?', '#', ' ', '\t', '\r', '\n', '\x00')):
        raise AppError('Loopback host cannot contain URL components, userinfo, or whitespace.', 400, code='invalid_loopback_target')
    if host == '127.0.0.1':
        return '127.0.0.1'
    if host in {'::1', '[::1]'}:
        return '::1'
    raise AppError(
        'Only literal numeric loopback hosts 127.0.0.1 or [::1] are permitted (no DNS names, 0.0.0.0, other 127.x, LAN, or metadata addresses).',
        400,
        code='invalid_loopback_target',
    )


def validate_port(raw_port: Any) -> int:
    if isinstance(raw_port, bool) or not isinstance(raw_port, int) or raw_port < 1 or raw_port > 65535:
        raise AppError('Target port must be an integer between 1 and 65535.', 400, code='invalid_loopback_target')
    return raw_port


def parse_and_redact_initial_path(raw_path: Any) -> tuple[str, str, bool]:
    """Validate initial path and return (full_path_for_memory, redacted_path_for_display, query_redacted)."""
    if raw_path is None:
        return '/', '/', False
    if not isinstance(raw_path, str):
        raise AppError('Initial path must be a string starting with /.', 400, code='invalid_loopback_target')
    val = raw_path.strip() or '/'
    if '\r' in val or '\n' in val or '\x00' in val or '\\' in val or val.startswith('//') or '@' in val:
        raise AppError('Invalid initial path.', 400, code='invalid_loopback_target')
    if not val.startswith('/'):
        raise AppError('Initial path must start with /.', 400, code='invalid_loopback_target')
    parsed = urlsplit(val)
    if parsed.scheme or parsed.netloc:
        raise AppError('Initial path must be a relative path, not a full URL.', 400, code='invalid_loopback_target')
    path_only = parsed.path or '/'
    if '/..' in path_only or path_only.endswith('/..') or not _STRICT_PATH_RE.match(path_only):
        raise AppError('Invalid characters or traversal in initial path.', 400, code='invalid_loopback_target')
    has_query = bool(parsed.query)
    full_path = f'{path_only}?{parsed.query}' if has_query else path_only
    return full_path, path_only, has_query


def normalize_allowed_routes(raw_routes: Any) -> list[str]:
    if not raw_routes:
        return ['/']
    if not isinstance(raw_routes, list):
        raise AppError('allowedRoutes must be a list of path prefixes.', 400)
    out: list[str] = []
    for item in raw_routes:
        if not isinstance(item, str) or not item.startswith('/') or item.startswith('//') or '..' in item or '?' in item or '#' in item:
            raise AppError(f'Invalid allowed route prefix {item!r}.', 400)
        out.append(item)
    return out or ['/']


def normalize_allowed_methods(raw_methods: Any) -> list[str]:
    if not raw_methods:
        return list(ALLOWED_METHODS_DEFAULT)
    if not isinstance(raw_methods, list):
        raise AppError('allowedMethods must be a list of HTTP methods.', 400)
    out: list[str] = []
    for item in raw_methods:
        if not isinstance(item, str):
            raise AppError('Invalid HTTP method.', 400)
        method = item.strip().upper()
        if method not in VALID_HTTP_METHODS:
            raise AppError(f'HTTP method {method!r} is not permitted for setup proxy.', 400)
        if method not in out:
            out.append(method)
    return out or list(ALLOWED_METHODS_DEFAULT)


def _linux_listening_inodes(port: int, host: str) -> set[str]:
    """Read listening socket inodes for (host, port) from /proc/net/tcp{,6} (best-effort, Linux only)."""
    if os.name != 'posix':
        return set()
    proc_file = Path('/proc/net/tcp6' if host == '::1' else '/proc/net/tcp')
    if not proc_file.is_file():
        return set()
    port_hex = f'{port:04X}'
    # Loopback hex encodings in /proc/net/tcp (little-endian 127.0.0.1 = 0100007F, 0.0.0.0 = 00000000)
    # and /proc/net/tcp6 (::1 = 00000000000000000000000001000000, :: = 32 zeros).
    allowed_addrs = (
        {'00000000000000000000000001000000', '00000000000000000000000000000000'}
        if host == '::1'
        else {'0100007F', '00000000'}
    )
    inodes: set[str] = set()
    try:
        lines = proc_file.read_text(encoding='utf-8', errors='ignore').splitlines()[1:]
    except OSError:
        return set()
    for line in lines:
        parts = line.split()
        if len(parts) < 10:
            continue
        state = parts[3]
        if state != '0A':  # TCP_LISTEN
            continue
        local_addr, _, local_port = parts[1].partition(':')
        if local_port.upper() == port_hex and local_addr.upper() in allowed_addrs:
            inodes.add(parts[9])
    return inodes


def inspect_listening_process(host: str, port: int) -> tuple[int | None, str | None]:
    """Return (pid, process_name) listening on (host, port) if exposed by the OS (best-effort)."""
    inodes = _linux_listening_inodes(port, host)
    if not inodes:
        return None, None
    targets = {f'socket:[{ino}]' for ino in inodes}
    proc_root = Path('/proc')
    try:
        entries = list(proc_root.iterdir())
    except OSError:
        return None, None
    for entry in entries:
        if not entry.name.isdigit():
            continue
        fd_dir = entry / 'fd'
        try:
            for fd in fd_dir.iterdir():
                try:
                    link = os.readlink(fd)
                except OSError:
                    continue
                if link in targets:
                    pid = int(entry.name)
                    try:
                        comm = (entry / 'comm').read_text(encoding='utf-8', errors='ignore').strip()
                    except OSError:
                        comm = None
                    return pid, comm or None
        except OSError:
            continue
    return None, None


def current_process_listening_ports() -> set[int]:
    """Return all TCP ports currently listened on by THIS Amplifier process (defense-in-depth self-SSRF fence)."""
    ports: set[int] = set()
    if os.name != 'posix':
        return ports
    fd_dir = Path('/proc/self/fd')
    if not fd_dir.is_dir():
        return ports
    own_inodes: set[str] = set()
    try:
        for fd in fd_dir.iterdir():
            try:
                link = os.readlink(fd)
            except OSError:
                continue
            if link.startswith('socket:[') and link.endswith(']'):
                own_inodes.add(link[8:-1])
    except OSError:
        return ports
    if not own_inodes:
        return ports
    for proc_file in (Path('/proc/net/tcp'), Path('/proc/net/tcp6')):
        if not proc_file.is_file():
            continue
        try:
            lines = proc_file.read_text(encoding='utf-8', errors='ignore').splitlines()[1:]
        except OSError:
            continue
        for line in lines:
            parts = line.split()
            if len(parts) < 10 or parts[3] != '0A':
                continue
            if parts[9] in own_inodes:
                _, _, port_hex = parts[1].partition(':')
                try:
                    ports.add(int(port_hex, 16))
                except ValueError:
                    continue
    return ports


def _probe_loopback_connect(host: str, port: int, timeout: float = 1.5) -> bool:
    family = socket.AF_INET6 if host == '::1' else socket.AF_INET
    addr = (host, port, 0, 0) if host == '::1' else (host, port)
    try:
        with socket.socket(family, socket.SOCK_STREAM) as sock:
            sock.settimeout(timeout)
            sock.connect(addr)
            return True
    except OSError:
        return False


def _intent_hash(session_id: str, host: str, port: int, scheme: str, path: str, label: str, purpose: str) -> str:
    payload = json.dumps(
        {
            'sessionId': session_id,
            'host': host,
            'port': port,
            'scheme': scheme,
            'path': path,
            'label': label,
            'purpose': purpose,
        },
        sort_keys=True,
        separators=(',', ':'),
    )
    return hashlib.sha256(payload.encode('utf-8')).hexdigest()


def _receipt(record: dict[str, Any]) -> dict[str, Any]:
    """Return strictly the five non-sensitive LH4 receipt fields (never tokens, queries, or upstream bodies)."""
    return {
        'requestId': record['requestId'],
        'state': record['state'],
        'targetPort': record['targetPort'],
        'createdAt': record['createdAt'],
        'endedAt': record.get('endedAt'),
    }


def _settled_card_status(state: str) -> str:
    if state == 'active':
        return 'allow'
    if state == 'declined':
        return 'deny'
    if state == 'expired':
        return 'expired'
    return 'retired'


@dataclass
class EphemeralCookie:
    name: str
    value: str
    path: str = '/'
    expires_at: float | None = None
    secure: bool = False


@dataclass
class LiveProxySession:
    """Strictly in-memory state for one active loopback setup proxy session (never persisted)."""

    request_id: str
    session_id: str
    token: str  # >=128-bit unguessable bearer path token (192 bits)
    host: str
    port: int
    scheme: str
    initial_path_full: str  # may contain query params; kept strictly in memory
    initial_path_redacted: str
    allowed_routes: tuple[str, ...]
    allowed_methods: tuple[str, ...]
    listener_pid: int | None
    listener_process: str | None
    created_at: float
    expires_at: float
    cookies: dict[tuple[str, str], EphemeralCookie] = field(default_factory=dict)
    in_flight: set[asyncio.Task[Any]] = field(default_factory=set)
    last_pid_check_at: float = 0.0

    def store_set_cookie(self, header_value: str, request_path: str, now: float) -> None:
        jar = http.cookies.SimpleCookie()
        try:
            jar.load(header_value)
        except http.cookies.CookieError:
            return
        for name, morsel in jar.items():
            cookie_path = (morsel['path'] or '/').strip() or '/'
            if not cookie_path.startswith('/'):
                cookie_path = '/'
            max_age_raw = morsel['max-age']
            expires_raw = morsel['expires']
            expires_at: float | None = None
            if max_age_raw:
                try:
                    max_age = int(max_age_raw)
                    if max_age <= 0:
                        self.cookies.pop((name, cookie_path), None)
                        continue
                    expires_at = now + max_age
                except ValueError:
                    pass
            elif expires_raw:
                try:
                    parsed_dt = email.utils.parsedate_to_datetime(expires_raw)
                    if parsed_dt is not None:
                        if parsed_dt.tzinfo is None:
                            parsed_dt = parsed_dt.replace(tzinfo=timezone.utc)
                        exp_ts = parsed_dt.timestamp()
                        if exp_ts <= now:
                            self.cookies.pop((name, cookie_path), None)
                            continue
                        expires_at = exp_ts
                except (TypeError, ValueError, OverflowError):
                    pass
            self.cookies[(name, cookie_path)] = EphemeralCookie(
                name=name,
                value=morsel.value,
                path=cookie_path,
                expires_at=expires_at,
                secure=bool(morsel['secure']),
            )

    def cookie_header_for(self, request_path: str, *, is_https: bool, now: float) -> str | None:
        pairs: list[str] = []
        expired_keys: list[tuple[str, str]] = []
        for key, cookie in self.cookies.items():
            if cookie.expires_at is not None and now >= cookie.expires_at:
                expired_keys.append(key)
                continue
            if cookie.secure and not is_https:
                continue
            if request_path == cookie.path or cookie.path == '/' or request_path.startswith(cookie.path.rstrip('/') + '/'):
                pairs.append(f'{cookie.name}={cookie.value}')
        for key in expired_keys:
            self.cookies.pop(key, None)
        return '; '.join(pairs) if pairs else None


class SetupProxyManager:
    """Owner-consented ephemeral loopback setup proxy coordinator (LH1-LH4)."""

    def __init__(self, service: Any) -> None:
        self.service = service
        self._records: dict[str, dict[str, Any]] = {}
        self._pending_meta: dict[str, dict[str, Any]] = {}
        self._live_by_id: dict[str, LiveProxySession] = {}
        self._live_by_token: dict[str, LiveProxySession] = {}
        self._terminated_tokens: dict[str, str] = {}  # token -> terminal state (for 410 Gone)
        self._timers: dict[str, asyncio.TimerHandle] = {}
        self._load_and_reconcile_on_startup()

    def close(self) -> None:
        """Immediately terminate all active proxy sessions, cancel in-flight requests, and wipe cookie jars."""
        for handle in list(self._timers.values()):
            handle.cancel()
        self._timers.clear()
        for rid in list(self._live_by_id):
            live = self._live_by_id.pop(rid, None)
            if live is not None:
                self._live_by_token.pop(live.token, None)
                self._terminated_tokens[live.token] = 'ended'
                live.cookies.clear()
                for task in list(live.in_flight):
                    task.cancel()
                live.in_flight.clear()
        self._pending_meta.clear()

    def _now(self) -> float:
        return time.time()

    def _store_record(self, record: dict[str, Any]) -> None:
        """Persist strictly non-sensitive LH4 record metadata into shell_records (never tokens/queries/bodies)."""
        safe = {
            'requestId': record['requestId'],
            'sessionId': record['sessionId'],
            'intentHash': record['intentHash'],
            'state': record['state'],
            'targetPort': record['targetPort'],
            'createdAt': record['createdAt'],
            'endedAt': record.get('endedAt'),
            'expiresAt': record.get('expiresAt'),
            'requestHash': record.get('requestHash'),
            'decisionCommandId': record.get('decisionCommandId'),
        }
        encoded = json.dumps(safe, ensure_ascii=False, separators=(',', ':'))
        with self.service.db:
            self.service.db.execute(
                'INSERT OR REPLACE INTO shell_records(kind, id, value) VALUES(?, ?, ?)',
                (SETUP_PROXY_RECORD_KIND, safe['requestId'], encoded),
            )
        self._records[safe['requestId']] = safe

    def _load_and_reconcile_on_startup(self) -> None:
        """Terminate any pre-restart pending or active setup proxy sessions (LH4: never auto-reopen)."""
        rows = self.service.db.execute(
            'SELECT id, value FROM shell_records WHERE kind = ?',
            (SETUP_PROXY_RECORD_KIND,),
        ).fetchall()
        now = self._now()
        for row in rows:
            try:
                record = json.loads(row[1])
            except (TypeError, ValueError):
                continue
            if not isinstance(record, dict) or not record.get('requestId'):
                continue
            rid = str(record['requestId'])
            state = record.get('state')
            if state in {'pending_approval', 'active'}:
                new_state = 'expired' if state == 'pending_approval' else 'ended'
                record['state'] = new_state
                record['endedAt'] = now
                self._store_record(record)
                self._update_session_card(record, status=_settled_card_status(new_state), outcome=new_state, reason='host_restarted')
            else:
                self._records[rid] = record
        # Ensure no stale transient setup-proxy canvas survives restart on global OR restored client views!
        canvas = self.service.state.get('canvas')
        if isinstance(canvas, dict) and canvas.get('kind') == 'setup-proxy':
            self.service.state['canvas'] = {'open': False}
        clients = getattr(self.service, 'clients', None)
        records = getattr(clients, 'records', None)
        if isinstance(records, dict):
            dirty = getattr(clients, 'dirty', None)
            for cid, rec in list(records.items()):
                if not isinstance(rec, dict):
                    continue
                rec_canvas = rec.get('canvas')
                if isinstance(rec_canvas, dict) and rec_canvas.get('kind') == 'setup-proxy':
                    rec['canvas'] = {'open': False}
                    if isinstance(dirty, set):
                        dirty.add(cid)

    def _update_session_card(
        self,
        record: dict[str, Any],
        *,
        status: str,
        outcome: str,
        reason: str | None = None,
    ) -> None:
        sid = record.get('sessionId')
        if not sid:
            return
        session = next((s for s in self.service.state.get('sessions', []) if s.get('id') == sid), None)
        if not session:
            return
        aid = f'{APPROVAL_PREFIX}{record["requestId"]}'
        for approval in session.get('approvals', []):
            if approval.get('id') == aid:
                approval['status'] = status
                approval['setupProxyOutcome'] = outcome
                if reason:
                    approval['resolutionReason'] = reason
                break

    def _sync_transient_canvas(self, session_id: str, live: LiveProxySession | None, *, state: str, request_id: str) -> None:
        """Open or retire the transient setup-proxy Canvas view without saving it to canvasArtifacts."""
        canvas_id = f'{CANVAS_ID_PREFIX}{request_id}'

        def _apply(target: dict[str, Any]) -> bool:
            if live is not None and state == 'active':
                target['canvas'] = {
                    'id': canvas_id,
                    'kind': 'setup-proxy',
                    'title': f'Local setup ({live.host}:{live.port})',
                    'sessionId': session_id,
                    'open': True,
                    'transient': True,
                    'setupProxy': {
                        'requestId': request_id,
                        'state': 'active',
                        'targetHost': live.host,
                        'targetPort': live.port,
                        'scheme': live.scheme,
                        'initialPath': live.initial_path_redacted,
                        'listenerProcess': live.listener_process,
                        'expiresAt': live.expires_at,
                    },
                }
                return True
            canvas = target.get('canvas')
            if isinstance(canvas, dict) and canvas.get('id') == canvas_id:
                sp = dict(canvas.get('setupProxy') or {})
                sp['state'] = state
                canvas['setupProxy'] = sp
                if state in {'ended', 'expired', 'unavailable'}:
                    canvas['open'] = False
                return True
            return False

        _apply(self.service.state)
        clients = getattr(self.service, 'clients', None)
        records = getattr(clients, 'records', None)
        if isinstance(records, dict):
            for cid, rec in list(records.items()):
                if not isinstance(rec, dict):
                    continue
                if rec.get('selectedSessionId') == session_id or (
                    isinstance(rec.get('canvas'), dict) and rec['canvas'].get('id') == canvas_id
                ):
                    if _apply(rec):
                        dirty = getattr(clients, 'dirty', None)
                        if isinstance(dirty, set):
                            dirty.add(cid)

    def _amplifier_own_ports(self) -> set[int]:
        ports = current_process_listening_ports() | set(_REGISTERED_AMPLIFIER_PORTS)
        svc_port = getattr(self.service, 'port', None)
        if isinstance(svc_port, int) and svc_port > 0:
            ports.add(svc_port)
        cfg = getattr(self.service, 'server_config', None)
        if isinstance(cfg, dict) and isinstance(cfg.get('port'), int) and cfg['port'] > 0:
            ports.add(cfg['port'])
        for attr in ('external_canvas', 'mcp_sandbox'):
            sub = getattr(self.service, attr, None)
            sub_port = getattr(sub, 'port', None)
            if isinstance(sub_port, int) and sub_port > 0:
                ports.add(sub_port)
        return ports

    def _cancel_timer(self, request_id: str) -> None:
        handle = self._timers.pop(request_id, None)
        if handle is not None:
            handle.cancel()

    def _schedule_timer(self, request_id: str, expires_at: float) -> None:
        self._cancel_timer(request_id)
        delay = max(0.05, expires_at - self._now())
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        self._timers[request_id] = loop.call_later(
            delay,
            lambda: asyncio.create_task(self._on_timeout(request_id)),
        )

    async def _on_timeout(self, request_id: str) -> None:
        self._timers.pop(request_id, None)
        async with self.service.lock:
            record = self._records.get(request_id)
            if not record or record['state'] not in {'pending_approval', 'active'}:
                return
            if self._now() < float(record.get('expiresAt') or 0):
                return
            self._terminate_locked(record, new_state='expired', reason='expired')
            self.service._publish_changes(sessions={record['sessionId']}, globals={'canvas'})

    def _terminate_locked(self, record: dict[str, Any], *, new_state: str, reason: str) -> None:
        rid = record['requestId']
        self._cancel_timer(rid)
        self._pending_meta.pop(rid, None)
        live = self._live_by_id.pop(rid, None)
        if live is not None:
            self._live_by_token.pop(live.token, None)
            self._terminated_tokens[live.token] = new_state
            live.cookies.clear()
            for task in list(live.in_flight):
                task.cancel()
            live.in_flight.clear()
        record['state'] = new_state
        record['endedAt'] = self._now()
        self._store_record(record)
        self._update_session_card(record, status=_settled_card_status(new_state), outcome=new_state, reason=reason)
        self._sync_transient_canvas(record['sessionId'], None, state=new_state, request_id=rid)

    def _expire_if_needed_locked(self, record: dict[str, Any]) -> bool:
        if record['state'] not in {'pending_approval', 'active'}:
            return False
        if self._now() < float(record.get('expiresAt') or 0):
            return False
        self._terminate_locked(record, new_state='expired', reason='expired')
        return True

    def request_hash(self, approval_id: str) -> str:
        rid = approval_id[len(APPROVAL_PREFIX):] if approval_id.startswith(APPROVAL_PREFIX) else approval_id
        record = self._records.get(rid)
        if record is None or not record.get('requestHash'):
            raise AppError('Setup proxy approval not found.', 404)
        return str(record['requestHash'])

    @staticmethod
    def _compute_request_hash(meta: dict[str, Any]) -> str:
        canonical = json.dumps(
            {
                'requestId': meta['requestId'],
                'sessionId': meta['sessionId'],
                'targetHost': meta['targetHost'],
                'targetPort': meta['targetPort'],
                'scheme': meta['scheme'],
                'initialPath': meta['initialPath'],
                'label': meta['label'],
                'purpose': meta['purpose'],
                'allowedRoutes': meta['allowedRoutes'],
                'allowedMethods': meta['allowedMethods'],
                'ttlSeconds': meta['ttlSeconds'],
                'expiresAt': meta['expiresAt'],
            },
            sort_keys=True,
            separators=(',', ':'),
        )
        return hashlib.sha256(canonical.encode('utf-8')).hexdigest()

    def _resolve_session_id(self, args: dict[str, Any], origin: str, caller_session_id: str | None) -> str:
        if origin == 'agent':
            if not caller_session_id:
                raise AppError('Agent setup proxy requests require a registered calling session.', 403)
            sid = args.get('sessionId') or caller_session_id
            if sid != caller_session_id:
                raise AppError('Setup proxy requests belong to the calling conversation.', 403)
        else:
            sid = args.get('sessionId') or caller_session_id or self.service.state.get('selectedSessionId')
        if not sid:
            raise AppError('Select or specify a session for local setup proxy.', 400)
        self.service._session(sid)
        return sid

    def _originating_locality_and_canvas(self, session_id: str) -> tuple[str | None, bool]:
        """Inspect originating client locality and Canvas support (LH1)."""
        clients = getattr(self.service, 'clients', None)
        records = getattr(clients, 'records', None) if clients is not None else None
        locality: str | None = None
        if clients is not None and callable(getattr(clients, 'transport_metadata', None)):
            candidate_cid = clients.current.get() if hasattr(clients, 'current') else None
            if not candidate_cid and isinstance(records, dict):
                candidate_cid = next(
                    (cid for cid, rec in records.items() if isinstance(rec, dict) and rec.get('selectedSessionId') == session_id),
                    None,
                )
            if candidate_cid:
                meta = clients.transport_metadata(candidate_cid)
                if isinstance(meta, dict) and isinstance(meta.get('locality'), str):
                    locality = meta['locality']
        if getattr(self.service, 'headless', False) or getattr(self.service, '_headless', False):
            return locality, False
        if isinstance(records, dict) and records:
            current_cid = clients.current.get() if hasattr(clients, 'current') else None
            if current_cid and current_cid in records:
                rec = records[current_cid]
                if rec.get('canvasSupported') is False or rec.get('kind') in {'tui', 'api', 'headless', 'terminal', 'cli'}:
                    return locality, False
            elif all(r.get('canvasSupported') is False or r.get('kind') in {'tui', 'api', 'headless', 'terminal', 'cli'} for r in records.values()):
                return locality, False
        return locality, True

    async def dispatch(
        self,
        action: str,
        args: dict[str, Any],
        origin: str,
        command_id: str | None,
        caller_session_id: str | None,
        *,
        admission_check: Any = None,
    ) -> dict[str, Any]:
        if callable(admission_check):
            admission_check()
        if action == 'setupProxy.request':
            return await self._request(args, origin, caller_session_id)
        if action == 'setupProxy.status':
            return await self._status(args, origin, caller_session_id)
        if action == 'setupProxy.keepOpen':
            return await self._keep_open(args, origin)
        if action == 'setupProxy.end':
            return await self._end(args, origin)
        raise AppError(f'Unknown setup proxy action {action!r}.', 400)

    def _enforce_pending_limits_locked(self, session_id: str, host: str, port: int) -> None:
        pending = 0
        for rec in list(self._records.values()):
            if rec.get('sessionId') != session_id:
                continue
            if self._expire_if_needed_locked(rec):
                self.service._publish_changes(sessions={session_id}, globals={'canvas'})
            if rec.get('state') == 'pending_approval':
                pending += 1
                meta = self._pending_meta.get(rec['requestId'])
                if meta and meta['targetHost'] == host and meta['targetPort'] == port:
                    raise AppError(
                        f'A setup preview request for {host}:{port} is already awaiting owner consent in this session.',
                        409,
                        code='setup_proxy_pending_limit',
                    )
        if pending >= MAX_PENDING_PER_SESSION:
            raise AppError(
                'Too many local setup preview requests are awaiting owner consent in this session.',
                409,
                code='setup_proxy_pending_limit',
            )

    async def _request(self, args: dict[str, Any], origin: str, caller_session_id: str | None) -> dict[str, Any]:
        host = validate_loopback_host(args['host'])
        port = validate_port(args['port'])
        scheme = str(args.get('scheme') or 'http').strip().lower()
        if scheme not in {'http', 'https'}:
            raise AppError('Setup proxy scheme must be http or https.', 400, code='invalid_loopback_target')
        full_path, redacted_path, query_redacted = parse_and_redact_initial_path(args.get('path', '/'))
        allowed_routes = normalize_allowed_routes(args.get('allowedRoutes'))
        allowed_methods = normalize_allowed_methods(args.get('allowedMethods'))
        label = str(args['label']).strip()
        purpose = str(args['purpose']).strip()
        if not label or not purpose:
            raise AppError('Provide both a non-empty label and purpose for the setup preview.', 400)

        raw_rid = args.get('requestId')
        request_id = (raw_rid.strip() if isinstance(raw_rid, str) and raw_rid.strip() else uuid.uuid4().hex)
        if not _STRICT_REQUEST_ID_RE.fullmatch(request_id):
            raise AppError(
                'Invalid setup proxy requestId (must match ^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$).',
                400,
            )

        # Refuse Amplifier's own listening ports (prevent loopback self-SSRF, LH2).
        if port in self._amplifier_own_ports():
            raise AppError(
                'Refusing local setup proxy to Amplifier\'s own listening port.',
                403,
                code='self_ssrf_forbidden',
            )

        listener_pid, listener_proc = await asyncio.to_thread(inspect_listening_process, host, port)

        async with self.service.lock:
            sid = self._resolve_session_id(args, origin, caller_session_id)
            ihash = _intent_hash(sid, host, port, scheme, redacted_path, label, purpose)
            existing = self._records.get(request_id)
            if existing is not None:
                if self._expire_if_needed_locked(existing):
                    self.service._publish_changes(sessions={sid}, globals={'canvas'})
                if existing.get('intentHash') != ihash or existing.get('sessionId') != sid:
                    raise AppError(
                        'A different setup proxy request already used this requestId.',
                        409,
                        code='setup_proxy_request_conflict',
                    )
                out: dict[str, Any] = {'accepted': True, 'duplicate': True, 'result': _receipt(existing)}
                if existing['state'] == 'pending_approval':
                    out['approvalId'] = f'{APPROVAL_PREFIX}{request_id}'
                    if origin == 'ui':
                        out['requestHash'] = existing.get('requestHash')
                return out

            locality, canvas_supported = self._originating_locality_and_canvas(sid)
            now = self._now()
            if not canvas_supported:
                record = {
                    'requestId': request_id,
                    'sessionId': sid,
                    'intentHash': ihash,
                    'state': 'unavailable',
                    'targetPort': port,
                    'createdAt': now,
                    'endedAt': now,
                    'expiresAt': now,
                }
                self._store_record(record)
                return {'accepted': True, 'duplicate': False, 'result': _receipt(record)}

            self._enforce_pending_limits_locked(sid, host, port)
            expires_at = now + DEFAULT_TTL_SECONDS
            authority = f'[{host}]:{port}' if host == '::1' else f'{host}:{port}'
            local_direct_url = f'{scheme}://{authority}{redacted_path}' if locality == 'local' else None

            meta = {
                'requestId': request_id,
                'sessionId': sid,
                'targetHost': host,
                'targetPort': port,
                'scheme': scheme,
                'initialPath': redacted_path,
                'initialPathFull': full_path,
                'queryRedacted': query_redacted,
                'allowedRoutes': allowed_routes,
                'allowedMethods': allowed_methods,
                'listenerPid': listener_pid,
                'listenerProcess': listener_proc,
                'label': label,
                'purpose': purpose,
                'providedByAssistant': True,
                'ttlSeconds': DEFAULT_TTL_SECONDS,
                'expiresAt': expires_at,
                'localDirectUrl': local_direct_url,
            }
            req_hash = self._compute_request_hash(meta)
            record = {
                'requestId': request_id,
                'sessionId': sid,
                'intentHash': ihash,
                'state': 'pending_approval',
                'targetPort': port,
                'createdAt': now,
                'endedAt': None,
                'expiresAt': expires_at,
                'requestHash': req_hash,
            }
            self._store_record(record)
            self._pending_meta[request_id] = meta

            card = {
                'id': f'{APPROVAL_PREFIX}{request_id}',
                'kind': 'setup-proxy',
                'requiresHuman': True,
                'tool': 'setupProxy',
                'title': 'Open local setup page',
                'prompt': (
                    f'Open local setup page at {scheme}://{authority}{redacted_path} inside an isolated Canvas frame. '
                    f'Label and purpose are provided by the assistant.'
                ),
                'options': ['allow', 'deny'],
                'status': 'pending',
                'requestHash': req_hash,
                'createdAt': now,
                'expiresAt': expires_at,
                'setupProxy': {
                    'requestId': request_id,
                    'targetHost': host,
                    'targetPort': port,
                    'scheme': scheme,
                    'initialPath': redacted_path,
                    'queryRedacted': query_redacted,
                    'listenerProcess': listener_proc,
                    'label': label,
                    'purpose': purpose,
                    'providedByAssistant': True,
                    'ttlSeconds': DEFAULT_TTL_SECONDS,
                    'localDirectUrl': local_direct_url,
                },
            }
            session = self.service._session(sid)
            session.setdefault('approvals', []).append(card)
            self.service._publish_changes(sessions={sid})
            self._schedule_timer(request_id, expires_at)

            resp: dict[str, Any] = {
                'accepted': True,
                'duplicate': False,
                'approvalId': card['id'],
                'result': _receipt(record),
            }
            if origin == 'ui':
                resp['requestHash'] = req_hash
            return resp

    async def _status(self, args: dict[str, Any], origin: str, caller_session_id: str | None) -> dict[str, Any]:
        rid = args['requestId'].strip()
        async with self.service.lock:
            sid = self._resolve_session_id(args, origin, caller_session_id)
            record = self._records.get(rid)
            if record is None or record.get('sessionId') != sid:
                raise AppError('Setup proxy request not found.', 404)
            if self._expire_if_needed_locked(record):
                self.service._publish_changes(sessions={sid}, globals={'canvas'})
            return {'accepted': True, 'result': _receipt(record)}

    async def _keep_open(self, args: dict[str, Any], origin: str) -> dict[str, Any]:
        if origin != 'ui':
            raise AppError('Only the authenticated owner can extend a setup proxy session.', 403)
        rid = args['requestId'].strip()
        async with self.service.lock:
            record = self._records.get(rid)
            live = self._live_by_id.get(rid)
            if record is None or live is None or record['state'] != 'active':
                raise AppError('No active setup proxy session to extend.', 409)
            if self._expire_if_needed_locked(record):
                self.service._publish_changes(sessions={record['sessionId']}, globals={'canvas'})
                raise AppError('Setup proxy session already expired.', 409)
            now = self._now()
            max_exp = record['createdAt'] + MAX_TOTAL_LIFETIME_SECONDS
            new_exp = min(now + DEFAULT_TTL_SECONDS, max_exp)
            live.expires_at = new_exp
            record['expiresAt'] = new_exp
            self._store_record(record)
            self._sync_transient_canvas(record['sessionId'], live, state='active', request_id=rid)
            self.service._publish_changes(sessions={record['sessionId']}, globals={'canvas'})
            self._schedule_timer(rid, new_exp)
            return {'accepted': True, 'result': _receipt(record), 'expiresAt': new_exp}

    async def _end(self, args: dict[str, Any], origin: str) -> dict[str, Any]:
        if origin != 'ui':
            raise AppError('Only the authenticated owner can end a setup proxy session.', 403)
        rid = args['requestId'].strip()
        async with self.service.lock:
            record = self._records.get(rid)
            if record is None:
                raise AppError('Setup proxy session not found.', 404)
            if record['state'] in {'pending_approval', 'active'}:
                self._terminate_locked(record, new_state='ended', reason='owner_ended')
                self.service._publish_changes(sessions={record['sessionId']}, globals={'canvas'})
            return {'accepted': True, 'result': _receipt(record)}

    def end_for_canvas_close(self, canvas: dict[str, Any] | None) -> bool:
        """Called synchronously under service.lock when owner explicitly closes a setup-proxy Canvas view."""
        if not isinstance(canvas, dict) or canvas.get('kind') != 'setup-proxy':
            return False
        rid: str | None = None
        sp = canvas.get('setupProxy')
        if isinstance(sp, dict) and isinstance(sp.get('requestId'), str) and sp['requestId']:
            rid = sp['requestId']
        else:
            cid = canvas.get('id')
            if isinstance(cid, str):
                for prefix in (CANVAS_ID_PREFIX, APPROVAL_PREFIX):
                    if cid.startswith(prefix):
                        rid = cid[len(prefix):]
                        break
        if not rid:
            return False
        record = self._records.get(rid)
        if record is not None and record['state'] == 'active':
            self._terminate_locked(record, new_state='ended', reason='owner_closed_canvas')
            return True
        return False

    def end_for_session(self, session_id: str) -> int:
        """Terminate any pending or active setup proxy sessions belonging to a deleted chat (under service.lock)."""
        ended = 0
        for record in list(self._records.values()):
            if record.get('sessionId') != session_id:
                continue
            if record.get('state') in {'pending_approval', 'active'}:
                new_state = 'ended' if record['state'] == 'active' else 'declined'
                self._terminate_locked(record, new_state=new_state, reason='session_deleted')
                ended += 1
        return ended

    async def decide(
        self,
        args: dict[str, Any],
        origin: str,
        command_id: str | None,
        include_state: bool = True,
        *,
        admission_check: Any = None,
    ) -> dict[str, Any]:
        """Handle user-only ``approval.respond`` for ``setup-proxy:<requestId>`` (LH1)."""
        if callable(admission_check):
            admission_check()
        if origin != 'ui':
            raise AppError(
                'Local setup proxy consent requires the authenticated owner UI and is never auto-approved by Full access.',
                403,
                code='owner_consent_required',
            )
        approval_id = str(args['id'])
        if not approval_id.startswith(APPROVAL_PREFIX):
            raise AppError('Not a setup proxy approval ID.', 400)
        request_id = approval_id[len(APPROVAL_PREFIX):]
        decision = args['decision']

        async with self.service.lock:
            sid = args.get('sessionId') or self.service.state.get('selectedSessionId')
            if not sid:
                raise AppError('No session selected.', 400)
            self.service._session(sid)
            record = self._records.get(request_id)
            if record is None or record.get('sessionId') != sid:
                raise AppError('Setup proxy approval not found.', 404)

            if self._expire_if_needed_locked(record):
                self.service._publish_changes(sessions={sid}, globals={'canvas'})
                raise AppError('Setup proxy request expired; request a new setup preview.', 409, code='setup_proxy_expired')

            if record['state'] != 'pending_approval':
                if command_id and record.get('decisionCommandId') == command_id:
                    return {
                        'accepted': True,
                        'duplicate': True,
                        'result': _receipt(record),
                        **({'state': self.service.browser_state()} if include_state else {}),
                    }
                raise AppError(
                    f'Setup proxy request already resolved ({record["state"]}).',
                    409,
                    code='setup_proxy_already_resolved',
                )

            expected_hash = args.get('expectedRequestHash')
            if not isinstance(expected_hash, str) or not expected_hash.strip():
                raise AppError('Setup proxy approval requires expectedRequestHash binding.', 409, code='missing_request_hash')
            if expected_hash != record.get('requestHash'):
                raise AppError('Setup proxy approval hash does not match the current consent card.', 409, code='stale_request_hash')

            if decision in {'deny', 'reject'}:
                record['decisionCommandId'] = command_id
                self._terminate_locked(record, new_state='declined', reason='owner_declined')
                self.service._publish_changes(sessions={sid})
                return {
                    'accepted': True,
                    'result': _receipt(record),
                    **({'state': self.service.browser_state()} if include_state else {}),
                }

            meta = self._pending_meta.get(request_id)
            if meta is None:
                self._terminate_locked(record, new_state='unavailable', reason='missing_metadata')
                self.service._publish_changes(sessions={sid})
                return {
                    'accepted': True,
                    'result': _receipt(record),
                    **({'state': self.service.browser_state()} if include_state else {}),
                }
            host = meta['targetHost']
            port = meta['targetPort']
            if port in self._amplifier_own_ports():
                self._terminate_locked(record, new_state='unavailable', reason='self_ssrf_forbidden')
                self.service._publish_changes(sessions={sid})
                raise AppError('Refusing local setup proxy to Amplifier\'s own listening port.', 403, code='self_ssrf_forbidden')

        # Probe upstream loopback reachability outside service.lock (non-blocking)
        reachable = await asyncio.to_thread(_probe_loopback_connect, host, port)
        live_pid, live_proc = await asyncio.to_thread(inspect_listening_process, host, port)

        async with self.service.lock:
            record = self._records.get(request_id)
            meta = self._pending_meta.pop(request_id, None)
            if record is None or meta is None or record['state'] != 'pending_approval':
                raise AppError('Setup proxy request is no longer pending.', 409)
            record['decisionCommandId'] = command_id

            if not reachable:
                self._terminate_locked(record, new_state='unavailable', reason='upstream_refused')
                self.service._publish_changes(sessions={sid})
                return {
                    'accepted': True,
                    'result': _receipt(record),
                    **({'state': self.service.browser_state()} if include_state else {}),
                }

            # LH1 changed-target fence: if the consent card observed a listening PID,
            # fail closed when a different process has taken over the port before approval.
            card_pid = meta.get('listenerPid')
            if card_pid is not None and live_pid != card_pid:
                self._terminate_locked(record, new_state='unavailable', reason='listener_identity_changed')
                self.service._publish_changes(sessions={sid})
                return {
                    'accepted': True,
                    'result': _receipt(record),
                    **({'state': self.service.browser_state()} if include_state else {}),
                }

            now = self._now()
            expires_at = now + DEFAULT_TTL_SECONDS
            token = secrets.token_urlsafe(24)  # 192 bits >= 128-bit requirement (LH3)
            live = LiveProxySession(
                request_id=request_id,
                session_id=sid,
                token=token,
                host=host,
                port=port,
                scheme=meta['scheme'],
                initial_path_full=meta['initialPathFull'],
                initial_path_redacted=meta['initialPath'],
                allowed_routes=tuple(meta['allowedRoutes']),
                allowed_methods=tuple(meta['allowedMethods']),
                listener_pid=live_pid if live_pid is not None else card_pid,
                listener_process=live_proc or meta.get('listenerProcess'),
                created_at=now,
                expires_at=expires_at,
                last_pid_check_at=now,
            )
            self._live_by_id[request_id] = live
            self._live_by_token[token] = live
            record['state'] = 'active'
            record['expiresAt'] = expires_at
            self._store_record(record)
            self._update_session_card(record, status='allow', outcome='active')
            self._sync_transient_canvas(sid, live, state='active', request_id=request_id)
            self.service._publish_changes(sessions={sid}, globals={'canvas'})
            self._schedule_timer(request_id, expires_at)

            return {
                'accepted': True,
                'result': _receipt(record),
                **({'state': self.service.browser_state()} if include_state else {}),
            }

    def get_live_by_id(self, request_id: str) -> LiveProxySession | None:
        live = self._live_by_id.get(request_id)
        if live is None or self._now() >= live.expires_at:
            return None
        return live

    async def get_live_by_id_async(self, request_id: str) -> LiveProxySession | None:
        live = self._live_by_id.get(request_id)
        if live is None:
            return None
        if self._now() >= live.expires_at:
            async with self.service.lock:
                record = self._records.get(request_id)
                if record is not None and record['state'] == 'active':
                    self._terminate_locked(record, new_state='expired', reason='expired')
                    self.service._publish_changes(sessions={record['sessionId']}, globals={'canvas'})
            return None
        return live

    async def lookup_token_async(self, token: str) -> tuple[LiveProxySession | None, int]:
        """Constant-time token lookup returning (live_session, error_status: 404 or 410), lock-safe on expiry."""
        matched: LiveProxySession | None = None
        for active_token, session in list(self._live_by_token.items()):
            if hmac_compare(active_token, token):
                matched = session
                break
        if matched is not None:
            if self._now() >= matched.expires_at:
                async with self.service.lock:
                    record = self._records.get(matched.request_id)
                    if record is not None and record['state'] == 'active':
                        self._terminate_locked(record, new_state='expired', reason='expired')
                        self.service._publish_changes(sessions={record['sessionId']}, globals={'canvas'})
                return None, 410
            return matched, 200
        for dead_token in list(self._terminated_tokens):
            if hmac_compare(dead_token, token):
                return None, 410
        return None, 404

    def lookup_token(self, token: str) -> tuple[LiveProxySession | None, int]:
        """Non-mutating constant-time token lookup returning (live_session, error_status: 404 or 410)."""
        for active_token, session in list(self._live_by_token.items()):
            if hmac_compare(active_token, token):
                if self._now() >= session.expires_at:
                    return None, 410
                return session, 200
        for dead_token in list(self._terminated_tokens):
            if hmac_compare(dead_token, token):
                return None, 410
        return None, 404

    async def terminate_unavailable(self, request_id: str, reason: str) -> None:
        async with self.service.lock:
            record = self._records.get(request_id)
            if record is not None and record['state'] == 'active':
                self._terminate_locked(record, new_state='unavailable', reason=reason)
                self.service._publish_changes(sessions={record['sessionId']}, globals={'canvas'})


def hmac_compare(a: str, b: str) -> bool:
    import hmac
    return hmac.compare_digest(a.encode('utf-8'), b.encode('utf-8'))
