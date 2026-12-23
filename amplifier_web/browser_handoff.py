"""Interactive browser handoff coordinator (U-3).

Implements the interactive browser handoff section of ``contracts/computers.v1.md``:
- Single execution owner & capability discovery: component-backed handoffs require
  an interactive computer whose public interface advertises interactive handoff;
  headless targets and unadvertised components return truthful ``unavailable``.
  Reach-free link-card mode presents the same trusted origin-disclosing chat card
  with explicit **Continue in browser**, **Done**, and **Cancel** controls.
- At most one active (``pending`` or ``active``) handoff per conversation.
- Trusted presentation & destination policy: host-derived punycode origin, target
  computer display name, assistant-labeled purpose; rejects userinfo, non-http(s),
  model-visible OAuth/secret parameters, host-loopback callbacks, and disallowed
  loopback targets (always refused for link mode, remote computers, and isolated
  guest private computers).
- Credential & observation confidentiality: validated open URLs live strictly in
  memory (never in SQLite durable receipts, card payloads, transcripts, or logs);
  observation and input tools targeting the handoff device/tab are blocked until
  terminal state.
- Finite, interruptible, non-replaying lifecycle with explicit terminal states:
  ``completed``, ``cancelled``, ``expired``, ``unavailable``, and ``unknown``.
  Host restart reconciles ``active`` -> ``unknown`` and ``pending`` -> ``expired``
  without ever reopening or replaying a handoff.
"""

from __future__ import annotations

import asyncio
import hashlib
import ipaddress
import json
import re
import time
import uuid
from dataclasses import dataclass
from typing import Any
from urllib.parse import parse_qsl, urlsplit

from .errors import AppError

BROWSER_HANDOFF_RECORD_KIND = 'browser_handoff'
APPROVAL_PREFIX = 'browser-handoff:'
DEFAULT_TTL_SECONDS = 10 * 60
TERMINAL_STATES = frozenset({'completed', 'cancelled', 'expired', 'unavailable', 'unknown'})

_STRICT_REQUEST_ID_RE = re.compile(r'^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$')

_SENSITIVE_PARAM_NAMES = frozenset({
    'code',
    'state',
    'code_challenge',
    'code_challenge_method',
    'code_verifier',
    'token',
    'access_token',
    'id_token',
    'refresh_token',
    'session_id',
    'session_state',
    'client_secret',
    'api_key',
    'apikey',
    'secret',
    'password',
    'passwd',
    'authorization',
    'auth',
    'ticket',
    'nonce',
    'sid',
    'session',
})

_REDIRECT_PARAM_NAMES = frozenset({
    'redirect_uri',
    'redirect',
    'callback',
    'callback_url',
    'return_to',
    'return_url',
    'next',
    'continue',
})

BROWSER_HANDOFF_ACTIONS = frozenset({
    'computers.handoff.request',
    'computers.handoff.continue',
    'computers.handoff.complete',
    'computers.handoff.cancel',
    'computers.handoff.status',
})


def definitions(schema, string) -> dict[str, tuple[str, dict[str, Any]]]:
    rid = {'type': 'string', 'pattern': r'^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$'}
    return {
        'computers.handoff.request': (
            'Request an interactive browser handoff for a sign-in, consent or OAuth step requiring direct human browser action. Displays a trusted origin-disclosing chat card (Continue in browser, Done, Cancel); never opens unprompted, never places secrets or OAuth state/PKCE parameters in the URL, and returns truthful unavailable for headless or unsupported targets.',
            schema({
                'sessionId': string(200),
                'deviceId': string(200),
                'url': string(4096),
                'purpose': string(300),
                'mode': {'enum': ['auto', 'component', 'link']},
                'expectedReturnOrigin': string(512),
                'requestId': rid,
                'target': {'type': 'object'},
            }, ['url', 'purpose']),
        ),
        'computers.handoff.continue': (
            'UI/owner-only: activate Continue in browser for a pending browser handoff using its exact expectedRequestHash.',
            schema({
                'sessionId': string(200),
                'requestId': rid,
                'expectedRequestHash': string(128),
            }, ['requestId', 'expectedRequestHash']),
        ),
        'computers.handoff.complete': (
            'UI/owner-only: mark an active browser handoff as Done using its exact expectedRequestHash.',
            schema({
                'sessionId': string(200),
                'requestId': rid,
                'expectedRequestHash': string(128),
            }, ['requestId', 'expectedRequestHash']),
        ),
        'computers.handoff.cancel': (
            'UI/owner-only: cancel a pending or active browser handoff using its exact expectedRequestHash without closing pre-existing tabs.',
            schema({
                'sessionId': string(200),
                'requestId': rid,
                'expectedRequestHash': string(128),
            }, ['requestId', 'expectedRequestHash']),
        ),
        'computers.handoff.status': (
            'Read the non-sensitive state receipt of a browser handoff (never exposes path, query, fragment or callback URLs).',
            schema({
                'sessionId': string(200),
                'requestId': rid,
            }, ['requestId']),
        ),
    }


def _punycode_host(hostname: str) -> str:
    """Convert an internationalized hostname to ASCII punycode (contracts/computers.v1.md)."""
    raw = hostname.strip().rstrip('.')
    if not raw:
        raise AppError('Browser handoff destination requires a valid hostname.', 400, code='invalid_handoff_url')
    # Literal IPv6 or IPv4 addresses do not go through IDNA.
    try:
        ip = ipaddress.ip_address(raw)
        return str(ip)
    except ValueError:
        pass
    try:
        ascii_host = raw.encode('idna').decode('ascii').lower()
    except UnicodeError as exc:
        raise AppError('Browser handoff hostname could not be encoded as valid ASCII/punycode.', 400, code='invalid_handoff_url') from exc
    if not ascii_host or any(c.isspace() or c in '/\\@?#' for c in ascii_host):
        raise AppError('Browser handoff destination hostname is invalid.', 400, code='invalid_handoff_url')
    return ascii_host


def is_loopback_host(host: str) -> bool:
    """True for localhost, *.localhost, 127.0.0.0/8, ::1, 0.0.0.0, ::, or IPv4-mapped loopback."""
    lower = host.strip().lower().strip('[]')
    if lower in {'localhost', '0.0.0.0', '::', '::1'} or lower.endswith('.localhost'):
        return True
    try:
        ip = ipaddress.ip_address(lower)
        if ip.is_loopback or ip.is_unspecified:
            return True
        if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
            return ip.ipv4_mapped.is_loopback or ip.ipv4_mapped.is_unspecified
    except ValueError:
        pass
    return False


def _format_origin(scheme: str, punycode_host: str, port: int | None) -> str:
    is_v6 = ':' in punycode_host
    host_part = f'[{punycode_host}]' if is_v6 else punycode_host
    default_port = 443 if scheme == 'https' else 80
    if port is not None and port != default_port:
        return f'{scheme}://{host_part}:{port}'
    return f'{scheme}://{host_part}'


def validate_origin_only(raw_origin: str) -> str:
    """Validate an origin-only string (e.g. expectedReturnOrigin) and return canonical punycode origin."""
    if not isinstance(raw_origin, str) or not raw_origin.strip():
        raise AppError('Expected return origin must be a non-empty origin URL.', 400, code='invalid_handoff_url')
    parsed = urlsplit(raw_origin.strip())
    scheme = (parsed.scheme or '').lower()
    if scheme not in {'https', 'http'}:
        raise AppError('Expected return origin must use https:// or http://.', 400, code='invalid_handoff_url')
    if parsed.username or parsed.password:
        raise AppError('URLs with embedded userinfo are rejected.', 400, code='invalid_handoff_url')
    if not parsed.hostname:
        raise AppError('Expected return origin requires a hostname.', 400, code='invalid_handoff_url')
    if (parsed.path not in {'', '/'}) or parsed.query or parsed.fragment:
        raise AppError('Expected return origin must be an origin only (no path, query, or fragment).', 400, code='invalid_handoff_url')
    try:
        port = parsed.port
    except ValueError as exc:
        raise AppError('Invalid port in expected return origin.', 400, code='invalid_handoff_url') from exc
    host = _punycode_host(parsed.hostname)
    if is_loopback_host(host):
        raise AppError('Host-loopback return origins are not permitted in interactive browser handoffs.', 400, code='loopback_handoff_rejected')
    if scheme != 'https':
        raise AppError('Expected return origin must use https://.', 400, code='invalid_handoff_url')
    return _format_origin(scheme, host, port)


def validate_handoff_url(raw_url: str, *, allow_loopback: bool = False) -> tuple[str, str, bool]:
    """Validate a handoff destination URL.

    Returns ``(canonical_punycode_origin, validated_url, is_loopback)``.
    Enforces contracts/computers.v1.md destination policy and credential confidentiality:
    - Rejects userinfo (user:pass@) always.
    - Rejects non-https/http schemes; non-loopback requires https://.
    - Converts IDN hostnames to ASCII punycode.
    - Rejects model-visible OAuth/secret query or fragment parameters and host-loopback callbacks.
    - Rejects loopback destinations unless ``allow_loopback`` is explicitly True.
    """
    if not isinstance(raw_url, str) or not raw_url.strip():
        raise AppError('Browser handoff requires a destination URL.', 400, code='invalid_handoff_url')
    cleaned = raw_url.strip()
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in cleaned):
        raise AppError('Browser handoff URL contains invalid control characters.', 400, code='invalid_handoff_url')
    parsed = urlsplit(cleaned)
    scheme = (parsed.scheme or '').lower()
    if scheme not in {'https', 'http'}:
        raise AppError('Browser handoff destination must use https:// (or http:// only for permitted local context).', 400, code='invalid_handoff_url')
    if parsed.username or parsed.password:
        raise AppError('Browser handoff URLs with embedded userinfo are always rejected.', 400, code='invalid_handoff_url')
    if not parsed.hostname:
        raise AppError('Browser handoff destination requires a hostname.', 400, code='invalid_handoff_url')
    try:
        port = parsed.port
    except ValueError as exc:
        raise AppError('Browser handoff destination port is invalid.', 400, code='invalid_handoff_url') from exc

    host = _punycode_host(parsed.hostname)
    loopback = is_loopback_host(host)
    if loopback and not allow_loopback:
        raise AppError(
            'Loopback browser handoff destinations are rejected unless the selected computer establishes a shared local context.',
            403,
            code='loopback_handoff_rejected',
        )
    if not loopback and scheme != 'https':
        raise AppError('Non-loopback browser handoff destinations must use https://.', 400, code='invalid_handoff_url')

    # Reject model-visible OAuth/auth parameters and loopback callbacks in query or fragment.
    for raw_part in (parsed.query, parsed.fragment):
        if not raw_part:
            continue
        for key, value in parse_qsl(raw_part, keep_blank_values=True):
            lower_key = key.strip().lower()
            if lower_key in _SENSITIVE_PARAM_NAMES:
                raise AppError(
                    f'Interactive browser handoff rejects model-visible authentication parameter "{key}". '
                    'Authentication owners must construct and consume OAuth state/PKCE/tokens outside the handoff URL.',
                    400,
                    code='sensitive_handoff_url_rejected',
                )
            if lower_key in _REDIRECT_PARAM_NAMES and value:
                try:
                    cb = urlsplit(value.strip())
                    if cb.hostname and is_loopback_host(_punycode_host(cb.hostname)):
                        raise AppError(
                            'Interactive browser handoff rejects host-loopback callback parameters.',
                            400,
                            code='sensitive_handoff_url_rejected',
                        )
                except AppError:
                    raise
                except ValueError:
                    pass

    origin = _format_origin(scheme, host, port)
    # Rebuild canonical ASCII URL with punycode host so browser opens the exact disclosed origin.
    path = parsed.path or '/'
    rebuilt = f'{origin}{path}'
    if parsed.query:
        rebuilt = f'{rebuilt}?{parsed.query}'
    if parsed.fragment:
        rebuilt = f'{rebuilt}#{parsed.fragment}'
    return origin, rebuilt, loopback


def _receipt(record: dict[str, Any]) -> dict[str, Any]:
    """Strict non-sensitive browser handoff receipt — NEVER includes path, query, fragment, or raw URL."""
    out: dict[str, Any] = {
        'requestId': record['requestId'],
        'state': record['state'],
        'origin': record['origin'],
        'mode': record['mode'],
        'deviceLabel': record['deviceLabel'],
        'createdAt': record['createdAt'],
        'endedAt': record.get('endedAt'),
    }
    if record.get('deviceId'):
        out['deviceId'] = record['deviceId']
    return out


def _intent_hash(
    session_id: str,
    origin: str,
    mode: str,
    device_id: str | None,
    purpose: str,
    expected_return_origin: str | None,
) -> str:
    payload = json.dumps(
        {
            'sessionId': session_id,
            'origin': origin,
            'mode': mode,
            'deviceId': device_id,
            'purpose': purpose,
            'expectedReturnOrigin': expected_return_origin,
        },
        sort_keys=True,
        separators=(',', ':'),
    )
    return hashlib.sha256(payload.encode('utf-8')).hexdigest()


def _request_hash(record: dict[str, Any], purpose: str, expected_return_origin: str | None) -> str:
    payload = json.dumps(
        {
            'requestId': record['requestId'],
            'sessionId': record['sessionId'],
            'origin': record['origin'],
            'mode': record['mode'],
            'deviceId': record.get('deviceId'),
            'deviceLabel': record['deviceLabel'],
            'purpose': purpose,
            'expectedReturnOrigin': expected_return_origin,
            'expiresAt': record['expiresAt'],
        },
        sort_keys=True,
        separators=(',', ':'),
    )
    return hashlib.sha256(payload.encode('utf-8')).hexdigest()


def _component_handoff_method(readiness: dict[str, Any] | None) -> str | None:
    """Discover a component's public interactive browser handoff method from its readiness/capabilities."""
    if not isinstance(readiness, dict):
        return None
    caps = readiness.get('capabilities')
    if isinstance(caps, dict):
        ih = caps.get('interactiveHandoff') if 'interactiveHandoff' in caps else caps.get('interactive_handoff')
        if ih is False:
            return None
        if isinstance(ih, dict):
            if ih.get('supported') is False or ih.get('available') is False:
                return None
            method = ih.get('method') or ih.get('startMethod') or ih.get('start_method')
            if isinstance(method, str) and method.strip():
                return method.strip()
            if ih.get('supported') is True or ih.get('available') is True:
                return 'browser.handoff.start'
        elif ih is True:
            return 'browser.handoff.start'
    methods = readiness.get('methods')
    if isinstance(methods, list):
        names = {
            (m.get('name') if isinstance(m, dict) else m)
            for m in methods
            if isinstance(m, (str, dict))
        }
        for candidate in ('browser.handoff.start', 'browser.handoff'):
            if candidate in names:
                return candidate
    return None


@dataclass
class LiveBrowserHandoff:
    """Strictly in-memory state for a pending/active browser handoff (never persisted to SQLite)."""

    request_id: str
    session_id: str
    mode: str  # 'component' | 'link'
    origin: str
    open_url: str  # validated URL, strictly in memory!
    purpose: str
    device_id: str | None
    device_label: str
    expected_return_origin: str | None
    expires_at: float
    target: dict[str, Any] | None = None
    component_method: str | None = None
    component_handoff_id: str | None = None
    handoff_target: dict[str, Any] | None = None


class BrowserHandoffManager:
    """Owner-consented interactive browser handoff coordinator (U-3 / computers.v1.md)."""

    def __init__(self, service: Any) -> None:
        self.service = service
        self._records: dict[str, dict[str, Any]] = {}
        self._live: dict[str, LiveBrowserHandoff] = {}
        self._timers: dict[str, asyncio.TimerHandle] = {}
        self._load_and_reconcile_on_startup()

    def _now(self) -> float:
        return time.time()

    def close(self) -> None:
        for handle in list(self._timers.values()):
            handle.cancel()
        self._timers.clear()
        self._live.clear()

    def _cancel_timer(self, request_id: str) -> None:
        handle = self._timers.pop(request_id, None)
        if handle is not None:
            handle.cancel()

    def _schedule_timer(self, request_id: str, expires_at: float) -> None:
        self._cancel_timer(request_id)
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        delay = max(0.05, expires_at - self._now())

        def _on_expire() -> None:
            asyncio.create_task(self._expire_from_timer(request_id))

        self._timers[request_id] = loop.call_later(delay, _on_expire)

    async def _expire_from_timer(self, request_id: str) -> None:
        self._timers.pop(request_id, None)
        async with self.service.lock:
            record = self._records.get(request_id)
            if record is not None and record['state'] in {'pending', 'active'}:
                self._settle_locked(record, new_state='expired', reason='expired')
                self.service._publish_changes(sessions={record['sessionId']})

    def _store_record(self, record: dict[str, Any]) -> None:
        """Persist strictly non-sensitive receipt fields to SQLite (NEVER URLs, paths, or tokens)."""
        persisted = {
            'requestId': record['requestId'],
            'sessionId': record['sessionId'],
            'intentHash': record['intentHash'],
            'state': record['state'],
            'origin': record['origin'],
            'mode': record['mode'],
            'deviceId': record.get('deviceId'),
            'deviceLabel': record['deviceLabel'],
            'createdAt': record['createdAt'],
            'endedAt': record.get('endedAt'),
            'expiresAt': record['expiresAt'],
            'requestHash': record.get('requestHash'),
        }
        self._records[record['requestId']] = persisted
        self.service.db.execute(
            'INSERT OR REPLACE INTO shell_records (kind, id, value) VALUES (?, ?, ?)',
            (BROWSER_HANDOFF_RECORD_KIND, record['requestId'], json.dumps(persisted)),
        )
        self.service.db.commit()

    def _load_and_reconcile_on_startup(self) -> None:
        """Reconcile any in-flight handoffs across host restart: active -> unknown, pending -> expired."""
        rows = self.service.db.execute(
            'SELECT id, value FROM shell_records WHERE kind = ?',
            (BROWSER_HANDOFF_RECORD_KIND,),
        ).fetchall()
        now = self._now()
        for rid, raw in rows:
            try:
                record = json.loads(raw)
            except (TypeError, ValueError):
                continue
            if not isinstance(record, dict) or record.get('requestId') != rid:
                continue
            state = record.get('state')
            if state in {'pending', 'active'}:
                # Active handoffs had a dispatched navigation whose outcome is uncertain after restart -> unknown.
                new_state = 'unknown' if state == 'active' else 'expired'
                record['state'] = new_state
                record['endedAt'] = now
                self._store_record(record)
                self._update_session_card(record, status=new_state, outcome=new_state, reason='host_restarted')
            else:
                self._records[rid] = record

    def _update_session_card(
        self,
        record: dict[str, Any],
        *,
        status: str,
        outcome: str | None = None,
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
                if outcome is not None:
                    approval['browserHandoffOutcome'] = outcome
                if isinstance(approval.get('browserHandoff'), dict):
                    approval['browserHandoff']['state'] = record['state']
                if reason:
                    approval['resolutionReason'] = reason
                break

    def _settle_locked(self, record: dict[str, Any], *, new_state: str, reason: str | None = None) -> None:
        rid = record['requestId']
        self._cancel_timer(rid)
        self._live.pop(rid, None)
        if record['state'] not in TERMINAL_STATES:
            record['state'] = new_state
            record['endedAt'] = self._now()
            self._store_record(record)
            self._update_session_card(record, status=new_state, outcome=new_state, reason=reason)

    def _expire_if_needed_locked(self, record: dict[str, Any]) -> bool:
        if record['state'] in {'pending', 'active'} and self._now() >= record['expiresAt']:
            self._settle_locked(record, new_state='expired', reason='expired')
            return True
        return False

    def _resolve_session_id(self, args: dict[str, Any], origin: str, caller_session_id: str | None) -> str:
        if origin == 'agent':
            if not caller_session_id:
                raise AppError('Browser handoff requires a calling conversation.', 403)
            sid = args.get('sessionId') or caller_session_id
            if sid != caller_session_id:
                raise AppError('Browser handoff requests belong to the calling conversation.', 403)
        else:
            sid = args.get('sessionId') or caller_session_id or self.service.state.get('selectedSessionId')
        if not sid:
            raise AppError('Select or specify a session for browser handoff.', 400)
        self.service._session(sid)
        return sid

    def is_observation_blocked(self, session_id: str | None, device_id: str | None, target: Any = None) -> bool:
        """True while a pending or active handoff blocks observation/input on this conversation."""
        if not session_id:
            return False
        now = self._now()
        for live in list(self._live.values()):
            if live.session_id != session_id:
                continue
            record = self._records.get(live.request_id)
            if record is None or record['state'] not in {'pending', 'active'} or now >= live.expires_at:
                continue
            # Component-mode handoffs bind to their target device/tab; link-mode handoffs also block
            # computer observation for this conversation so an agent cannot bypass observation blocking via mode='link'.
            if live.mode == 'component' and device_id and live.device_id and live.device_id != device_id:
                continue
            h_target = live.handoff_target or live.target
            if live.mode == 'component' and isinstance(h_target, dict) and isinstance(target, dict):
                h_id = h_target.get('id') or h_target.get('tab_id')
                t_id = target.get('id') or target.get('tab_id')
                if h_id is not None and t_id is not None and str(h_id) != str(t_id):
                    continue
            return True
        return False

    def request_hash(self, approval_id: str) -> str | None:
        if not approval_id.startswith(APPROVAL_PREFIX):
            return None
        record = self._records.get(approval_id[len(APPROVAL_PREFIX):])
        return record.get('requestHash') if record else None

    def active_for_session(self, session_id: str) -> dict[str, Any] | None:
        for rec in list(self._records.values()):
            if rec.get('sessionId') != session_id:
                continue
            if rec['state'] in {'pending', 'active'}:
                if self._now() < rec['expiresAt']:
                    return rec
        return None

    async def cancel_for_interrupt(self, session_id: str) -> list[dict[str, Any]]:
        """Cancel any pending or active browser handoff on Interrupt without closing pre-existing tabs."""
        to_notify: list[tuple[str, str, str]] = []
        settled: list[dict[str, Any]] = []
        async with self.service.lock:
            for record in list(self._records.values()):
                if record.get('sessionId') != session_id:
                    continue
                if record['state'] in {'pending', 'active'}:
                    live = self._live.get(record['requestId'])
                    if live is not None and live.mode == 'component' and live.device_id and record['state'] == 'active':
                        to_notify.append((live.device_id, live.request_id, live.component_handoff_id or live.request_id))
                    self._settle_locked(record, new_state='cancelled', reason='interrupted')
                    settled.append(_receipt(record))
            if settled:
                self.service._publish_changes(sessions={session_id})

        for device_id, rid, comp_id in to_notify:
            try:
                await self.service.computers.call(
                    device_id,
                    'browser.handoff.cancel',
                    {'request_id': rid, 'handoff_id': comp_id, 'preserve_existing_tabs': True},
                )
            except Exception:
                pass
        return settled

    def end_for_session(self, session_id: str) -> int:
        """Terminate any pending/active handoffs belonging to a deleted chat (under service.lock)."""
        ended = 0
        for record in list(self._records.values()):
            if record.get('sessionId') != session_id:
                continue
            if record['state'] in {'pending', 'active'}:
                self._settle_locked(record, new_state='cancelled', reason='session_deleted')
                ended += 1
        return ended

    async def dispatch(
        self,
        action: str,
        args: dict[str, Any],
        origin: str,
        caller_session_id: str | None,
        command_id: str | None = None,
    ) -> dict[str, Any]:
        if action == 'computers.handoff.request':
            return await self._request(args, origin, caller_session_id)
        if action == 'computers.handoff.continue':
            return await self._continue(args, origin, command_id)
        if action == 'computers.handoff.complete':
            return await self._complete(args, origin, command_id)
        if action == 'computers.handoff.cancel':
            return await self._cancel(args, origin, command_id)
        if action == 'computers.handoff.status':
            return await self._status(args, origin, caller_session_id)
        raise AppError(f'Unknown browser handoff action {action!r}.', 400)

    def _resolve_target_computer(
        self,
        sid: str,
        explicit_device_id: str | None,
        mode: str,
        expected_return_origin: str | None,
    ) -> tuple[str, str | None, str, dict[str, Any] | None, bool, str | None]:
        """Resolve mode & target computer.

        Returns ``(resolved_mode, device_id, device_label, readiness, allow_loopback, unavailable_reason)``.
        """
        if mode == 'link':
            return 'link', None, 'Your browser', None, False, None

        computers = self.service.computers
        rows = computers.rows()
        chosen_id: str | None = None
        if explicit_device_id:
            if not any(r.get('id') == explicit_device_id for r in rows):
                return 'component', explicit_device_id, explicit_device_id, None, False, 'Selected computer is not available.'
            chosen_id = explicit_device_id
        else:
            from .computer_resolution import resolve_computer
            try:
                chosen_id, _ = resolve_computer(computers, sid, explicit_device_id=None, rows=rows)
            except AppError:
                chosen_id = None

        if not chosen_id:
            if mode == 'auto' and not explicit_device_id and not expected_return_origin:
                return 'link', None, 'Your browser', None, False, None
            return 'component', None, 'Unavailable computer', None, False, 'No ready interactive computer is available.'

        row = next((r for r in rows if r.get('id') == chosen_id), None)
        if row is None:
            return 'component', chosen_id, chosen_id, None, False, 'Selected computer is not available.'

        device_label = str(row.get('name') or row.get('label') or chosen_id)
        readiness = computers.readiness.get(chosen_id)
        is_headless = bool(
            row.get('managedBrowserOnly')
            or row.get('headless')
            or (isinstance(readiness, dict) and readiness.get('headless') is True)
            or (isinstance(readiness, dict) and isinstance(readiness.get('device'), dict) and readiness['device'].get('headless') is True)
        )
        is_guest_private = bool(
            row.get('sandboxGuest')
            or row.get('privateComputer')
            or computers.guest_bridge(chosen_id) is not None
        )
        is_remote = not bool(row.get('reachLocal')) and not is_guest_private

        if is_headless:
            return 'component', chosen_id, device_label, readiness, False, 'Headless browser targets do not support interactive browser handoff.'

        if not isinstance(readiness, dict) or readiness.get('ready') is not True:
            return 'component', chosen_id, device_label, readiness, False, 'Selected computer is not ready for interactive browser handoff.'

        method = _component_handoff_method(readiness)
        if not method:
            return 'component', chosen_id, device_label, readiness, False, 'The selected computer does not advertise interactive browser handoff.'

        # Loopback destinations are permitted ONLY on a non-remote, non-guest local computer
        # whose readiness explicitly establishes shared local network context.
        caps = readiness.get('capabilities') if isinstance(readiness.get('capabilities'), dict) else {}
        ih = caps.get('interactiveHandoff') if isinstance(caps.get('interactiveHandoff'), dict) else (
            caps.get('interactive_handoff') if isinstance(caps.get('interactive_handoff'), dict) else {}
        )
        shared_local = bool(not is_remote and not is_guest_private and (ih.get('localContext') is True or ih.get('local_context') is True))
        return 'component', chosen_id, device_label, readiness, shared_local, None

    async def _request(self, args: dict[str, Any], origin: str, caller_session_id: str | None) -> dict[str, Any]:
        purpose = str(args['purpose']).strip()
        if not purpose:
            raise AppError('Provide a non-empty purpose for the browser handoff.', 400)
        requested_mode = str(args.get('mode') or 'auto').strip().lower()
        if requested_mode not in {'auto', 'component', 'link'}:
            raise AppError('Browser handoff mode must be auto, component, or link.', 400)

        raw_rid = args.get('requestId')
        request_id = raw_rid.strip() if isinstance(raw_rid, str) and raw_rid.strip() else uuid.uuid4().hex
        if not _STRICT_REQUEST_ID_RE.fullmatch(request_id):
            raise AppError('Invalid browser handoff requestId.', 400)

        expected_return_origin = (
            validate_origin_only(args['expectedReturnOrigin'])
            if args.get('expectedReturnOrigin') is not None
            else None
        )
        explicit_device_id = args.get('deviceId')
        if explicit_device_id is not None:
            explicit_device_id = str(explicit_device_id).strip() or None
        if requested_mode == 'link' and expected_return_origin is not None:
            raise AppError('Reach-free link handoff does not observe automatic return origins; omit expectedReturnOrigin.', 400)
        if requested_mode == 'link' and explicit_device_id is not None:
            raise AppError('Reach-free link handoff does not target a linked computer; omit deviceId or use component mode.', 400)

        # Preliminary URL validation (always rejects userinfo, OAuth params, invalid schemes before probing computers).
        # Loopback allowance is verified once target locality is known.
        prelim_origin, _, prelim_loopback = validate_handoff_url(args['url'], allow_loopback=True)

        async with self.service.lock:
            sid = self._resolve_session_id(args, origin, caller_session_id)
            # Expire any stale handoffs in this session first.
            for existing_rec in list(self._records.values()):
                if existing_rec.get('sessionId') == sid and self._expire_if_needed_locked(existing_rec):
                    self.service._publish_changes(sessions={sid})

            resolved_mode, device_id, device_label, readiness, allow_loopback, unavail_reason = self._resolve_target_computer(
                sid, explicit_device_id, requested_mode, expected_return_origin,
            )

            # Enforce loopback policy against the resolved target!
            if prelim_loopback and not allow_loopback:
                if unavail_reason is None:
                    raise AppError(
                        'Loopback browser handoff destinations are rejected for link mode, remote computers, and isolated guest private computers.',
                        403,
                        code='loopback_handoff_rejected',
                    )
                # Still reject loopback even if target is unavailable (never bypass loopback policy).
                raise AppError(
                    'Loopback browser handoff destinations are rejected for this target.',
                    403,
                    code='loopback_handoff_rejected',
                )

            dest_origin, validated_url, _ = validate_handoff_url(args['url'], allow_loopback=allow_loopback)
            assert dest_origin == prelim_origin

            ihash = _intent_hash(sid, dest_origin, resolved_mode, device_id, purpose, expected_return_origin)
            existing = self._records.get(request_id)
            if existing is not None:
                if existing.get('intentHash') != ihash or existing.get('sessionId') != sid:
                    raise AppError(
                        'A different browser handoff request already used this requestId.',
                        409,
                        code='browser_handoff_request_conflict',
                    )
                out: dict[str, Any] = {'accepted': True, 'duplicate': True, 'result': _receipt(existing)}
                if existing['state'] in {'pending', 'active'}:
                    out['approvalId'] = f'{APPROVAL_PREFIX}{request_id}'
                return out

            # Truthful unavailable result for headless or unadvertised components (never opens a browser or widens access).
            now = self._now()
            if unavail_reason is not None:
                record = {
                    'requestId': request_id,
                    'sessionId': sid,
                    'intentHash': ihash,
                    'state': 'unavailable',
                    'origin': dest_origin,
                    'mode': resolved_mode,
                    'deviceId': device_id,
                    'deviceLabel': device_label,
                    'createdAt': now,
                    'endedAt': now,
                    'expiresAt': now,
                    'requestHash': None,
                }
                self._store_record(record)
                return {
                    'accepted': True,
                    'duplicate': False,
                    'result': {**_receipt(record), 'reason': unavail_reason},
                }

            # Enforce at most one active handoff per conversation (contracts/computers.v1.md).
            current_active = self.active_for_session(sid)
            if current_active is not None:
                raise AppError(
                    f'Conversation already has an active browser handoff ({current_active["requestId"]}). Complete or cancel it before starting another.',
                    409,
                    code='browser_handoff_already_active',
                )

            expires_at = now + DEFAULT_TTL_SECONDS
            record = {
                'requestId': request_id,
                'sessionId': sid,
                'intentHash': ihash,
                'state': 'pending',
                'origin': dest_origin,
                'mode': resolved_mode,
                'deviceId': device_id,
                'deviceLabel': device_label,
                'createdAt': now,
                'endedAt': None,
                'expiresAt': expires_at,
                'requestHash': None,
            }
            req_hash = _request_hash(record, purpose, expected_return_origin)
            record['requestHash'] = req_hash
            self._store_record(record)

            comp_method = _component_handoff_method(readiness) if resolved_mode == 'component' else None
            self._live[request_id] = LiveBrowserHandoff(
                request_id=request_id,
                session_id=sid,
                mode=resolved_mode,
                origin=dest_origin,
                open_url=validated_url,
                purpose=purpose,
                device_id=device_id,
                device_label=device_label,
                expected_return_origin=expected_return_origin,
                expires_at=expires_at,
                target=args.get('target') if isinstance(args.get('target'), dict) else None,
                component_method=comp_method,
            )

            card = {
                'id': f'{APPROVAL_PREFIX}{request_id}',
                'kind': 'browser-handoff',
                'requiresHuman': True,
                'tool': 'computers.handoff',
                'title': 'Continue in browser',
                'prompt': f'Continue at {dest_origin} in a top-level browser tab on {device_label}.',
                'options': ['continue', 'done', 'cancel'],
                'status': 'pending',
                'requestHash': req_hash,
                'createdAt': now,
                'expiresAt': expires_at,
                'browserHandoff': {
                    'requestId': request_id,
                    'state': 'pending',
                    'mode': resolved_mode,
                    'origin': dest_origin,
                    'deviceLabel': device_label,
                    'purpose': purpose,
                    'providedByAssistant': True,
                    'expiresAt': expires_at,
                    'expectedReturnOrigin': expected_return_origin,
                },
            }
            session = self.service._session(sid)
            session.setdefault('approvals', []).append(card)
            self.service._publish_changes(sessions={sid})
            self._schedule_timer(request_id, expires_at)

            return {
                'accepted': True,
                'duplicate': False,
                'approvalId': card['id'],
                'result': _receipt(record),
            }

    async def _continue(self, args: dict[str, Any], origin: str, command_id: str | None) -> dict[str, Any]:
        if origin != 'ui':
            raise AppError(
                'Browser handoff requires the authenticated owner UI to click Continue in browser.',
                403,
                code='owner_consent_required',
            )
        request_id = args['requestId']
        expected_hash = args['expectedRequestHash']

        async with self.service.lock:
            sid = args.get('sessionId') or self.service.state.get('selectedSessionId')
            if not sid:
                raise AppError('No session selected.', 400)
            self.service._session(sid)
            record = self._records.get(request_id)
            if record is None or record.get('sessionId') != sid:
                raise AppError('Browser handoff not found.', 404)
            if self._expire_if_needed_locked(record):
                self.service._publish_changes(sessions={sid})
                raise AppError('Browser handoff expired; request a new handoff.', 409, code='browser_handoff_expired')
            if record['state'] != 'pending':
                raise AppError(f'Browser handoff is not awaiting continuation ({record["state"]}).', 409, code='browser_handoff_not_pending')
            if expected_hash != record.get('requestHash'):
                raise AppError('Browser handoff hash does not match the current card.', 409, code='stale_request_hash')

            live = self._live.get(request_id)
            if live is None:
                self._settle_locked(record, new_state='unknown', reason='missing_live_handoff')
                self.service._publish_changes(sessions={sid})
                return {'accepted': True, 'result': _receipt(record), 'state': self.service.browser_state()}

            if live.mode == 'link':
                record['state'] = 'active'
                self._store_record(record)
                self._update_session_card(record, status='active')
                self.service._publish_changes(sessions={sid})
                return {
                    'accepted': True,
                    'result': {**_receipt(record), 'openUrl': live.open_url},
                    'state': self.service.browser_state(),
                }

            # Component mode: dispatch to Reach outside service.lock!
            comp_device = live.device_id
            comp_method = live.component_method or 'browser.handoff.start'
            comp_params = {
                'request_id': request_id,
                'url': live.open_url,
                'origin': live.origin,
                **({'expected_return_origin': live.expected_return_origin} if live.expected_return_origin else {}),
                **({'target': live.target} if live.target else {}),
            }

        # Execute component open outside lock.
        comp_error: Exception | None = None
        comp_payload: dict[str, Any] = {}
        try:
            from .computers import payload as extract_payload
            raw = await self.service.computers.call(comp_device, comp_method, comp_params)
            extracted = extract_payload(raw)
            comp_payload = extracted if isinstance(extracted, dict) else {}
        except Exception as exc:
            comp_error = exc

        async with self.service.lock:
            record = self._records.get(request_id)
            live = self._live.get(request_id)
            if record is None or record['state'] != 'pending':
                raise AppError('Browser handoff state changed while starting.', 409)
            if comp_error is not None:
                is_unavail = isinstance(comp_error, AppError) and comp_error.code in {'computer_unavailable', 'handoff_unavailable', 'disallowed_destination'}
                final_state = 'unavailable' if is_unavail else 'unknown'
                self._settle_locked(record, new_state=final_state, reason=str(comp_error)[:200])
                self.service._publish_changes(sessions={sid})
                return {'accepted': True, 'result': _receipt(record), 'state': self.service.browser_state()}

            if comp_payload.get('state') == 'unavailable' or comp_payload.get('status') == 'unavailable':
                self._settle_locked(record, new_state='unavailable', reason='component_unavailable')
                self.service._publish_changes(sessions={sid})
                return {'accepted': True, 'result': _receipt(record), 'state': self.service.browser_state()}

            if live is not None:
                hid = comp_payload.get('handoff_id') or comp_payload.get('handoffId')
                if isinstance(hid, str) and hid.strip():
                    live.component_handoff_id = hid.strip()
                htarget = comp_payload.get('target')
                if isinstance(htarget, dict):
                    live.handoff_target = htarget
                # Clear open_url from memory once dispatched to component (never replayed!).
                live.open_url = ''
            record['state'] = 'active'
            self._store_record(record)
            self._update_session_card(record, status='active')
            self.service._publish_changes(sessions={sid})
            return {'accepted': True, 'result': _receipt(record), 'state': self.service.browser_state()}

    async def _complete(self, args: dict[str, Any], origin: str, command_id: str | None) -> dict[str, Any]:
        if origin != 'ui':
            raise AppError('Only the authenticated owner UI can confirm Done on a browser handoff.', 403, code='owner_consent_required')
        request_id = args['requestId']
        expected_hash = args['expectedRequestHash']

        async with self.service.lock:
            sid = args.get('sessionId') or self.service.state.get('selectedSessionId')
            if not sid:
                raise AppError('No session selected.', 400)
            self.service._session(sid)
            record = self._records.get(request_id)
            if record is None or record.get('sessionId') != sid:
                raise AppError('Browser handoff not found.', 404)
            if self._expire_if_needed_locked(record):
                self.service._publish_changes(sessions={sid})
                raise AppError('Browser handoff expired.', 409, code='browser_handoff_expired')
            if expected_hash != record.get('requestHash'):
                raise AppError('Browser handoff hash does not match the current card.', 409, code='stale_request_hash')
            if record['state'] != 'active':
                raise AppError(f'Browser handoff must be active before marking Done ({record["state"]}).', 409, code='browser_handoff_not_active')
            self._settle_locked(record, new_state='completed', reason='owner_done')
            self.service._publish_changes(sessions={sid})
            return {'accepted': True, 'result': _receipt(record), 'state': self.service.browser_state()}

    async def _cancel(self, args: dict[str, Any], origin: str, command_id: str | None) -> dict[str, Any]:
        if origin != 'ui':
            raise AppError('Only the authenticated owner UI can cancel a browser handoff from the card.', 403, code='owner_consent_required')
        request_id = args['requestId']
        expected_hash = args['expectedRequestHash']

        comp_notify: tuple[str, str] | None = None
        async with self.service.lock:
            sid = args.get('sessionId') or self.service.state.get('selectedSessionId')
            if not sid:
                raise AppError('No session selected.', 400)
            self.service._session(sid)
            record = self._records.get(request_id)
            if record is None or record.get('sessionId') != sid:
                raise AppError('Browser handoff not found.', 404)
            if expected_hash != record.get('requestHash'):
                raise AppError('Browser handoff hash does not match the current card.', 409, code='stale_request_hash')
            if record['state'] in TERMINAL_STATES:
                return {'accepted': True, 'result': _receipt(record), 'state': self.service.browser_state()}
            live = self._live.get(request_id)
            if live is not None and live.mode == 'component' and live.device_id and record['state'] == 'active':
                comp_notify = (live.device_id, live.component_handoff_id or request_id)
            self._settle_locked(record, new_state='cancelled', reason='owner_cancelled')
            self.service._publish_changes(sessions={sid})
            out = {'accepted': True, 'result': _receipt(record), 'state': self.service.browser_state()}

        if comp_notify is not None:
            try:
                await self.service.computers.call(
                    comp_notify[0],
                    'browser.handoff.cancel',
                    {'request_id': request_id, 'handoff_id': comp_notify[1], 'preserve_existing_tabs': True},
                )
            except Exception:
                pass
        return out

    async def _status(self, args: dict[str, Any], origin: str, caller_session_id: str | None) -> dict[str, Any]:
        request_id = args['requestId']
        poll_info: tuple[str, str, str | None] | None = None
        async with self.service.lock:
            sid = self._resolve_session_id(args, origin, caller_session_id)
            record = self._records.get(request_id)
            if record is None or record.get('sessionId') != sid:
                raise AppError('Browser handoff not found.', 404)
            if self._expire_if_needed_locked(record):
                self.service._publish_changes(sessions={sid})
            live = self._live.get(request_id)
            if record['state'] == 'active' and live is not None and live.mode == 'component' and live.device_id:
                poll_info = (live.device_id, live.component_handoff_id or request_id, live.expected_return_origin)
            else:
                return {'accepted': True, 'result': _receipt(record)}

        # Poll component's public handoff status outside lock (for request-bound auto-return or tab-close detection).
        poll_err: Exception | None = None
        poll_data: dict[str, Any] = {}
        try:
            from .computers import payload as extract_payload
            raw = await self.service.computers.call(
                poll_info[0],
                'browser.handoff.status',
                {'request_id': request_id, 'handoff_id': poll_info[1]},
            )
            extracted = extract_payload(raw)
            poll_data = extracted if isinstance(extracted, dict) else {}
        except Exception as exc:
            poll_err = exc

        async with self.service.lock:
            record = self._records.get(request_id)
            if record is None:
                raise AppError('Browser handoff not found.', 404)
            if record['state'] == 'active':
                if poll_err is not None:
                    self._settle_locked(record, new_state='unknown', reason='component_transport_lost')
                    self.service._publish_changes(sessions={record['sessionId']})
                else:
                    comp_state = str(poll_data.get('state') or poll_data.get('status') or '').strip().lower()
                    if comp_state == 'completed':
                        expected_ret = poll_info[2]
                        obs_origin = poll_data.get('return_origin') or poll_data.get('returnOrigin')
                        if expected_ret is not None:
                            try:
                                norm_obs = validate_origin_only(obs_origin) if isinstance(obs_origin, str) else None
                            except AppError:
                                norm_obs = None
                            if norm_obs == expected_ret:
                                self._settle_locked(record, new_state='completed', reason='return_origin_matched')
                                self.service._publish_changes(sessions={record['sessionId']})
                            else:
                                # Disallowed or unexpected return origin stops automatic continuation!
                                self._settle_locked(record, new_state='unknown', reason='unexpected_return_origin')
                                self.service._publish_changes(sessions={record['sessionId']})
                        else:
                            self._settle_locked(record, new_state='completed', reason='component_completed')
                            self.service._publish_changes(sessions={record['sessionId']})
                    elif comp_state in {'cancelled', 'closed', 'tab_closed'}:
                        self._settle_locked(record, new_state='cancelled', reason='handoff_tab_closed')
                        self.service._publish_changes(sessions={record['sessionId']})
                    elif comp_state in {'expired', 'unavailable', 'unknown'}:
                        self._settle_locked(record, new_state=comp_state, reason=f'component_{comp_state}')
                        self.service._publish_changes(sessions={record['sessionId']})
            return {'accepted': True, 'result': _receipt(record)}
