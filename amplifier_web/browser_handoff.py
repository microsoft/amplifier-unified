"""Interactive browser handoff coordinator (U-3).

Implements the interactive browser handoff section of ``contracts/computers.v1.md``:
- Single execution owner & capability discovery: component-backed handoffs require
  an interactive computer whose public interface advertises interactive handoff;
  headless targets and unadvertised components return truthful ``unavailable``.
  Reach-free link-card mode presents the same trusted origin-disclosing chat card
  with explicit **Continue in browser**, **Done**, and **Cancel** controls when no
  linked interactive computer is selected for the conversation.
- At most one active (``pending``, ``starting``, or ``active``) handoff per conversation.
- Trusted presentation & destination policy: host-derived canonical punycode origin,
  target computer display name, assistant-labeled purpose; rejects userinfo,
  non-canonical IPv4/percent-encoded hosts, non-http(s), model-visible OAuth/secret
  parameters (including SAML, JWT, semicolon-delimited, and fragment sub-queries),
  host-loopback callbacks, and disallowed loopback targets.
- Credential & observation confidentiality: validated open URLs live strictly in
  memory (never in SQLite durable receipts, card payloads, transcripts, or logs);
  observation, targets listing, screenshots, and automated input on the conversation
  are blocked until terminal state.
- Finite, interruptible, non-replaying lifecycle with atomic ``starting`` fence before
  component dispatch, bounded start timeout, request-bound return-origin auto-completion,
  and explicit terminal states (``completed``, ``cancelled``, ``expired``, ``unavailable``,
  ``unknown``). Host restart reconciles ``starting``/``active`` -> ``unknown`` and
  ``pending`` -> ``expired`` without ever reopening or replaying a handoff.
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
from urllib.parse import parse_qsl, unquote, urlsplit

from .errors import AppError

BROWSER_HANDOFF_RECORD_KIND = 'browser_handoff'
APPROVAL_PREFIX = 'browser-handoff:'
DEFAULT_TTL_SECONDS = 10 * 60
COMPONENT_CALL_TIMEOUT_SECONDS = 30.0
IN_FLIGHT_STATES = frozenset({'pending', 'starting', 'active'})
TERMINAL_STATES = frozenset({'completed', 'cancelled', 'expired', 'unavailable', 'unknown'})

_STRICT_REQUEST_ID_RE = re.compile(r'^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$')
_NUMERIC_OR_HEX_LABEL_RE = re.compile(r'^(?:0[xX][0-9a-fA-F]+|[0-9]+)$')
_VALID_DNS_LABEL_RE = re.compile(r'^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$')

_SENSITIVE_PARAM_NAMES = frozenset({
    'code',
    'state',
    'code_challenge',
    'code_challenge_method',
    'code_verifier',
    'token',
    'oauth_token',
    'access_token',
    'id_token',
    'refresh_token',
    'session_id',
    'session_state',
    'session_token',
    'client_secret',
    'client_assertion',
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
    'samlrequest',
    'samlresponse',
    'relaystate',
    'jwt',
    'user_code',
    'csrf',
    'xsrf',
})

_REDIRECT_PARAM_NAMES = frozenset({
    'redirect_uri',
    'redirect_url',
    'redirecturi',
    'redirect',
    'callback',
    'callback_url',
    'callbackurl',
    'return_to',
    'returnto',
    'return_url',
    'returnurl',
    'post_logout_redirect_uri',
    'next',
    'continue',
    'continue_url',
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


def _safe_urlsplit(raw: str):
    try:
        return urlsplit(raw)
    except ValueError as exc:
        raise AppError('Browser handoff URL is malformed.', 400, code='invalid_handoff_url') from exc


def _punycode_host(hostname: str) -> str:
    """Validate and canonicalize a hostname to ASCII punycode or canonical IPv4/IPv6 literal.

    Rejects percent-encoded hosts (e.g. ``exa%6dple.com``) and non-canonical numeric/octal/hex
    IPv4 encodings (e.g. ``2130706433``, ``127.1``, ``0x7f.0.0.1``, ``0177.0.0.1``, ``0``) that
    browsers normalize to loopback.
    """
    raw = hostname.strip()
    if not raw or '%' in raw:
        raise AppError('Browser handoff destination hostname is invalid.', 400, code='invalid_handoff_url')
    # Strip single trailing dot for DNS names only.
    cleaned = raw[:-1] if raw.endswith('.') and ':' not in raw else raw
    if not cleaned or any(c.isspace() or c in '/\\@?#%' for c in cleaned):
        raise AppError('Browser handoff destination hostname is invalid.', 400, code='invalid_handoff_url')

    # IPv6 literal
    if ':' in cleaned:
        try:
            ip = ipaddress.IPv6Address(cleaned)
            return str(ip)
        except ValueError as exc:
            raise AppError('Browser handoff IPv6 hostname is invalid.', 400, code='invalid_handoff_url') from exc

    # Canonical dotted-quad IPv4 literal check
    try:
        ip4 = ipaddress.IPv4Address(cleaned)
        # Reject leading zeros or non-canonical forms where str(ip4) != cleaned
        if str(ip4) != cleaned:
            raise AppError('Non-canonical IPv4 addresses are rejected.', 400, code='invalid_handoff_url')
        return str(ip4)
    except ValueError:
        pass

    # Encode IDN to ASCII punycode
    try:
        ascii_host = cleaned.encode('idna').decode('ascii').lower()
    except UnicodeError as exc:
        raise AppError('Browser handoff hostname could not be encoded as valid ASCII/punycode.', 400, code='invalid_handoff_url') from exc

    labels = ascii_host.split('.')
    if not labels or any(not lbl for lbl in labels):
        raise AppError('Browser handoff destination hostname is invalid.', 400, code='invalid_handoff_url')

    # Reject non-canonical IPv4 encodings (e.g. 2130706433, 127.1, 0x7f.0.0.1, 0177.0.0.1, 0)
    # where all labels are numeric/hex/octal OR the final TLD label is all-numeric/hex!
    if all(_NUMERIC_OR_HEX_LABEL_RE.fullmatch(lbl) for lbl in labels) or _NUMERIC_OR_HEX_LABEL_RE.fullmatch(labels[-1]):
        raise AppError(
            'Non-canonical numeric or hex IPv4 hostnames are rejected.',
            400,
            code='loopback_handoff_rejected',
        )

    if any(not _VALID_DNS_LABEL_RE.fullmatch(lbl) for lbl in labels):
        raise AppError('Browser handoff destination hostname contains invalid characters.', 400, code='invalid_handoff_url')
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


def _callback_targets_loopback(raw_value: str) -> bool:
    """True if a redirect/callback parameter value points to loopback (including schemeless or non-canonical IPv4)."""
    decoded = unquote(raw_value.strip())
    if not decoded:
        return False
    candidate = decoded if '://' in decoded else f'http://{decoded}'
    try:
        cb = urlsplit(candidate)
    except ValueError:
        return True  # fail closed on malformed callback
    if not cb.hostname:
        return False
    try:
        host = _punycode_host(cb.hostname)
    except AppError:
        # Non-canonical IPv4 (e.g. 127.1, 2130706433, 0x7f.0.0.1) in a callback -> treat as unsafe/loopback!
        return True
    return is_loopback_host(host)


def _iter_param_pairs(raw_part: str) -> list[tuple[str, str]]:
    """Extract key/value pairs from query or fragment, supporting '&', ';', and fragment sub-queries (#/cb?state=...)."""
    chunks: list[str] = [raw_part]
    if '?' in raw_part:
        chunks.append(raw_part.split('?', 1)[1])
    pairs: list[tuple[str, str]] = []
    for chunk in chunks:
        for segment in chunk.split(';'):
            if segment:
                pairs.extend(parse_qsl(segment, keep_blank_values=True))
    return pairs


def validate_origin_only(raw_origin: str) -> str:
    """Validate an origin-only string (e.g. expectedReturnOrigin) and return canonical punycode origin."""
    if not isinstance(raw_origin, str) or not raw_origin.strip():
        raise AppError('Expected return origin must be a non-empty origin URL.', 400, code='invalid_handoff_url')
    parsed = _safe_urlsplit(raw_origin.strip())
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
    """Validate a handoff destination URL and return ``(canonical_punycode_origin, validated_url, is_loopback)``."""
    if not isinstance(raw_url, str) or not raw_url.strip():
        raise AppError('Browser handoff requires a destination URL.', 400, code='invalid_handoff_url')
    cleaned = raw_url.strip()
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in cleaned):
        raise AppError('Browser handoff URL contains invalid control characters.', 400, code='invalid_handoff_url')
    parsed = _safe_urlsplit(cleaned)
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

    for raw_part in (parsed.query, parsed.fragment):
        if not raw_part:
            continue
        for key, value in _iter_param_pairs(raw_part):
            lower_key = key.strip().lower()
            if lower_key in _SENSITIVE_PARAM_NAMES:
                raise AppError(
                    f'Interactive browser handoff rejects model-visible authentication parameter "{key}". '
                    'Authentication owners must construct and consume OAuth state/PKCE/tokens outside the handoff URL.',
                    400,
                    code='sensitive_handoff_url_rejected',
                )
            if lower_key in _REDIRECT_PARAM_NAMES and value and _callback_targets_loopback(value):
                raise AppError(
                    'Interactive browser handoff rejects host-loopback or non-canonical callback parameters.',
                    400,
                    code='sensitive_handoff_url_rejected',
                )

    origin = _format_origin(scheme, host, port)
    path = parsed.path or '/'
    rebuilt = f'{origin}{path}'
    if parsed.query:
        rebuilt = f'{rebuilt}?{parsed.query}'
    if parsed.fragment:
        rebuilt = f'{rebuilt}#{parsed.fragment}'
    return origin, rebuilt, loopback


def _receipt(record: dict[str, Any]) -> dict[str, Any]:
    """Strict non-sensitive browser handoff receipt — NEVER includes path, query, fragment, or raw URL."""
    public_state = 'pending' if record['state'] == 'starting' else record['state']
    out: dict[str, Any] = {
        'requestId': record['requestId'],
        'state': public_state,
        'origin': record['origin'],
        'mode': record['mode'],
        'deviceLabel': record['deviceLabel'],
        'createdAt': record['createdAt'],
        'endedAt': record.get('endedAt'),
    }
    if record.get('deviceId'):
        out['deviceId'] = record['deviceId']
    return out


def _settled_card_status(state: str) -> str:
    """Map terminal handoff state onto update_blockers.py's canonical settled approval statuses."""
    return {
        'completed': 'allow',
        'cancelled': 'deny',
        'expired': 'expired',
        'unavailable': 'retired',
        'unknown': 'retired',
    }.get(state, 'retired')


def _intent_hash(
    session_id: str,
    validated_url: str,
    mode: str,
    device_id: str | None,
    purpose: str,
    expected_return_origin: str | None,
    target: dict[str, Any] | None,
) -> str:
    url_digest = hashlib.sha256(validated_url.encode('utf-8')).hexdigest()
    payload = json.dumps(
        {
            'sessionId': session_id,
            'urlDigest': url_digest,
            'mode': mode,
            'deviceId': device_id,
            'purpose': purpose,
            'expectedReturnOrigin': expected_return_origin,
            'target': target,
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
        names = {(m.get('name') if isinstance(m, dict) else m) for m in methods if isinstance(m, (str, dict))}
        for candidate in ('browser.handoff.start', 'browser.handoff'):
            if candidate in names:
                return candidate
    return None


@dataclass
class LiveBrowserHandoff:
    """Strictly in-memory state for a pending/starting/active browser handoff (never persisted to SQLite)."""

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
    cancel_requested_while_starting: bool = False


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

    async def _notify_component_end(self, device_id: str, method: str, request_id: str, handoff_id: str) -> None:
        try:
            await asyncio.wait_for(
                self.service.computers.call(
                    device_id,
                    method,
                    {'request_id': request_id, 'handoff_id': handoff_id, 'preserve_existing_tabs': True},
                ),
                timeout=10.0,
            )
        except Exception:
            pass

    async def _expire_from_timer(self, request_id: str) -> None:
        self._timers.pop(request_id, None)
        notify: tuple[str, str, str] | None = None
        async with self.service.lock:
            record = self._records.get(request_id)
            if record is not None and record['state'] in IN_FLIGHT_STATES:
                live = self._live.get(request_id)
                if record['state'] == 'starting':
                    if live is not None:
                        live.cancel_requested_while_starting = True
                    # Navigation was already dispatched -> uncertain outcome on expiry!
                    self._settle_locked(record, new_state='unknown', reason='expired_while_starting')
                else:
                    if live is not None and live.mode == 'component' and live.device_id and record['state'] == 'active':
                        notify = (live.device_id, request_id, live.component_handoff_id or request_id)
                    self._settle_locked(record, new_state='expired', reason='expired')
                self.service._publish_changes(sessions={record['sessionId']})
        if notify is not None:
            await self._notify_component_end(notify[0], 'browser.handoff.cancel', notify[1], notify[2])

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
        """Reconcile any in-flight handoffs across host restart: starting/active -> unknown, pending -> expired."""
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
            if state in IN_FLIGHT_STATES:
                new_state = 'unknown' if state in {'starting', 'active'} else 'expired'
                record['state'] = new_state
                record['endedAt'] = now
                self._store_record(record)
                self._update_session_card(record, status=_settled_card_status(new_state), outcome=new_state, reason='host_restarted')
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
                    approval['browserHandoff']['state'] = 'pending' if record['state'] == 'starting' else record['state']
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
            self._update_session_card(
                record,
                status=_settled_card_status(new_state),
                outcome=new_state,
                reason=reason,
            )

    def _expire_if_needed_locked(self, record: dict[str, Any]) -> bool:
        if record['state'] in IN_FLIGHT_STATES and self._now() >= record['expiresAt']:
            rid = record['requestId']
            live = self._live.get(rid)
            notify: tuple[str, str, str] | None = None
            if record['state'] == 'starting':
                if live is not None:
                    live.cancel_requested_while_starting = True
                self._settle_locked(record, new_state='unknown', reason='expired_while_starting')
            else:
                if live is not None and live.mode == 'component' and live.device_id and record['state'] == 'active':
                    notify = (live.device_id, rid, live.component_handoff_id or rid)
                self._settle_locked(record, new_state='expired', reason='expired')
            if notify is not None:
                try:
                    asyncio.get_running_loop().create_task(
                        self._notify_component_end(notify[0], 'browser.handoff.cancel', notify[1], notify[2])
                    )
                except RuntimeError:
                    pass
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

    def is_observation_blocked(self, session_id: str | None, device_id: str | None = None) -> bool:
        """True while a pending, starting, or active handoff blocks observation/targets/input on this conversation+device."""
        if not session_id:
            return False
        now = self._now()
        for live in list(self._live.values()):
            if live.session_id != session_id:
                continue
            record = self._records.get(live.request_id)
            if record is None or record['state'] not in IN_FLIGHT_STATES or now >= live.expires_at:
                continue
            # Fail closed across the entire target device (covering browser tabs, desktop screenshots,
            # and targets listings so no decoy target ID or desktop capture can observe sign-in!).
            if live.mode == 'component' and device_id and live.device_id and live.device_id != device_id:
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
            if rec['state'] in IN_FLIGHT_STATES and self._now() < rec['expiresAt']:
                return rec
        return None

    async def cancel_for_interrupt(self, session_id: str) -> list[dict[str, Any]]:
        """Cancel pending/active (or settle starting -> unknown) handoffs on owner/stop Interrupt without closing pre-existing tabs."""
        to_notify: list[tuple[str, str, str]] = []
        settled: list[dict[str, Any]] = []
        async with self.service.lock:
            for record in list(self._records.values()):
                if record.get('sessionId') != session_id:
                    continue
                if record['state'] in IN_FLIGHT_STATES:
                    live = self._live.get(record['requestId'])
                    was_starting = record['state'] == 'starting'
                    if was_starting:
                        if live is not None:
                            live.cancel_requested_while_starting = True
                        # Navigation already dispatched -> outcome is unknown (contracts/computers.v1.md)!
                        self._settle_locked(record, new_state='unknown', reason='interrupted_while_starting')
                    else:
                        if live is not None and live.mode == 'component' and live.device_id and record['state'] == 'active':
                            to_notify.append((live.device_id, live.request_id, live.component_handoff_id or live.request_id))
                        self._settle_locked(record, new_state='cancelled', reason='interrupted')
                    settled.append(_receipt(record))
            if settled:
                self.service._publish_changes(sessions={session_id})

        for device_id, rid, comp_id in to_notify:
            await self._notify_component_end(device_id, 'browser.handoff.cancel', rid, comp_id)
        return settled

    def end_for_session(self, session_id: str) -> int:
        """Terminate any pending/starting/active handoffs belonging to a deleted chat (under service.lock)."""
        ended = 0
        to_notify: list[tuple[str, str, str]] = []
        for record in list(self._records.values()):
            if record.get('sessionId') != session_id:
                continue
            if record['state'] in IN_FLIGHT_STATES:
                live = self._live.get(record['requestId'])
                if record['state'] == 'starting':
                    if live is not None:
                        live.cancel_requested_while_starting = True
                    self._settle_locked(record, new_state='unknown', reason='session_deleted')
                else:
                    if live is not None and live.mode == 'component' and live.device_id and record['state'] == 'active':
                        to_notify.append((live.device_id, live.request_id, live.component_handoff_id or live.request_id))
                    self._settle_locked(record, new_state='cancelled', reason='session_deleted')
                ended += 1
        for device_id, rid, comp_id in to_notify:
            try:
                asyncio.get_running_loop().create_task(
                    self._notify_component_end(device_id, 'browser.handoff.cancel', rid, comp_id)
                )
            except RuntimeError:
                pass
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

    def _select_candidate_device(
        self,
        sid: str,
        explicit_device_id: str | None,
        mode: str,
        expected_return_origin: str | None,
        origin: str,
    ) -> tuple[str, str | None, str, str | None]:
        """Resolve candidate mode & deviceId using canonical computer_resolution.

        Returns ``(resolved_mode, device_id, device_label, unavailable_reason)``.
        Enforces contracts/computers.v1.md:163-167 link-card eligibility strictly:
        - Explicit ``deviceId``, saved conversation selection, or invalidated client default never silently falls back to link mode.
        - Link mode is eligible when no linked/selected computer is available for the originating browser and no return observation is needed.
        """
        computers = self.service.computers
        rows = computers.rows()
        from .computer_resolution import explicit_saved_selection, origin_context, resolve_client_default, resolve_computer

        saved_sel = explicit_saved_selection(computers, sid, rows)
        ctx = origin_context(computers.service, sid, origin)
        client_default_id, invalidated_default = (
            resolve_client_default(computers, ctx['clientId'], rows) if ctx.get('clientId') else (None, False)
        )

        if mode == 'link':
            # Link card is for browsers without a linked/selected computer needing subsequent control.
            if saved_sel or client_default_id:
                raise AppError(
                    'A computer is already selected or associated with this browser; use component or auto mode for computer-backed handoffs.',
                    409,
                    code='link_mode_ineligible',
                )
            return 'link', None, 'Your browser', None

        if explicit_device_id:
            row = next((r for r in rows if r.get('id') == explicit_device_id), None)
            if row is None:
                return 'component', None, 'Unavailable computer', 'Selected computer is not available.'
            return 'component', explicit_device_id, str(row.get('name') or row.get('label') or 'Computer'), None

        # Canonical default computer resolution (preserves originating-client locality & defaults!)
        try:
            chosen_id, _ = resolve_computer(computers, sid, {}, origin=origin)
        except AppError as exc:
            # Never silently fall back to link mode if a saved selection or browser default was invalidated/disconnected!
            if saved_sel or invalidated_default or mode == 'component' or expected_return_origin is not None:
                return 'component', None, 'Unavailable computer', str(exc) or 'No ready interactive computer is available.'
            # Genuine no-computer case in auto mode -> eligible for Reach-free link-card baseline!
            has_any_ready = any(
                isinstance(computers.readiness.get(r.get('id')), dict) and computers.readiness[r['id']].get('ready') is True
                for r in rows
            )
            if not rows or not has_any_ready or ctx.get('kind') in {'remote', 'unknown', 'detached', 'unassociated'}:
                return 'link', None, 'Your browser', None
            return 'component', None, 'Unavailable computer', str(exc) or 'Select a computer before requesting browser handoff.'

        row = next((r for r in rows if r.get('id') == chosen_id), None)
        if row is None:
            return 'component', None, 'Unavailable computer', 'Selected computer is not available.'
        return 'component', chosen_id, str(row.get('name') or row.get('label') or 'Computer'), None

    def _evaluate_component_readiness(
        self,
        device_id: str,
        readiness: dict[str, Any] | None,
    ) -> tuple[str | None, bool, str | None]:
        """Evaluate headless/capability/loopback rules for a resolved computer.

        Returns ``(component_method, allow_loopback, unavailable_reason)``.
        """
        computers = self.service.computers
        row = next((r for r in computers.rows() if r.get('id') == device_id), None)
        if row is None:
            return None, False, 'Selected computer is not available.'
        is_headless = bool(
            row.get('managedBrowserOnly')
            or row.get('headless')
            or (isinstance(readiness, dict) and readiness.get('headless') is True)
            or (isinstance(readiness, dict) and isinstance(readiness.get('device'), dict) and readiness['device'].get('headless') is True)
        )
        if is_headless:
            return None, False, 'Headless browser targets do not support interactive browser handoff.'
        if not isinstance(readiness, dict) or readiness.get('ready') is not True:
            return None, False, 'Selected computer is not ready for interactive browser handoff.'
        method = _component_handoff_method(readiness)
        if not method:
            return None, False, 'The selected computer does not advertise interactive browser handoff.'
        is_guest_private = bool(
            row.get('sandboxGuest')
            or row.get('privateComputer')
            or computers.guest_bridge(device_id) is not None
        )
        is_remote = not bool(row.get('reachLocal')) and not is_guest_private
        caps = readiness.get('capabilities') if isinstance(readiness.get('capabilities'), dict) else {}
        ih = caps.get('interactiveHandoff') if isinstance(caps.get('interactiveHandoff'), dict) else (
            caps.get('interactive_handoff') if isinstance(caps.get('interactive_handoff'), dict) else {}
        )
        shared_local = bool(not is_remote and not is_guest_private and (ih.get('localContext') is True or ih.get('local_context') is True))
        return method, shared_local, None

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

        # Preliminary URL validation (always rejects userinfo, non-canonical IPv4, OAuth params before touching computers).
        prelim_origin, _, prelim_loopback = validate_handoff_url(args['url'], allow_loopback=True)
        req_target = args.get('target') if isinstance(args.get('target'), dict) else None

        # Step 1: Resolve candidate device under lock.
        probe_device_id: str | None = None
        async with self.service.lock:
            sid = self._resolve_session_id(args, origin, caller_session_id)
            resolved_mode, device_id, device_label, unavail_reason = self._select_candidate_device(
                sid, explicit_device_id, requested_mode, expected_return_origin, origin,
            )
            if resolved_mode == 'component' and device_id and unavail_reason is None:
                if self.service.computers.readiness.get(device_id) is None:
                    probe_device_id = device_id

        # Step 2: If readiness cache is cold (e.g., after restart), probe passively outside service.lock!
        if probe_device_id is not None:
            try:
                await self.service.computers.probe_readiness(probe_device_id, passive=True)
            except Exception:
                pass

        # Step 3: Finalize validation, fences, durable receipt, and card under service.lock.
        async with self.service.lock:
            sid = self._resolve_session_id(args, origin, caller_session_id)
            for existing_rec in list(self._records.values()):
                if existing_rec.get('sessionId') == sid and self._expire_if_needed_locked(existing_rec):
                    self.service._publish_changes(sessions={sid})

            resolved_mode, device_id, device_label, unavail_reason = self._select_candidate_device(
                sid, explicit_device_id, requested_mode, expected_return_origin, origin,
            )
            comp_method: str | None = None
            allow_loopback = False
            if resolved_mode == 'component' and device_id and unavail_reason is None:
                readiness = self.service.computers.readiness.get(device_id)
                comp_method, allow_loopback, unavail_reason = self._evaluate_component_readiness(device_id, readiness)

            if prelim_loopback and not allow_loopback:
                raise AppError(
                    'Loopback browser handoff destinations are rejected for link mode, remote computers, and isolated guest private computers.',
                    403,
                    code='loopback_handoff_rejected',
                )

            dest_origin, validated_url, _ = validate_handoff_url(args['url'], allow_loopback=allow_loopback)
            assert dest_origin == prelim_origin

            ihash = _intent_hash(sid, validated_url, resolved_mode, device_id, purpose, expected_return_origin, req_target)
            existing = self._records.get(request_id)
            if existing is not None:
                if existing.get('intentHash') != ihash or existing.get('sessionId') != sid:
                    raise AppError(
                        'A different browser handoff request already used this requestId.',
                        409,
                        code='browser_handoff_request_conflict',
                    )
                out: dict[str, Any] = {'accepted': True, 'duplicate': True, 'result': _receipt(existing)}
                if existing['state'] in IN_FLIGHT_STATES:
                    out['approvalId'] = f'{APPROVAL_PREFIX}{request_id}'
                return out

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
                target=req_target,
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
                open_url = live.open_url
                live.open_url = ''
                record['state'] = 'active'
                self._store_record(record)
                self._update_session_card(record, status='active')
                self.service._publish_changes(sessions={sid})
                return {
                    'accepted': True,
                    'result': {**_receipt(record), 'openUrl': open_url},
                    'state': self.service.browser_state(),
                }

            # Component mode: commit durable 'starting' state BEFORE releasing service.lock!
            # Prevents concurrent duplicate dispatch and ensures host restart reconciles -> 'unknown'.
            record['state'] = 'starting'
            self._store_record(record)
            comp_device = live.device_id
            comp_method = live.component_method or 'browser.handoff.start'
            comp_params = {
                'request_id': request_id,
                'url': live.open_url,
                'origin': live.origin,
                **({'expected_return_origin': live.expected_return_origin} if live.expected_return_origin else {}),
                **({'target': live.target} if live.target else {}),
            }
            live.open_url = ''  # clear open_url immediately on dispatch (never replayed)

        # Execute bounded component open outside lock.
        comp_error: Exception | None = None
        comp_timed_out = False
        comp_payload: dict[str, Any] = {}
        try:
            from .computers import payload as extract_payload
            raw = await asyncio.wait_for(
                self.service.computers.call(comp_device, comp_method, comp_params),
                timeout=COMPONENT_CALL_TIMEOUT_SECONDS,
            )
            extracted = extract_payload(raw)
            comp_payload = extracted if isinstance(extracted, dict) else {}
        except (TimeoutError, asyncio.TimeoutError) as exc:
            comp_error = exc
            comp_timed_out = True
        except Exception as exc:
            comp_error = exc

        late_cancel_hid: str | None = None
        async with self.service.lock:
            record = self._records.get(request_id)
            live = self._live.get(request_id)
            returned_hid = (
                comp_payload.get('handoff_id') or comp_payload.get('handoffId')
                if isinstance(comp_payload, dict) else None
            )
            cancel_hid = returned_hid.strip() if isinstance(returned_hid, str) and returned_hid.strip() else request_id

            # If cancelled, interrupted, expired, or deleted while starting, settle as unknown and cancel on component!
            if record is None or record['state'] != 'starting' or (live is not None and live.cancel_requested_while_starting):
                if comp_error is None and comp_device:
                    late_cancel_hid = cancel_hid
                if record is not None and record['state'] not in TERMINAL_STATES:
                    self._settle_locked(record, new_state='unknown', reason='cancelled_while_starting')
                    self.service._publish_changes(sessions={sid})
                out_rec = _receipt(record) if record is not None else {'requestId': request_id, 'state': 'unknown'}
                result_out = {'accepted': True, 'result': out_rec, 'state': self.service.browser_state()}
            elif comp_error is not None:
                is_unavail = (
                    not comp_timed_out
                    and isinstance(comp_error, AppError)
                    and comp_error.code in {'computer_unavailable', 'handoff_unavailable', 'disallowed_destination'}
                )
                final_state = 'unavailable' if is_unavail else 'unknown'
                reason_code = (
                    'component_timeout' if comp_timed_out
                    else ('component_unavailable' if is_unavail else 'component_dispatch_failed')
                )
                self._settle_locked(record, new_state=final_state, reason=reason_code)
                self.service._publish_changes(sessions={sid})
                if comp_timed_out and comp_device:
                    late_cancel_hid = request_id
                result_out = {'accepted': True, 'result': _receipt(record), 'state': self.service.browser_state()}
            elif comp_payload.get('state') == 'unavailable' or comp_payload.get('status') == 'unavailable':
                self._settle_locked(record, new_state='unavailable', reason='component_unavailable')
                self.service._publish_changes(sessions={sid})
                result_out = {'accepted': True, 'result': _receipt(record), 'state': self.service.browser_state()}
            else:
                if live is not None:
                    live.component_handoff_id = cancel_hid
                    htarget = comp_payload.get('target')
                    if isinstance(htarget, dict):
                        live.handoff_target = htarget
                record['state'] = 'active'
                self._store_record(record)
                self._update_session_card(record, status='active')
                self.service._publish_changes(sessions={sid})
                result_out = {'accepted': True, 'result': _receipt(record), 'state': self.service.browser_state()}

        if late_cancel_hid is not None and comp_device:
            await self._notify_component_end(comp_device, 'browser.handoff.cancel', request_id, late_cancel_hid)
        return result_out

    async def _complete(self, args: dict[str, Any], origin: str, command_id: str | None) -> dict[str, Any]:
        if origin != 'ui':
            raise AppError('Only the authenticated owner UI can confirm Done on a browser handoff.', 403, code='owner_consent_required')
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
            if self._expire_if_needed_locked(record):
                self.service._publish_changes(sessions={sid})
                raise AppError('Browser handoff expired.', 409, code='browser_handoff_expired')
            if expected_hash != record.get('requestHash'):
                raise AppError('Browser handoff hash does not match the current card.', 409, code='stale_request_hash')
            if record['state'] != 'active':
                raise AppError(f'Browser handoff must be active before marking Done ({record["state"]}).', 409, code='browser_handoff_not_active')
            live = self._live.get(request_id)
            if live is not None and live.mode == 'component' and live.device_id:
                comp_notify = (live.device_id, live.component_handoff_id or request_id)
            self._settle_locked(record, new_state='completed', reason='owner_done')
            self.service._publish_changes(sessions={sid})
            out = {'accepted': True, 'result': _receipt(record), 'state': self.service.browser_state()}

        if comp_notify is not None:
            await self._notify_component_end(comp_notify[0], 'browser.handoff.complete', request_id, comp_notify[1])
        return out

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
                self._update_session_card(record, status=_settled_card_status(record['state']), outcome=record['state'])
                self.service._publish_changes(sessions={sid})
                return {'accepted': True, 'result': _receipt(record), 'state': self.service.browser_state()}
            live = self._live.get(request_id)
            if record['state'] == 'starting':
                if live is not None:
                    live.cancel_requested_while_starting = True
                # Dispatched navigation cannot be guaranteed not to have occurred -> unknown!
                self._settle_locked(record, new_state='unknown', reason='owner_cancelled_while_starting')
            else:
                if live is not None and live.mode == 'component' and live.device_id and record['state'] == 'active':
                    comp_notify = (live.device_id, live.component_handoff_id or request_id)
                self._settle_locked(record, new_state='cancelled', reason='owner_cancelled')
            self.service._publish_changes(sessions={sid})
            out = {'accepted': True, 'result': _receipt(record), 'state': self.service.browser_state()}

        if comp_notify is not None:
            await self._notify_component_end(comp_notify[0], 'browser.handoff.cancel', request_id, comp_notify[1])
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

        poll_err: Exception | None = None
        poll_data: dict[str, Any] = {}
        try:
            from .computers import payload as extract_payload
            raw = await asyncio.wait_for(
                self.service.computers.call(
                    poll_info[0],
                    'browser.handoff.status',
                    {'request_id': request_id, 'handoff_id': poll_info[1]},
                ),
                timeout=COMPONENT_CALL_TIMEOUT_SECONDS,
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
                    # Verify request-bound component response identity before accepting any state transition:
                    # require at least one recognized identifier AND agreement from EVERY supplied identifier!
                    has_rid = 'request_id' in poll_data or 'requestId' in poll_data
                    has_hid = 'handoff_id' in poll_data or 'handoffId' in poll_data
                    resp_rid = poll_data.get('request_id') if 'request_id' in poll_data else poll_data.get('requestId')
                    resp_hid = poll_data.get('handoff_id') if 'handoff_id' in poll_data else poll_data.get('handoffId')
                    rid_ok = isinstance(resp_rid, str) and resp_rid.strip() == request_id
                    hid_ok = isinstance(resp_hid, str) and resp_hid.strip() == poll_info[1]
                    if (not has_rid and not has_hid) or (has_rid and not rid_ok) or (has_hid and not hid_ok):
                        return {'accepted': True, 'result': _receipt(record)}
                    comp_state = str(poll_data.get('state') or poll_data.get('status') or '').strip().lower()
                    if comp_state == 'completed':
                        expected_ret = poll_info[2]
                        obs_origin = poll_data.get('return_origin') or poll_data.get('returnOrigin')
                        # Per contracts/computers.v1.md:206-207: automatic completion requires a
                        # component-validated, request-bound return destination; without one, require human Done.
                        if expected_ret is not None:
                            try:
                                norm_obs = validate_origin_only(obs_origin) if isinstance(obs_origin, str) else None
                            except AppError:
                                norm_obs = None
                            if norm_obs == expected_ret:
                                self._settle_locked(record, new_state='completed', reason='return_origin_matched')
                                self.service._publish_changes(sessions={record['sessionId']})
                            else:
                                self._settle_locked(record, new_state='unknown', reason='unexpected_return_origin')
                                self.service._publish_changes(sessions={record['sessionId']})
                    elif comp_state in {'cancelled', 'closed', 'tab_closed'}:
                        self._settle_locked(record, new_state='cancelled', reason='handoff_tab_closed')
                        self.service._publish_changes(sessions={record['sessionId']})
                    elif comp_state in {'expired', 'unavailable', 'unknown'}:
                        self._settle_locked(record, new_state=comp_state, reason=f'component_{comp_state}')
                        self.service._publish_changes(sessions={record['sessionId']})
            return {'accepted': True, 'result': _receipt(record)}
