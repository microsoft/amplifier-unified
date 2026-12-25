"""Conversation selection and presentation over the public Amplifier Reach caller.

No browser driver, device credentials, input lock or model runtime lives here.
"""
from __future__ import annotations

import asyncio
from collections import OrderedDict
import copy
import hashlib
import json
import logging
import os
from pathlib import Path
import shutil
import subprocess
import sys
import threading
import time
import uuid
from urllib.parse import urlsplit

from .errors import AppError

logger = logging.getLogger(__name__)

_LOCAL_INSPECT_TIMEOUT = 15 if os.name == 'nt' else 5
_KNOWN_REACH_STATUSES = frozenset({
    'ready', 'not_installed', 'not_running', 'needs_setup',
    'needs_update', 'unavailable', 'startup_unconfirmed', 'revoked',
})


def _safe_reach_status(value) -> str:
    return value if isinstance(value, str) and value in _KNOWN_REACH_STATUSES else 'unknown'

CALL = 'amplifier_reach_call'
INTERRUPT = 'amplifier_reach_interrupt'
TOOLS = frozenset({CALL, INTERRUPT, 'amplifier_reach_methods',
                   'amplifier_reach_perform', 'amplifier_reach_decide'})
WORK_HANDLE_LIMIT = 32
WORK_HANDLE_TOOLS = frozenset({CALL, 'amplifier_reach_perform', 'amplifier_reach_decide'})

# The canonical commands ledger retains request identities. This partial index
# contains only unresolved Connect targets, not the growing completed history.
CONNECT_TARGET = """CASE WHEN json_valid(receipt) THEN
 CASE WHEN json_type(receipt,'$.connectionBinding.target')='text'
 AND length(json_extract(receipt,'$.connectionBinding.target'))=64
 AND json_extract(receipt,'$.connectionBinding.target') NOT GLOB '*[^0-9a-f]*'
 THEN json_extract(receipt,'$.connectionBinding.target') ELSE '' END ELSE '' END"""
CONNECT_PENDING = f"""CASE WHEN json_valid(receipt) THEN
 CASE WHEN json_type(receipt)!='object' THEN 1
 WHEN json_extract(receipt,'$.commandAction')='computers.connect'
 THEN coalesce(json_extract(receipt,'$.result.request.state'),'unknown')!='completed'
 OR ({CONNECT_TARGET})='' ELSE 0 END ELSE 1 END"""
LOCAL_CONNECT_TARGET = hashlib.sha256(b'local').hexdigest()
CONNECTION_GUIDANCE = {
    'not_installed': 'Install Amplifier Reach on this computer, then choose Connect again.',
    'needs_update': 'Update Amplifier Reach through its installation owner, then choose Connect again.',
    'not_running': 'Open Amplifier Reach on this computer, then check its status.',
    'unavailable': 'Check this computer’s saved connection in Amplifier Reach. It has not been replaced.',
    'startup_unconfirmed': 'Startup was not confirmed. Check Amplifier Reach on this computer; setup has not been repeated.',
    'needs_setup': 'Finish computer access setup in Amplifier Reach.',
}
CALLER_REFUSALS = {
    'computer_caller_missing': ('not_installed', 'The configured Amplifier Reach caller is missing. Repair that configured installation, then choose Connect again.'),
    'computer_caller_outdated': ('needs_update', 'The configured Amplifier Reach caller needs an update from its installation owner before connecting.'),
}
CONNECT_REFUSALS = {
    'computer_connection_unavailable': 'Computer connections are not available yet. Wait for Amplifier to finish starting, then choose Connect.',
    'computer_not_configured': 'This saved computer connection is no longer configured. Choose an existing computer or connect this computer.',
    'computer_connection_pending': 'An earlier connection request for this computer is still running or unconfirmed. Check its current status; setup was not repeated.',
}


def connection_result(value):
    """Retain the public readiness result, never the CLI's installation/log paths."""
    if not isinstance(value, dict) or type(value.get('ready')) is not bool:
        raise ValueError('Invalid computer readiness result')
    for key, limit in (('kind', 80), ('status', 80), ('deviceId', 200)):
        if key in value and (not isinstance(value[key], str) or not 0 < len(value[key]) <= limit):
            raise ValueError('Invalid computer readiness field')
    for key in ('device', 'capabilities', 'setup', 'error'):
        if key in value and not isinstance(value[key], dict):
            raise ValueError('Invalid computer readiness object')
    if 'issues' in value and (not isinstance(value['issues'], list) or len(value['issues']) > 32):
        raise ValueError('Invalid computer readiness issues')
    result = {key: copy.deepcopy(value[key]) for key in (
        'kind', 'ready', 'status', 'deviceId', 'device', 'capabilities', 'issues',
        'setup', 'target_verified', 'running', 'started', 'reused') if key in value}
    if not result['ready'] and value.get('status') in CONNECTION_GUIDANCE:
        result['reason'] = CONNECTION_GUIDANCE[value['status']]
    if value.get('error'):
        refusal = CALLER_REFUSALS.get(value['error'].get('code'))
        result['error'] = {'code': value['error']['code'] if refusal else 'computer_setup_unconfirmed',
            'message': refusal[1] if refusal else CONNECTION_GUIDANCE.get(value.get('status'), 'Check Amplifier Reach setup on this computer.')}
        if refusal:
            result['reason'] = refusal[1]
        if value['error'].get('effect') == 'unknown':
            result['error']['effect'] = 'unknown'
    if len(json.dumps(result, allow_nan=False).encode()) > 65_536:
        raise ValueError('Computer readiness result is too large')
    return result


def deleted_connection_fence(identity, value):
    """Deleting a chat removes content, not an uncertain host setup effect."""
    if value.get('commandAction') != 'computers.connect':
        return {}
    result = value.get('result')
    request = result.get('request') if isinstance(result, dict) else None
    if isinstance(request, dict) and request.get('id') == identity and request.get('state') == 'completed':
        return {}
    binding = value.get('connectionBinding')
    binding = binding if isinstance(binding, dict) else {}
    fence = {key: binding[key] for key in ('dataIdentity', 'target')
             if isinstance(binding.get(key), str) and len(binding[key]) == 64
             and all(letter in '0123456789abcdef' for letter in binding[key])}
    return {'commandAction': 'computers.connect', 'connectionBinding': fence,
            'result': {'request': {'id': identity, 'state': 'unknown'}}}


def definitions(schema, string):
    selection = {'sessionId': string(200), 'deviceId': string(200)}
    target = {'type': 'object'}
    return {
        'computers.list': ('List connected computers and setup availability without capturing content.', schema({'sessionId': string(200)}, [])),
        'computers.status': ('Read current computer readiness and an optional retained Connect request; never starts setup or requests access.', schema({'sessionId': string(200), 'requestId': string(200)}, [])),
        'computers.select': ('Choose a computer and optional complete public target identity for this chat.', schema({**selection, 'target': target}, ['sessionId'])),
        'computers.setClientDefault': ('Set or clear the explicit default computer for the current browser client. UI/owner only; distinct from a conversation selection.', schema({'sessionId': string(200), 'deviceId': {'type': ['string', 'null'], 'maxLength': 200}}, ['deviceId'])),
        'computers.targets': ('Discover public browser and desktop target identities on the selected computer. Bounded and filterable by kind, query, includeHidden, offset and limit.', schema({
            **selection,
            'kind': {'enum': ['all', 'browser', 'desktop']},
            'query': string(500),
            'includeHidden': {'type': 'boolean'},
            'offset': {'type': 'integer', 'minimum': 0},
            'limit': {'type': 'integer', 'minimum': 1, 'maximum': 200},
        }, [])),
        'computers.connect': ('Connect an authorized computer using a retained command ID. Explicit user Connect requests missing access; observe uncertain requests with computers.status instead of repeating setup.', schema(selection, [])),
        'computers.manage': ('Open Amplifier Reach setup for this computer with a short-lived handoff.', schema({**selection, 'section': {'enum': ['workspace', 'profiles', 'access', 'connections', 'settings']}}, [])),
        'computers.preview': ('Explicitly observe the selected window, display or region; returns typed image content and geometry.', schema({**selection, 'target': target, 'accessibility': {'type': 'boolean'}, 'denylist': {'type': 'array', 'items': string(500), 'maxItems': 64}}, [])),
        'computers.mode': ('Read or enable deterministic computer calls and answer ink instead of delegated Reach perform; only the UI can disable it. Off by default.', schema({'sessionId': string(200), 'deterministicOnly': {'type': 'boolean'}}, ['sessionId'])),
        'computers.interrupt': ('Interrupt this chat’s current computer attempt. New work needs no Resume.', schema(selection, ['sessionId'])),
        'computers.call': ('Call a discovered public Amplifier Reach tool. Read its current schema and methods first; preserve work/request identities.', schema({**selection, 'name': {'enum': sorted(TOOLS)}, 'arguments': {'type': 'object'}}, ['sessionId', 'name', 'arguments'])),
    }


def _filter_targets(entries, *, route, query='', include_hidden=False):
    """Normalize and filter Reach target rows without mutating them."""
    collected = []
    for row in entries:
        if not isinstance(row, dict):
            continue
        item_kind = row.get('kind', route)
        title = str(row.get('title') or '')
        name = str(row.get('name') or '')
        url = str(row.get('url') or '')
        app_name = str(row.get('app') or '')
        label = title or name or url or row.get('id')
        if not include_hidden and item_kind != 'browser':
            geometry = row.get('geometry') if isinstance(row.get('geometry'), dict) else {}
            if row.get('onscreen') is False and not title:
                continue
            height = geometry.get('height')
            if not title and isinstance(height, (int, float)) and not isinstance(height, bool) and height <= 40:
                continue
        if query:
            haystack = ' '.join((title, name, url, app_name, str(label or ''), str(row.get('id') or ''))).lower()
            if query not in haystack:
                continue
        collected.append({'target': row, 'kind': item_kind, 'label': label,
            **({'profile': row['profile']} if row.get('profile') else {})})
    return collected


def _rank_target(entry):
    row = entry['target']
    is_browser = entry['kind'] == 'browser'
    active = 0 if (row.get('active') is True or row.get('onscreen') is True) else 1
    awake = 0 if (not is_browser or (row.get('asleep') is not True and row.get('discarded') is not True)) else 1
    last_accessed = row.get('last_accessed')
    recency = -last_accessed if isinstance(last_accessed, (int, float)) and not isinstance(last_accessed, bool) else 0
    return (active, awake, 0 if is_browser else 1, recency)


def _is_reach_work_handle(value):
    return isinstance(value, dict) and ('incarnation' in value or 'generations' in value)


def _replace_work_in_value(value, mint):
    if isinstance(value, dict):
        changed = False
        out = {}
        for key, item in value.items():
            if key == 'work' and _is_reach_work_handle(item):
                out[key] = mint(item)
                changed = True
            else:
                new_item, sub_changed = _replace_work_in_value(item, mint)
                out[key] = new_item
                if sub_changed:
                    changed = True
        return (out if changed else value), changed
    if isinstance(value, list):
        changed = False
        out = []
        for item in value:
            new_item, sub_changed = _replace_work_in_value(item, mint)
            out.append(new_item)
            if sub_changed:
                changed = True
        return (out if changed else value), changed
    return value, False


def payload(result):
    """Read MCP structured output without flattening its separately typed images."""
    if result.get('isError'):
        detail = result.get('structuredContent')
        detail = detail if isinstance(detail, dict) else {}
        raise AppError(detail.get('message') or 'Amplifier Reach could not complete this request. Inspect its result before retrying.', 409, code=detail.get('code', 'computer_unavailable'), receipt=result)
    value = result.get('structuredContent')
    if value is None:
        value = next((json.loads(row['text']) for row in result.get('content', [])
                      if isinstance(row, dict) and row.get('type') == 'text'
                      and isinstance(row.get('text'), str) and row['text'].startswith(('{', '['))), {})
    return value


def _is_visual_observe_call(name, arguments, operation=None):
    return operation == 'preview' or (name == CALL and isinstance(arguments, dict)
        and arguments.get('method') in {'desktop.observe', 'browser.observe'})


def _extract_reach_timings(envelope):
    """Extract numeric per-stage timings from a Reach response, including batch steps."""
    if not isinstance(envelope, dict):
        return None
    merged = {}

    def absorb(timings, *, accumulate=False):
        if not isinstance(timings, dict):
            return
        for key, val in timings.items():
            if type(val) not in {int, float} or not (0 <= val < 2**63):
                continue
            if accumulate and key in merged:
                merged[key] = round(merged[key] + val, 2) if isinstance(val, float) or isinstance(merged[key], float) else merged[key] + val
            else:
                merged[key] = val

    steps = envelope.get('steps')
    if isinstance(steps, list):
        for step in steps:
            if not isinstance(step, dict):
                continue
            step_res = step.get('result')
            if isinstance(step_res, dict):
                step_timings = step_res.get('timings')
                if isinstance(step_timings, dict):
                    absorb({k: v for k, v in step_timings.items() if k != 'total_ms'}, accumulate=True)
    inner = envelope.get('result')
    if isinstance(inner, dict):
        absorb(inner.get('timings'))
    absorb(envelope.get('timings'))
    return merged or None


def _extract_takeover_signal(result):
    """Read structured control outcomes, never screen text or arbitrary tool data."""
    codes = {'user_takeover', 'human_activity', 'control_interrupted',
             'interrupted_by_user', 'activity_interrupted', 'user_active', 'yielded', 'human_requested'}
    if not isinstance(result, dict):
        return None
    try:
        value = payload({**result, 'isError': False})
    except (ValueError, TypeError, KeyError):
        value = None
    pending = [(result, None, True), (value, None, True)]
    for _ in range(64):
        if not pending:
            break
        row, display, envelope = pending.pop()
        if not isinstance(row, dict):
            continue
        display = row.get('display_id', row.get('displayID', display))
        code = next((row[key] for key in ('code', 'reason', 'state')
                     if isinstance(row.get(key), str) and row[key] in codes), None)
        # reobserve_required alone is a no-effect work-reference handshake,
        # not evidence of human input. voice_reflex may safely bind its work ref.
        if (code or row.get('user_activity') is True
                or row.get('interrupted_by') == 'user'):
            return {'code': code or 'user_takeover', 'displayID': display}
        pending.append((row.get('error'), display, False))
        if envelope:
            # Unwrap the operation envelope once, never descend into arbitrary
            # page/DOM data returned inside an operation's result.
            pending.append((row.get('result'), display, False))
        steps = row.get('steps')
        if isinstance(steps, list):
            for step in steps:
                if not isinstance(step, dict):
                    continue
                pending.append((step.get('error'), display, False))
                outcome = step.get('result')
                if isinstance(outcome, dict) and 'request_id' in outcome:
                    pending.append((outcome, display, True))
    return None


class Computers:
    def __init__(self, service):
        self.service = service
        self.activity = {}
        self.readiness = {}
        self.running = {}
        self.epochs = {}
        self.perform_locks = {}
        self.selection_epochs = {}
        self.work_handles = {}
        self.readiness_checked = {}
        self.connect_tasks = {}
        self.deterministic_only = set()
        self.reobserve_required: dict[tuple[str, str], dict] = {}
        self._guest_lock = threading.RLock()
        self._guest_closing = False
        self._guest_bridges: dict[str, object] = {}
        self._guest_attachments: dict[str, object] = {}
        self._local_bootstrap_lock = asyncio.Lock()
        from contextvars import ContextVar
        self._dispatch_origin: ContextVar[str | None] = ContextVar('computers_dispatch_origin', default=None)
        self._dispatch_resolution: ContextVar[tuple[str | None, str, str] | None] = ContextVar('computers_dispatch_resolution', default=None)
        if getattr(service, 'db', None) is not None:
            # Construct once at service initialization, never on a status poll.
            service.db.execute(f'CREATE INDEX IF NOT EXISTS computer_connect_pending ON commands({CONNECT_TARGET}) WHERE {CONNECT_PENDING}')

    @property
    def selections(self):
        return self.service.state.get('computerSelections', {})

    @property
    def manager(self):
        if self.service.smart_tools is None:
            raise AppError('Computer connections are not available yet.', 409)
        return self.service.smart_tools

    def rows(self):
        if self.service.smart_tools is None:
            return []
        return [row for row in self.manager.state['servers']
                if row.get('integration') == 'amplifier-reach'
                or {CALL, INTERRUPT}.issubset({tool.get('name') for tool in row.get('tools', [])})]

    def recognized(self, identity, name):
        return name in TOOLS and identity in {row["id"] for row in self.rows()}

    def project(self, sid=None):
        devices = []
        for row in self.rows():
            ready = self.readiness.get(row['id'], {})
            connected = row.get('connectionState') == 'ready'
            raw_issues = ready.get('issues')
            issues = raw_issues if isinstance(raw_issues, list) else []
            caps = ready.get('capabilities') if isinstance(ready.get('capabilities'), dict) else {}
            access_mode = ready.get('device', {}).get('access_mode') or caps.get('access_mode')
            browser_caps = caps.get('browser') if isinstance(caps.get('browser'), dict) else {}
            ext_caps = browser_caps.get('extension') if isinstance(browser_caps.get('extension'), dict) else {}
            ext_connected = any(
                isinstance(profile, dict) and profile.get('connected') is True
                for profile in (ext_caps.get('profiles') or [])
            )
            proto_avail = browser_caps.get('available')
            if not connected or not ready or not browser_caps:
                browser_ready = None
            elif ext_connected or proto_avail is True:
                browser_ready = True
            elif proto_avail is False:
                browser_ready = False
            else:
                browser_ready = None
            native_caps = caps.get('native') if isinstance(caps.get('native'), dict) else {}
            if not connected or not ready:
                desktop_ready = None
            elif access_mode == 'browser-only' or native_caps.get('available') is False:
                desktop_ready = False
            elif access_mode != 'full-computer':
                desktop_ready = None
            elif ready.get('ready') is True:
                desktop_ready = True
            elif any(isinstance(i, dict) and i.get('code') in {'native_setup_required', 'access_denied'} for i in issues):
                desktop_ready = False
            else:
                desktop_ready = None
            setup_hint = next(
                (i['remedy'] for i in issues if isinstance(i, dict) and isinstance(i.get('remedy'), str) and i['remedy'].strip()),
                None,
            )
            if (setup_hint is None
                    and any(isinstance(i, dict) and i.get('code') in {'native_setup_required', 'native_readiness_unknown'} for i in issues)
                    and isinstance(native_caps.get('wayland_remedy'), str) and native_caps['wayland_remedy'].strip()):
                setup_hint = native_caps['wayland_remedy']
            devices.append({'id': row['id'], 'name': row['name'],
                'state': ('offline' if not connected else 'ready' if ready.get('ready') is True else 'needs_setup'),
                'accessMode': access_mode,
                'setupRequired': bool(issues),
                'browserReady': browser_ready,
                'desktopReady': desktop_ready,
                'setupHint': setup_hint,
                'canManage': connected,
                'device': ready.get('device'), 'issues': issues})
        from .computer_resolution import current_client_default
        return {'sessionId': sid, 'devices': devices, 'selected': copy.deepcopy(self.selections.get(sid)),
                'clientDefaultDeviceId': current_client_default(self),
                'deterministicOnly': bool(sid in self.deterministic_only),
                'activity': copy.deepcopy(self.activity.get(sid, {'state': 'idle', 'canInterrupt': False})),
                'setup': {'available': True, 'kind': 'reach-setup'}}

    @staticmethod
    def executable():
        # Deployment/setup owns this path, never a model-supplied executable.
        configured = os.environ.get('AMPLIFIER_REACH_EXECUTABLE')
        if configured:
            path = Path(configured).expanduser()
            return str(path) if path.is_file() else None
        from .reach_delivery import prepared_caller
        prepared = prepared_caller()
        if prepared:
            return prepared
        bundled = Path(__file__).parent / 'reach_caller' / ('amplifier-reach.exe' if os.name == 'nt' else 'amplifier-reach')
        return str(bundled) if bundled.is_file() else shutil.which('amplifier-reach')

    async def cli(self, *args):
        executable = self.executable()
        if not executable:
            return {'status': 'not_installed', 'ready': False,
                    'error': {'message': 'Install Amplifier Reach on this computer to connect it.'}}
        process = await asyncio.create_subprocess_exec(executable, *args,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
            stdin=asyncio.subprocess.DEVNULL, limit=1_048_577,
            creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
        try:
            # The public setup operation owns its startup deadline and any
            # unconfirmed-outcome receipt. Caller cancellation still terminates
            # this subprocess below; do not race setup with a second timer.
            chunks, size = [], 0
            while chunk := await process.stdout.read(min(65_536, 1_048_577 - size)):
                size += len(chunk)
                if size > 1_048_576:
                    raise AppError('Computer setup returned too much data.', 409)
                chunks.append(chunk)
            await process.wait()
            value = json.loads(b''.join(chunks))
            if not isinstance(value, (dict, list)):
                raise ValueError('Invalid setup response')
            # Reach can exit nonzero with a useful structured not-ready result.
            return value
        except ValueError as exc:
            raise AppError('Amplifier Reach setup did not finish. Check its installation before trying again.', 409) from exc
        finally:
            if process.returncode is None:
                process.kill()
            await process.wait()

    def selected(self, sid, args):
        from .computer_resolution import resolve_computer
        identity, source = resolve_computer(self, sid, args, origin=self._dispatch_origin.get())
        self._dispatch_resolution.set((sid, identity, source))
        return identity

    def _close_guest_bridge(self, bridge, device_id=None):
        close = getattr(bridge, 'close', None)
        if callable(close):
            try:
                close()
            except Exception as exc:
                logger.warning('Failed to close Sandbox guest Reach bridge %s: %s', device_id, exc)

    def register_guest_bridge(self, bridge):
        """Register an in-memory Sandbox VM Reach bridge without exposing it in Computers pickers."""
        device_id = getattr(bridge, 'device_id', None)
        if self._guest_closing:
            self._close_guest_bridge(bridge, device_id)
            raise RuntimeError('Computers is closing; cannot register guest bridge.')
        if not isinstance(device_id, str) or not device_id.strip():
            raise ValueError('Guest Reach bridge requires a non-empty device_id.')
        validate_socket = getattr(bridge, 'validate_socket', None)
        if callable(validate_socket):
            validate_socket()
        closing = False
        with self._guest_lock:
            if self._guest_closing:
                closing = True
            else:
                if device_id in {row['id'] for row in self.rows()}:
                    raise ValueError(f'Guest bridge device_id {device_id!r} collides with a configured computer.')
                if device_id in self._guest_bridges:
                    raise ValueError(f'Guest bridge device_id {device_id!r} is already registered.')
                self._guest_bridges[device_id] = bridge
        if closing:
            self._close_guest_bridge(bridge, device_id)
            raise RuntimeError('Computers is closing; cannot register guest bridge.')
        return device_id

    def unregister_guest_bridge(self, device_id, *, expected=None):
        """Unregister a Sandbox VM Reach bridge and clear its cached readiness."""
        with self._guest_lock:
            if expected is not None:
                if self._guest_bridges.get(device_id) is not expected:
                    return False
                self._guest_bridges.pop(device_id, None)
                self.readiness.pop(device_id, None)
                self.readiness_checked.pop(device_id, None)
                return True
            removed = self._guest_bridges.pop(device_id, None)
            self.readiness.pop(device_id, None)
            self.readiness_checked.pop(device_id, None)
            return removed

    def guest_bridge(self, device_id):
        with self._guest_lock:
            return self._guest_bridges.get(device_id)

    def guest_bridges(self):
        with self._guest_lock:
            return tuple(self._guest_bridges.values())

    def _safe_detach_attachment(self, attachment):
        detach = getattr(attachment, 'detach', None)
        if callable(detach):
            try:
                detach()
            except Exception as exc:
                logger.warning('Failed to detach Sandbox guest Reach attachment: %s', exc)
            return
        bridge = getattr(attachment, 'bridge', None)
        if bridge is not None:
            device_id = getattr(bridge, 'device_id', None)
            if device_id:
                self.unregister_guest_bridge(device_id, expected=bridge)
            self._close_guest_bridge(bridge, device_id)

    def attach_environment_guest_reach(self, environment_id: str, attachment):
        """Track a Sandbox environment's active guest-Reach attachment and detach any superseded one."""
        if not isinstance(environment_id, str) or not environment_id.strip():
            raise ValueError('environment_id must be a non-empty string.')
        closing = False
        previous = None
        with self._guest_lock:
            if self._guest_closing:
                closing = True
            else:
                previous = self._guest_attachments.get(environment_id)
                if previous is attachment:
                    return attachment
                self._guest_attachments[environment_id] = attachment
        if closing:
            self._safe_detach_attachment(attachment)
            raise RuntimeError('Computers is closing; cannot register guest bridge.')
        if previous is not None:
            self._safe_detach_attachment(previous)
        return attachment

    def environment_guest_attachment(self, environment_id: str):
        with self._guest_lock:
            return self._guest_attachments.get(environment_id)

    def detach_environment_guest_reach(self, environment_id: str) -> bool:
        """Detach and remove any tracked guest-Reach attachment for ``environment_id``."""
        with self._guest_lock:
            attachment = self._guest_attachments.pop(environment_id, None)
        if attachment is None:
            return False
        self._safe_detach_attachment(attachment)
        return True

    def close_guest_bridges(self) -> int:
        """Idempotently fence shutdown, detach tracked environment attachments, and close standalone guest bridges."""
        with self._guest_lock:
            self._guest_closing = True
            attachments = list(self._guest_attachments.values())
            self._guest_attachments.clear()
            bridges = list(self._guest_bridges.items())
            self._guest_bridges.clear()
            for device_id, _ in bridges:
                self.readiness.pop(device_id, None)
                self.readiness_checked.pop(device_id, None)
        tracked_bridge_ids = {
            id(getattr(attachment, 'bridge', None))
            for attachment in attachments
            if getattr(attachment, 'bridge', None) is not None
        }
        closed = 0
        for attachment in attachments:
            self._safe_detach_attachment(attachment)
            closed += 1
        for device_id, bridge in bridges:
            if id(bridge) in tracked_bridge_ids:
                continue
            self._close_guest_bridge(bridge, device_id)
            closed += 1
        return closed

    async def tool(self, identity, name, arguments, *, independent=False, guard=None):
        bridge = self.guest_bridge(identity)
        if bridge is not None:
            if guard is not None:
                guard()
            if name == CALL:
                if not isinstance(arguments, dict) or not isinstance(arguments.get('method'), str):
                    raise AppError('Computer method must be a string.', 400)
                return await bridge.call_method(
                    arguments['method'],
                    arguments.get('params'),
                    request_id=arguments.get('request_id'),
                )
            if name == INTERRUPT:
                scope = arguments.get('scope', 'device') if isinstance(arguments, dict) else 'device'
                return await bridge.interrupt(scope)
            raise AppError(f'Guest computer bridge does not support tool {name!r}.', 400, code='unsupported_tool')
        if self.manager._server(identity).get('connectionState') != 'ready':
            await self.manager.connect(identity)
        return await self.manager.call_tool(identity, name, arguments, origin='agent',
            timeout_seconds=None if name in TOOLS and not independent else 30,
            independent=independent, dispatch_guard=guard)

    async def call(self, identity, method, params=None, **options):
        return await self.tool(identity, CALL, {'method': method, 'params': params or {}}, **options)

    async def ensure_caller(self):
        executable = self.executable()
        if not executable and os.environ.get('AMPLIFIER_REACH_EXECUTABLE'):
            raise AppError('The configured Amplifier Reach executable is missing. Repair that configured path before connecting.', 409, code='computer_caller_missing')
        if executable:
            probe = await asyncio.create_subprocess_exec(executable, 'installation', '--help',
                stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL,
                creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
            try:
                await asyncio.wait_for(probe.wait(), 10)
                if probe.returncode == 0:
                    return executable
            finally:
                if probe.returncode is None:
                    probe.kill()
                    await probe.wait()
            if os.environ.get('AMPLIFIER_REACH_EXECUTABLE'):
                raise AppError('The configured Amplifier Reach caller does not support installation readiness. Update that configured caller.', 409, code='computer_caller_outdated')
        from .reach_delivery import ensure_caller
        return await ensure_caller()

    def connection_scope(self, args, origin, caller):
        from .auth import data_identity
        from .browser_entry import current_owner_sid
        sid = args.get('sessionId') or caller
        if origin not in {'ui', 'user'} and (not caller or sid != caller):
            raise AppError('Computer operations belong to the calling conversation.', 403)
        if sid:
            self.service._session(sid)
        return {'dataIdentity': data_identity(self.service.data_dir),
                'account': current_owner_sid() if os.name == 'nt' else str(os.geteuid()),
                'origin': origin, 'caller': caller, 'sessionId': sid}

    def connection_target(self, args):
        from .smart_tools import configuration_key
        identity = args.get('deviceId') or None
        if identity:
            row = next((row for row in self.rows() if row['id'] == identity), None)
            if row is None:
                return {'target': hashlib.sha256(('connection:' + identity).encode()).hexdigest(),
                        'deviceId': identity, 'configuration': None}
            local = row.get('reachLocal') is True
            values = [configuration_key(row), row.get('reachDevice'), local]
            target = 'local' if local else 'connection:' + identity
        else:
            # A native host Connect never follows the browser's selected chat.
            target = 'local'
            values = [os.environ.get('AMPLIFIER_REACH_EXECUTABLE')]
        return {'target': hashlib.sha256(target.encode()).hexdigest(), 'deviceId': identity,
                'configuration': hashlib.sha256(json.dumps(values).encode()).hexdigest()}

    @staticmethod
    def connection_unknown(identity):
        return {'kind': 'reach-setup', 'ready': False, 'status': 'connection_unconfirmed',
                'request': {'id': identity, 'state': 'unknown'},
                'error': {'code': 'computer_connection_unknown',
                          'message': 'The earlier connection request was not confirmed. Check current computer status; setup was not repeated.'}}

    def connection_record(self, identity):
        row = self.service.db.execute('SELECT fingerprint,substr(receipt,1,100001) FROM commands WHERE id=?', (identity,)).fetchone()
        if row is None:
            return None
        try:
            if len(row[1]) > 100_000:
                raise ValueError('Oversized connection receipt')
            receipt = json.loads(row[1])
            if not isinstance(receipt, dict):
                raise ValueError('Invalid connection receipt')
            request = receipt['result']['request']
            if (receipt.get('deleted') or receipt['commandAction'] != 'computers.connect'
                    or request['id'] != identity or request['state'] not in {'running', 'completed', 'unknown'}
                    or not isinstance(receipt['connectionBinding'], dict)
                    or not {'dataIdentity', 'account', 'origin', 'caller', 'sessionId',
                            'target', 'deviceId', 'configuration'}.issubset(receipt['connectionBinding'])):
                raise ValueError('Invalid connection receipt')
            for key in ('dataIdentity', 'target'):
                value = receipt['connectionBinding'][key]
                if not isinstance(value, str) or len(value) != 64 or any(letter not in '0123456789abcdef' for letter in value):
                    raise ValueError('Invalid connection binding')
            connection_result(receipt['result'])  # Validate, without normalizing the saved outcome.
            if set(receipt['result']) - {'kind', 'ready', 'status', 'deviceId', 'device', 'capabilities',
                    'issues', 'setup', 'target_verified', 'running', 'started', 'reused', 'reason', 'error', 'effect', 'request'}:
                raise ValueError('Unexpected connection receipt content')
        except (ValueError, KeyError, TypeError):
            raise AppError('This request has no usable connection receipt. Setup was not repeated.', 409, code='computer_connection_unknown') from None
        return row[0], receipt

    def connection_saved_result(self, receipt):
        result = copy.deepcopy(receipt['result'])
        identity = result['request']['id']
        task = self.connect_tasks.get(identity)
        if result['request']['state'] == 'running' and (
                receipt.get('connectionHost') != self.service.instance_id or task is None or task.done()):
            # A process/task loss is uncertainty, never permission to replay.
            result = self.connection_unknown(identity)
        return result

    def save_connection(self, identity, receipt, fingerprint=None):
        # All callers hold service.lock. Never commit or roll back another
        # owner's unfinished transaction as part of this receipt.
        if self.service.db.in_transaction:
            raise AppError('Another state write has not finished. This connection receipt was not changed.', 409)
        try:
            encoded = json.dumps(receipt, allow_nan=False)
            if fingerprint is None:
                updated = self.service.db.execute("UPDATE commands SET receipt=? WHERE id=? AND json_extract(receipt,'$.deleted') IS NOT 1", (encoded, identity))
                if updated.rowcount != 1:
                    raise AppError('This connection request was removed with its conversation. Setup was not repeated.', 409)
            else:
                self.service.db.execute('INSERT INTO commands(id,fingerprint,receipt) VALUES(?,?,?)', (identity, fingerprint, encoded))
            # Only this ledger row changed. Reach configuration/connection
            # owners publish their own state; do not visit chat history here.
            self.service.db.commit()
        except BaseException:
            self.service.db.rollback()
            raise

    async def connect_request(self, args, origin, caller, identity):
        from .service import command_fingerprint
        if not isinstance(identity, str) or not identity.strip() or len(identity) > 200:
            raise AppError('Keep a command ID for this connection request before starting setup.', 400)
        args = copy.deepcopy(args)
        digest = command_fingerprint('computers.connect', args, origin, None)
        async with self.service.lock:
            scope = self.connection_scope(args, origin, caller)
            binding = {**scope, **self.connection_target(args)}
            previous = self.connection_record(identity)
            if previous is not None:
                prior_digest, receipt = previous
                if (prior_digest != digest
                        or any(receipt['connectionBinding'].get(key) != value for key, value in scope.items())
                        or receipt.get('connectionAdmission') != 'refused' and receipt['connectionBinding'] != binding):
                    raise AppError('This command ID belongs to a different computer request.', 409)
                return {'accepted': True, 'effects': [], 'duplicate': True,
                        'result': self.connection_saved_result(receipt)}
            pending = self.service.db.execute(
                f'SELECT id FROM commands WHERE {CONNECT_PENDING} AND {CONNECT_TARGET} IN (?,?) LIMIT 1',
                (binding['target'], '')).fetchone()
            refusal = ('computer_connection_unavailable' if self.service.smart_tools is None else
                       'computer_not_configured' if binding['configuration'] is None else
                       'computer_connection_pending' if pending is not None else None)
            receipt = {'commandAction': 'computers.connect', 'connectionBinding': binding,
                       'connectionHost': self.service.instance_id,
                       'result': {'kind': 'reach-setup', 'ready': False, 'status': 'connecting',
                                  'request': {'id': identity, 'state': 'running'}}}
            if refusal:
                # A lost response must still distinguish this known no-effect
                # refusal from an admitted request. Only a durable receipt says so.
                receipt['connectionAdmission'] = 'refused'
                receipt['result'] = {'kind': 'reach-setup', 'ready': False, 'status': 'not_started',
                    'effect': 'none', 'request': {'id': identity, 'state': 'completed'},
                    'error': {'code': refusal, 'message': CONNECT_REFUSALS[refusal]}}
                self.save_connection(identity, receipt, digest)
                return {'accepted': True, 'effects': [], 'result': copy.deepcopy(receipt['result'])}
            manager = self.manager
            # Admission is durable before acquisition, startup or OS access.
            self.save_connection(identity, receipt, digest)
            self.connect_tasks[identity] = asyncio.current_task()
        async def observed(device_id):
            if not isinstance(device_id, str) or not device_id or len(device_id) > 200:
                raise ValueError('Invalid authenticated computer identity')
            async with self.service.lock:
                if receipt.get('connectionDevice') not in {None, device_id}:
                    raise ValueError('Authenticated computer identity changed')
                receipt['connectionDevice'] = device_id
                self.save_connection(identity, receipt)
        try:
            try:
                value = await self.connect(args, origin, expected=binding, observed=observed)
                result = connection_result(manager._redact(value))
                uncertain = (result.get('status') == 'startup_unconfirmed'
                             or result.get('error', {}).get('effect') == 'unknown')
                result['request'] = {'id': identity, 'state': 'unknown' if uncertain else 'completed'}
            except asyncio.CancelledError:
                async with self.service.lock:
                    receipt['result'] = self.connection_unknown(identity)
                    self.save_connection(identity, receipt)
                raise
            except AppError as exc:
                refusal = CALLER_REFUSALS.get(exc.code)
                if refusal:
                    # These two source-owned refusals occur in ensure_caller
                    # before helper startup, enrollment or permission effects.
                    result = connection_result({'kind': 'reach-setup', 'ready': False,
                        'status': refusal[0], 'error': {'code': exc.code}})
                    result['request'] = {'id': identity, 'state': 'completed'}
                else:
                    result = self.connection_unknown(identity)
            except Exception:
                # Errors after admission cannot prove that no helper/OS effect
                # occurred. Retain a fixed public outcome, not private output.
                result = self.connection_unknown(identity)
            async with self.service.lock:
                receipt['result'] = result
                self.save_connection(identity, receipt)
            return {'accepted': True, 'revision': self.service.state['revision'], 'effects': [], 'result': result}
        finally:
            self.connect_tasks.pop(identity, None)

    async def connection_status(self, args, origin, caller):
        async with self.service.lock:
            scope = self.connection_scope(args, origin, caller)
            previous = self.connection_record(args['requestId'])
            if previous is None:
                raise AppError('This connection request was not found.', 404)
            receipt = previous[1]
            binding = receipt['connectionBinding']
            if any(binding.get(key) != value for key, value in scope.items()):
                raise AppError('This connection request belongs to another caller or installation.', 403)
            saved = self.connection_saved_result(receipt)
        observation = {'ready': False, 'status': 'unavailable'}
        try:
            target_args = {'deviceId': binding['deviceId']} if binding.get('deviceId') else {}
            if self.connection_target(target_args) != {key: binding[key] for key in ('target', 'deviceId', 'configuration')}:
                raise ValueError('Connection configuration changed')
            device = binding.get('deviceId') or saved.get('deviceId')
            if device and self.manager._server(device).get('connectionState') == 'ready':
                observation = await asyncio.wait_for(self.probe_readiness(device, passive=True), 5)
            elif binding['target'] == LOCAL_CONNECT_TARGET:
                observation = await asyncio.wait_for(self.cli('installation', 'inspect'), 5)
                if observation.get('ready') is True:
                    installed_device = observation.get('device', {})
                    observation = await asyncio.wait_for(self.cli('--local', 'call', 'caller.readiness', '--params',
                        json.dumps({'require_native': installed_device.get('access_mode') == 'full-computer'})), 5)
                    if observation.get('device', {}).get('device_id') != installed_device.get('device_id'):
                        raise ValueError('Local helper identity changed')
            expected_device = receipt.get('connectionDevice') or saved.get('device', {}).get('device_id')
            if expected_device and observation.get('device', {}).get('device_id') != expected_device:
                raise ValueError('Connection device changed')
            observation = connection_result(self.manager._redact(observation))
        except Exception:
            observation = {'ready': False, 'status': 'unavailable'}
        async with self.service.lock:
            current_scope = self.connection_scope(args, origin, caller)
            current = self.connection_record(args['requestId'])
            if (current is None or current_scope != scope
                    or current[1]['connectionBinding'] != binding):
                raise AppError('This connection request changed while its status was being checked.', 409)
            # A pending request may have finished while the passive read ran.
            # Keep that original outcome distinct from this current observation.
            receipt = current[1]
            saved = self.connection_saved_result(receipt)
            try:
                if self.connection_target(target_args) != {key: binding[key] for key in ('target', 'deviceId', 'configuration')}:
                    raise ValueError('Connection configuration changed')
                expected_device = receipt.get('connectionDevice') or saved.get('device', {}).get('device_id')
                if expected_device and observation.get('device', {}).get('device_id') != expected_device:
                    raise ValueError('Connection device changed')
            except Exception:
                observation = {'ready': False, 'status': 'unavailable'}
            report = self.project(scope['sessionId'])
            report.update(connectionRequest=saved, connectionObservation=observation)
        return {'accepted': True, 'effects': [], 'result': report}

    async def connect(self, args, origin="ui", *, expected=None, observed=None):
        def unchanged():
            if expected is not None and self.connection_target(args) != {
                    key: expected[key] for key in ('target', 'deviceId', 'configuration')}:
                raise AppError('This computer connection changed during setup. Inspect its current status.', 409)
        identity = args.get('deviceId')
        local_device = None
        if not identity:
            executable = await self.ensure_caller()
            unchanged()
            setup = await self.cli('installation', 'ensure')
            if not setup.get('ready'):
                return {'kind': 'native-install' if setup.get('status') == 'not_installed' else 'reach-setup', **setup}
            local_device = setup.get('device', {}).get('device_id')
            if not local_device:
                raise AppError('Amplifier Reach did not confirm this computer’s identity. Check its installation before connecting.', 409)
            if observed:
                await observed(local_device)
            inventory = await self.cli('connections')
            entries = inventory if isinstance(inventory, list) else inventory.get('connections', [])
            for item in entries:
                alias = item['id']
                key = 'reach-' + hashlib.sha256(alias.encode()).hexdigest()[:20]
                previous = next((row for row in self.rows() if row['id'] == key), None)
                if previous is None or previous.get('reachDevice') == alias and previous.get('command') != executable:
                    if any(record['deviceId'] == key for running in self.running.values() for record in running.values()):
                        raise AppError('This computer is in use. Finish or interrupt its current task before updating its caller.', 409)
                    await self.manager.configure({'id': key, 'name': item.get('name') or alias,
                        'command': executable, 'args': ['--device', alias, 'mcp'],
                        'integration': 'amplifier-reach', 'reachDevice': alias,
                        'reachLocal': item.get('device_id') == setup.get('device', {}).get('device_id')})
                if item.get('device_id') == local_device:
                    identity = key
            if identity is None:
                # A saved remote "default" may hide the local helper in Reach's
                # saved inventory. Bind the authenticated setup identity through
                # its public --local selector, without rewriting any saved alias.
                identity = 'reach-local-' + hashlib.sha256(local_device.encode()).hexdigest()[:20]
                previous = next((row for row in self.rows() if row['id'] == identity), None)
                if previous is not None and not self._is_managed_local_row(previous):
                    raise AppError('This local computer connection name is already configured differently. Keep that connection and repair its setup before continuing.', 409)
                if previous is None or previous.get('command') != executable or previous.get('args') != ['--local', 'mcp']:
                    if any(record['deviceId'] == identity for running in self.running.values() for record in running.values()):
                        raise AppError('This computer is in use. Finish or interrupt its current task before updating its caller.', 409)
                    await self.manager.configure({'id': identity, 'name': 'This computer',
                        'command': executable, 'args': ['--local', 'mcp'],
                        'integration': 'amplifier-reach', 'reachDevice': '', 'reachLocal': True})
        else:
            existing = next((row for row in self.rows() if row['id'] == identity), None)
            if existing is not None and self._is_managed_browser_only_row(existing):
                cred = self._browser_only_credential_path()
                if cred is not None and cred.is_file():
                    await self.ensure_caller()
                    unchanged()
                    setup = await self.cli('installation', 'ensure')
                    if not setup.get('ready'):
                        return {'kind': 'native-install' if setup.get('status') == 'not_installed' else 'reach-setup', **setup}
                    local_device = setup.get('device', {}).get('device_id')
                    if not local_device:
                        raise AppError('Amplifier Reach did not confirm this computer’s identity. Check its installation before connecting.', 409)
                    if observed:
                        await observed(local_device)
        unchanged()
        from .smart_tools import configuration_key
        connection_options = {'expected_configuration': configuration_key(self.manager._server(identity))} if expected is not None else {}
        await self.manager.connect(identity, **connection_options)
        unchanged()
        result = await self.probe_readiness(identity)
        unchanged()
        if local_device and result.get('device', {}).get('device_id') != local_device:
            raise AppError('The connected helper does not match this computer’s setup identity. Inspect the saved connection before sending input.', 409)
        if local_device:
            self._mark_local_observed(quiet=True)
        if observed:
            await observed(result.get('device', {}).get('device_id'))
        if (origin in {'ui', 'user'} and result.get('device', {}).get('access_mode') == 'full-computer'
                and result.get('capabilities', {}).get('native', {}).get('platform') == 'macos'
                and any(issue.get('missing') for issue in result.get('issues', []) if isinstance(issue, dict))):
            result = {**result, 'setup': payload(await self.call(identity, 'native.request_permissions', {'kind': 'all'}, guard=unchanged))}
            self.readiness[identity] = result
        return {'kind': 'reach-setup', 'deviceId': identity, **result}

    async def interrupt(self, sid, *, origin='ui'):
        self.epochs[sid] = self.epochs.get(sid, 0) + 1
        self.work_handles.pop(sid, None)
        active = list(self.running.get(sid, {}).values())
        receipts = []
        seen = set()
        for record in active:
            key = (record['deviceId'], record['taskId'])
            if key in seen:
                continue
            seen.add(key)
            try:
                # Scope the attempt, never another conversation using this device.
                receipt = await self.tool(record['deviceId'], INTERRUPT,
                    {'scope': 'task:' + record['taskId']}, independent=True)
                receipts.append(receipt)
            except Exception as exc:
                receipts.append({'isError': True, 'message': str(exc),
                    'effect': 'unknown', 'taskId': record['taskId']})
        self.activity[sid] = {'state': 'interrupted', 'summary': 'Interrupted', 'canInterrupt': False}
        handoff_mgr = getattr(self.service, 'browser_handoff', None)
        # Only human/owner/stop interruption cancels an active browser handoff; an agent
        # must never call computers.interrupt to lift its own observation block mid-sign-in!
        cancelled_handoffs = (
            await handoff_mgr.cancel_for_interrupt(sid)
            if handoff_mgr is not None and origin != 'agent'
            else []
        )
        return {
            'state': 'interrupted',
            'results': receipts,
            'effects': 'not_rolled_back',
            **({'cancelledHandoffs': cancelled_handoffs} if cancelled_handoffs else {}),
        }

    async def probe_readiness(self, identity, *, passive=False):
        bridge = self.guest_bridge(identity)
        if bridge is not None:
            result = await bridge.probe_readiness(timeout=5.0 if passive else 10.0)
            self.readiness[identity] = result
            return result
        async def read(require_native):
            arguments = {'method': 'caller.readiness', 'params': {'require_native': require_native}}
            if passive:
                # Unlike tool(), the existing transport reader never reconnects.
                return payload(await self.manager.call_tool(identity, CALL, arguments, origin='agent', timeout_seconds=5))
            return payload(await self.call(identity, 'caller.readiness', arguments['params']))
        native = self.readiness.get(identity, {}).get('device', {}).get('access_mode') == 'full-computer'
        from .computer_resolution import invalidate_client_defaults, is_revocation_error, is_revoked_or_unlinked, verified_device_id
        try:
            result = await read(native)
            if not native and result.get('device', {}).get('access_mode') == 'full-computer':
                result = await read(True)
        except (AppError, ValueError) as exc:
            if is_revocation_error(exc):
                self.readiness[identity] = {
                    'ready': False,
                    'status': 'revoked',
                    'issues': [{'code': 'revoked', 'message': str(exc) or 'Computer connection was revoked.'}],
                }
                invalidate_client_defaults(self.service, identity)
            raise
        self.readiness[identity] = result
        if is_revoked_or_unlinked(result):
            invalidate_client_defaults(self.service, identity)
        elif vid := verified_device_id(result):
            invalidate_client_defaults(self.service, identity, expected_verified_id=vid)
        return result

    def _local_adoption_marker(self):
        data_dir = getattr(self.service, 'data_dir', None)
        return Path(data_dir) / 'reach-local-adopted' if data_dir else None

    def _browser_only_credential_path(self):
        data_dir = getattr(self.service, 'data_dir', None)
        return Path(data_dir) / 'reach-browser-only.json' if data_dir else None

    @staticmethod
    def _is_headless_linux() -> bool:
        return sys.platform == 'linux' and not (os.environ.get('DISPLAY') or os.environ.get('WAYLAND_DISPLAY'))

    def _is_managed_browser_only_row(self, row) -> bool:
        if (row.get('integration') != 'amplifier-reach'
                or row.get('reachLocal') is not True
                or row.get('reachDevice') != ''
                or row.get('managedBrowserOnly') is not True):
            return False
        cred = self._browser_only_credential_path()
        argv = row.get('args')
        if (cred is None or not isinstance(argv, list) or len(argv) != 3
                or argv[0] != '--connection-file' or argv[2] != 'mcp'
                or not isinstance(argv[1], str)):
            return False
        try:
            return Path(argv[1]).resolve() == cred.resolve()
        except OSError:
            return False

    def _is_managed_local_row(self, row):
        if row.get('reachLocal') is not True or row.get('reachDevice') != '':
            return False
        argv = row.get('args')
        if argv == ['--local', 'mcp']:
            return True
        cred = self._browser_only_credential_path()
        if (cred is not None and isinstance(argv, list) and len(argv) == 3
                and argv[0] == '--connection-file' and argv[2] == 'mcp'
                and isinstance(argv[1], str)):
            try:
                return Path(argv[1]).resolve() == cred.resolve()
            except OSError:
                return False
        return False

    def _mark_local_observed(self, *, quiet=False):
        marker = self._local_adoption_marker()
        if marker is None:
            return
        try:
            marker.parent.mkdir(parents=True, exist_ok=True)
            marker.write_text('1', encoding='utf-8')
        except Exception:
            if not quiet:
                raise

    @staticmethod
    def _configure_args_from_row(row, *, command=None):
        """Build a full SmartToolManager.configure payload preserving every saved field."""
        payload_args = {
            'id': row['id'],
            'name': row.get('name') or 'This device',
            'transport': row.get('transport') or 'stdio',
            'command': command if command is not None else (row.get('command') or ''),
            'args': list(row.get('args') or []),
            'env': copy.deepcopy(row.get('env') or {}),
            'cwd': row.get('cwd'),
            'headers': copy.deepcopy(row.get('headers') or {}),
            'url': row.get('url'),
            'auth': row.get('auth') or 'environment',
            'installationId': row.get('installationId'),
            'integration': row.get('integration'),
        }
        if isinstance(row.get('reachDevice'), str):
            payload_args['reachDevice'] = row['reachDevice']
            payload_args['reachLocal'] = row.get('reachLocal') is True
            if row.get('managedBrowserOnly') is True:
                payload_args['managedBrowserOnly'] = True
        if row.get('ephemeral') is True:
            payload_args['ephemeral'] = True
        if row.get('autoConnect') is True:
            payload_args['autoConnect'] = True
        if row.get('oauth'):
            payload_args['oauth'] = copy.deepcopy(row['oauth'])
        return payload_args

    async def _preflight_caller(self, executable):
        """Verify a candidate local Reach caller can inspect the running local helper before migrating."""
        try:
            process = await asyncio.create_subprocess_exec(
                executable, 'installation', 'inspect',
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
                stdin=asyncio.subprocess.DEVNULL, limit=1_048_577,
                creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0),
            )
            try:
                stdout, _ = await asyncio.wait_for(process.communicate(), _LOCAL_INSPECT_TIMEOUT)
            except BaseException:
                if process.returncode is None:
                    try:
                        process.terminate()
                        await asyncio.wait_for(process.wait(), 2)
                    except Exception:
                        try:
                            process.kill()
                        except Exception:
                            pass
                raise
            if process.returncode != 0:
                return None
            parsed = json.loads((stdout or b'{}').decode('utf-8', errors='replace'))
            return parsed if isinstance(parsed, dict) and parsed.get('ready') is True else None
        except Exception as exc:
            logger.warning('Local Reach caller preflight failed: %s', type(exc).__name__)
            return None

    @staticmethod
    def _is_managed_local_caller_command(command: str, argv: list[str], prepared: str) -> bool:
        """True only when command+argv match a standard managed Amplifier Reach caller (never a custom wrapper)."""
        if not command:
            return False
        default_argv = (
            argv == ['mcp']
            or argv == ['--local', 'mcp']
            or (len(argv) == 3 and argv[0] == '--device' and isinstance(argv[1], str) and bool(argv[1].strip()) and argv[2] == 'mcp')
            or (len(argv) == 3 and argv[0] == '--state-dir' and isinstance(argv[1], str) and bool(argv[1].strip()) and argv[2] == 'mcp')
            or (len(argv) == 3 and argv[0] == '--connection-file' and isinstance(argv[1], str) and bool(argv[1].strip()) and argv[2] == 'mcp')
        )
        if not default_argv:
            return False
        cmd_path = Path(command).expanduser()
        if cmd_path.name.lower() not in {'amplifier-reach', 'amplifier-reach.exe'}:
            return False
        try:
            resolved = cmd_path.resolve()
        except OSError:
            return False
        if resolved.name.lower() not in {'amplifier-reach', 'amplifier-reach.exe'}:
            return False
        from . import reach_bootstrap
        managed_roots: list[Path] = []
        try:
            managed_roots.append(reach_bootstrap.cache_directory())
        except Exception:
            pass
        try:
            prep_resolved = Path(prepared).expanduser().resolve()
            for ancestor in list(prep_resolved.parents)[:4]:
                if ancestor.name in {'amplifier-reach', 'reach', 'cache', 'share'}:
                    managed_roots.append(ancestor)
        except OSError:
            pass
        home = Path.home()
        managed_roots.extend([
            home / '.local' / 'share' / 'amplifier-reach',
            home / '.cache' / 'amplifier-reach',
            Path(os.environ.get('XDG_DATA_HOME') or str(home / '.local' / 'share')) / 'amplifier-reach',
            Path(os.environ.get('XDG_CACHE_HOME') or str(home / '.cache')) / 'amplifier-reach',
        ])
        # Only match the RESOLVED binary inside a managed Reach root (so an arbitrary non-symlink wrapper
        # placed at ~/.local/bin/amplifier-reach is never overwritten, while a symlink into a managed Reach root IS).
        for root in managed_roots:
            try:
                if resolved.is_relative_to(root.resolve()):
                    return True
            except OSError:
                continue
        return False

    async def _refresh_stale_local_caller(self, row):
        """Safely migrate a standard managed local Reach row to the current prepared caller with preflight and rollback."""
        from .smart_tools import configuration_key
        identity = row['id']
        if (os.environ.get('AMPLIFIER_REACH_EXECUTABLE')
                or row.get('userDisconnected') is True
                or row.get('reachLocal') is not True
                or row.get('integration') != 'amplifier-reach'
                or row.get('transport', 'stdio') != 'stdio'
                or row.get('cwd') or row.get('env') or row.get('headers') or row.get('url')
                or row.get('installationId') or row.get('ephemeral') or row.get('autoConnect')):
            return False
        if any(record['deviceId'] == identity for running in self.running.values() for record in running.values()):
            return False
        from .reach_delivery import prepared_caller
        prepared = prepared_caller()
        if not prepared or not Path(prepared).is_file():
            return False
        current = str(row.get('command') or '').strip()
        argv = list(row.get('args') or [])
        if not self._is_managed_local_caller_command(current, argv, prepared):
            return False
        try:
            if Path(current).resolve() == Path(prepared).resolve():
                return False
        except OSError:
            return False
        initial_key = configuration_key(row)
        # Preflight the replacement caller BEFORE disrupting a working connection.
        if await self._preflight_caller(prepared) is None:
            logger.warning('Local Reach caller migration preflight failed for %s', identity)
            return False
        # Revalidate after async preflight so concurrent edits or newly started work are never disrupted.
        def _still_matches(candidate):
            return (
                bool(candidate)
                and candidate.get('userDisconnected') is not True
                and candidate.get('reachLocal') is True
                and candidate.get('integration') == 'amplifier-reach'
                and candidate.get('transport', 'stdio') == 'stdio'
                and not (candidate.get('cwd') or candidate.get('env') or candidate.get('headers') or candidate.get('url'))
                and not (candidate.get('installationId') or candidate.get('ephemeral') or candidate.get('autoConnect'))
                and str(candidate.get('command') or '').strip() == current
                and list(candidate.get('args') or []) == argv
                and configuration_key(candidate) == initial_key
            )
        try:
            latest = self.manager._server(identity)
        except ValueError:
            return False
        if not _still_matches(latest):
            return False
        if any(record['deviceId'] == identity for running in self.running.values() for record in running.values()):
            return False
        previous_args = self._configure_args_from_row(latest)
        updated_args = self._configure_args_from_row(latest, command=prepared)
        was_connected = latest.get('connectionState') == 'ready'
        previous_readiness = copy.deepcopy(self.readiness.get(identity))
        if was_connected:
            try:
                await asyncio.wait_for(self.manager.disconnect(identity), 10)
            except Exception as exc:
                logger.warning('Local Reach caller migration disconnect failed for %s: %s', identity, type(exc).__name__)
                return False
            try:
                post_disconnect = self.manager._server(identity)
            except ValueError:
                return False
            if not _still_matches(post_disconnect):
                return False
            if any(record['deviceId'] == identity for running in self.running.values() for record in running.values()):
                return False
        self.readiness.pop(identity, None)
        expected_updated_key = configuration_key({**latest, 'command': prepared})
        try:
            await self.manager.configure(updated_args, expected_configuration=initial_key)
            await asyncio.wait_for(
                self.manager.connect(identity, expected_configuration=expected_updated_key),
                15,
            )
        except Exception as exc:
            logger.warning('Local Reach caller migration failed for %s: %s', identity, type(exc).__name__)
            # Roll back cleanly only if our migrated configuration (or untouched original) is still active.
            self.readiness.pop(identity, None)
            try:
                current_after = self.manager._server(identity)
                current_key = configuration_key(current_after)
                if current_after.get('userDisconnected') is not True:
                    if current_key == expected_updated_key:
                        await self.manager.configure(previous_args, expected_configuration=expected_updated_key)
                        current_key = initial_key
                    if was_connected and current_key == initial_key:
                        await asyncio.wait_for(
                            self.manager.connect(identity, expected_configuration=initial_key),
                            15,
                        )
                        if previous_readiness is not None:
                            self.readiness[identity] = previous_readiness
            except Exception as rollback_exc:
                logger.warning('Local Reach caller migration rollback failed for %s: %s', identity, type(rollback_exc).__name__)
            return False
        try:
            await asyncio.wait_for(self.probe_readiness(identity, passive=True), 5)
        except Exception as exc:
            logger.warning('Local Reach post-migration readiness probe failed for %s: %s', identity, type(exc).__name__)
        return True

    async def reconnect_running_local(self):
        """Quietly reattach or once adopt an already-running local Reach helper on startup.

        Never downloads, starts a full-computer helper, enrolls, requests OS permissions,
        or re-adds a connection after a prior automatic adoption or local connection.
        For existing local rows on packaged installations, may extract the already-bundled
        offline caller so startup can inspect, migrate, and reattach saved connections.
        On packaged installations, initial automatic enrollment is owned exclusively by
        bootstrap_local_browser_only() so startup never escalates to full-computer.
        """
        async with self._local_bootstrap_lock:
            await self._reconnect_running_local_locked()

    async def _reconnect_running_local_locked(self):
        from .smart_tools import configuration_key
        rows = self.rows()
        local_rows = [
            row for row in rows
            if row.get('reachLocal') is True or row.get('reachDevice') in (None, '', 'default')
        ]
        eligible_local_rows = [
            row for row in local_rows if row.get('userDisconnected') is not True
        ]
        initial_keys = {row['id']: configuration_key(row) for row in eligible_local_rows}
        disconnected = [row for row in eligible_local_rows if row.get('connectionState') == 'disconnected']
        managed_browser_only_disconnected = [
            row for row in disconnected if self._is_managed_browser_only_row(row)
        ]
        marker = self._local_adoption_marker()
        if local_rows and marker is not None and not marker.exists():
            self._mark_local_observed(quiet=True)
        adopt_local = not local_rows and bool(self.executable()) and not (marker and marker.exists())
        if adopt_local:
            from .reach_delivery import has_packaged_caller
            if await has_packaged_caller():
                adopt_local = False
        has_managed_local = any(
            row.get('reachLocal') is True and row.get('integration') == 'amplifier-reach'
            for row in eligible_local_rows
        )
        if not disconnected and not adopt_local and not has_managed_local:
            return
        if local_rows and (disconnected or has_managed_local) and not os.environ.get('AMPLIFIER_REACH_EXECUTABLE'):
            from .reach_delivery import ensure_packaged_caller
            try:
                extracted = await ensure_packaged_caller()
            except Exception as exc:
                logger.warning('Local Reach packaged caller extraction failed: %s', type(exc).__name__)
                extracted = None
            if extracted is None and self.executable():
                logger.debug('Local Reach packaged caller not used; using existing executable')
        try:
            local = await asyncio.wait_for(self.cli('installation', 'inspect'), _LOCAL_INSPECT_TIMEOUT)
        except Exception as exc:
            logger.warning('Local Reach startup inspect failed: %s', type(exc).__name__)
            local = None
        started_for_browser_only = False
        if not isinstance(local, dict) or local.get('ready') is not True:
            cred = self._browser_only_credential_path()
            live_browser_only_disconnected = []
            for row in managed_browser_only_disconnected:
                identity = row['id']
                try:
                    latest = self.manager._server(identity)
                except ValueError:
                    continue
                if (latest and latest.get('userDisconnected') is not True
                        and latest.get('connectionState') == 'disconnected'
                        and self._is_managed_browser_only_row(latest)
                        and configuration_key(latest) == initial_keys.get(identity)):
                    live_browser_only_disconnected.append(latest)
            if (live_browser_only_disconnected
                    and cred is not None and cred.is_file()
                    and not self._is_headless_linux()
                    and not os.environ.get('AMPLIFIER_REACH_EXECUTABLE')
                    and not self.connect_tasks):
                try:
                    ensured = await asyncio.wait_for(self.cli('installation', 'ensure'), 35)
                except Exception as exc:
                    logger.warning('Local Reach browser-only helper ensure failed: %s', type(exc).__name__)
                    return
                if not isinstance(ensured, dict) or ensured.get('ready') is not True:
                    status = _safe_reach_status(ensured.get('status')) if isinstance(ensured, dict) else 'unknown'
                    if status == 'not_installed':
                        logger.warning('Local Reach browser-only helper ensure skipped: no Reach caller executable available')
                    else:
                        logger.info('Local Reach browser-only helper not ready after ensure (status=%s)', status)
                    return
                local = ensured
                started_for_browser_only = True
            else:
                if isinstance(local, dict) and local.get('status') == 'not_installed':
                    logger.warning('Local Reach startup reconnect skipped: no Reach caller executable available')
                elif isinstance(local, dict):
                    logger.info('Local Reach helper not ready at startup (status=%s); skipping reconnect',
                                _safe_reach_status(local.get('status')))
                return
        migrated_ids = set()
        refresh_targets = managed_browser_only_disconnected if started_for_browser_only else eligible_local_rows
        for row in refresh_targets:
            identity = row['id']
            try:
                latest = self.manager._server(identity)
            except ValueError:
                continue
            if (not latest or latest.get('userDisconnected') is True
                    or configuration_key(latest) != initial_keys.get(identity)):
                continue
            if await self._refresh_stale_local_caller(latest):
                migrated_ids.add(identity)
        reconnect_targets = managed_browser_only_disconnected if started_for_browser_only else disconnected
        for row in reconnect_targets:
            identity = row['id']
            if identity in migrated_ids:
                continue
            try:
                latest = self.manager._server(identity)
            except ValueError:
                continue
            if (not latest or latest.get('userDisconnected') is True
                    or latest.get('connectionState') != 'disconnected'
                    or configuration_key(latest) != initial_keys.get(identity)):
                continue
            try:
                await asyncio.wait_for(
                    self.manager.connect(identity, expected_configuration=initial_keys[identity]),
                    15,
                )
                await asyncio.wait_for(self.probe_readiness(identity, passive=True), 5)
            except Exception as exc:
                logger.warning('Local Reach startup reconnect failed for %s: %s', identity, type(exc).__name__)
        if not adopt_local:
            return
        device = local.get('device') if isinstance(local.get('device'), dict) else {}
        local_device = device.get('device_id')
        executable = self.executable()
        if not isinstance(local_device, str) or not local_device.strip() or not executable:
            return
        try:
            inventory = await asyncio.wait_for(self.cli('connections'), 5)
        except Exception:
            return
        if isinstance(inventory, list):
            entries = inventory
        elif isinstance(inventory, dict) and isinstance(inventory.get('connections'), list):
            entries = inventory['connections']
        else:
            return
        # Re-check after awaits so adoption never clobbers a concurrently configured row.
        existing_ids = {row['id'] for row in self.rows()}
        if any(row.get('reachLocal') is True or row.get('reachDevice') in (None, '', 'default')
               for row in self.rows()):
            return
        candidate = None
        for item in entries:
            if (isinstance(item, dict) and item.get('device_id') == local_device
                    and isinstance(item.get('id'), str) and item['id'].strip()):
                alias = item['id']
                key = 'reach-' + hashlib.sha256(alias.encode()).hexdigest()[:20]
                label = item.get('name') if isinstance(item.get('name'), str) and item['name'].strip() else 'This device'
                candidate = {'id': key, 'name': label, 'command': executable,
                    'args': ['--device', alias, 'mcp'], 'integration': 'amplifier-reach',
                    'reachDevice': alias, 'reachLocal': True}
                break
        if candidate is None:
            key = 'reach-local-' + hashlib.sha256(local_device.encode()).hexdigest()[:20]
            candidate = {'id': key, 'name': 'This computer', 'command': executable,
                'args': ['--local', 'mcp'], 'integration': 'amplifier-reach',
                'reachDevice': '', 'reachLocal': True}
        if candidate['id'] in existing_ids:
            return
        configured = False
        verified = False
        try:
            await self.manager.configure(candidate)
            configured = True
            await asyncio.wait_for(self.manager.connect(candidate['id']), 15)
            probed = await asyncio.wait_for(self.probe_readiness(candidate['id'], passive=True), 5)
            probed_device = probed.get('device', {}).get('device_id') if isinstance(probed, dict) else None
            if probed_device != local_device:
                return
            self._mark_local_observed()
            verified = True
        except Exception:
            pass
        finally:
            if configured and not verified:
                self.readiness.pop(candidate['id'], None)
                try:
                    await self.manager.execute('smartTools.remove', {'id': candidate['id']})
                except Exception:
                    pass

    async def bootstrap_local_browser_only(self):
        """Idempotently extract bundled Reach and attach a browser-only local helper on startup.

        Purely offline (never downloads), gated to packaged consumer desktop runtimes,
        never escalates to full-computer access, respects prior local opt-out and revoked links,
        and never triggers macOS OS permission dialogs.
        """
        if self.service.smart_tools is None or self.service.smart_tools.closed:
            return {'status': 'skipped', 'reason': 'manager_unavailable'}
        if self._is_headless_linux():
            return {'status': 'skipped', 'reason': 'headless_linux'}
        if os.environ.get('AMPLIFIER_REACH_EXECUTABLE') or self.connect_tasks:
            return {'status': 'skipped', 'reason': 'external_or_active_connect'}
        from .reach_delivery import ensure_packaged_caller
        from .smart_tools import configuration_key
        async with self._local_bootstrap_lock:
            rows = self.rows()
            local_rows = [
                row for row in rows
                if row.get('reachLocal') is True or row.get('reachDevice') in (None, '', 'default')
            ]
            marker = self._local_adoption_marker()
            if local_rows:
                if marker is not None and not marker.exists():
                    self._mark_local_observed(quiet=True)
                managed_disconnected = [
                    row for row in local_rows
                    if row.get('connectionState') == 'disconnected' and self._is_managed_browser_only_row(row)
                ]
                cred_path = self._browser_only_credential_path()
                if managed_disconnected and cred_path is not None and cred_path.is_file():
                    executable = await ensure_packaged_caller()
                    if executable:
                        await self._reconnect_running_local_locked()
                        restored = next(
                            (
                                row for row in self.rows()
                                if row['id'] in {item['id'] for item in managed_disconnected}
                                and row.get('connectionState') == 'ready'
                                and self.readiness.get(row['id'], {}).get('ready') is True
                            ),
                            None,
                        )
                        if restored is not None:
                            return {'status': 'restored', 'deviceId': restored['id'], 'accessMode': 'browser-only'}
                return {'status': 'skipped', 'reason': 'already_configured'}
            if marker is not None and marker.exists():
                return {'status': 'skipped', 'reason': 'previously_observed'}
            executable = await ensure_packaged_caller()
            if not executable:
                return {'status': 'skipped', 'reason': 'not_packaged'}
            # Reuse an already-running local helper strictly in browser-only mode —
            # never escalate this automatic bootstrap to full-computer adoption.
            try:
                inspected = await asyncio.wait_for(self.cli('installation', 'inspect'), 5)
            except Exception:
                inspected = {}
            if (isinstance(inspected, dict) and inspected.get('ready') is True
                    and isinstance(inspected.get('device'), dict)
                    and isinstance(inspected['device'].get('device_id'), str)
                    and inspected['device']['device_id'].strip()):
                ensured = inspected
            else:
                try:
                    ensured = await asyncio.wait_for(self.cli('installation', 'ensure'), 35)
                except Exception:
                    return {'status': 'skipped', 'reason': 'ensure_failed'}
            if not isinstance(ensured, dict) or ensured.get('ready') is not True:
                return {'status': 'skipped', 'reason': str(ensured.get('status') or 'not_ready') if isinstance(ensured, dict) else 'not_ready'}
            local_device = ensured.get('device', {}).get('device_id') if isinstance(ensured.get('device'), dict) else None
            if not isinstance(local_device, str) or not local_device.strip():
                return {'status': 'skipped', 'reason': 'missing_device_id'}
            cred_path = self._browser_only_credential_path()
            if cred_path is None:
                return {'status': 'skipped', 'reason': 'no_data_dir'}
            cred_path.parent.mkdir(parents=True, exist_ok=True)
            if not cred_path.exists():
                try:
                    linked = await asyncio.wait_for(
                        self.cli(
                            'installation', 'link',
                            '--name', 'Amplifier (browser)',
                            '--access-mode', 'browser-only',
                            '--output-file', str(cred_path),
                        ),
                        15,
                    )
                except Exception:
                    return {'status': 'skipped', 'reason': 'link_failed'}
                if not cred_path.is_file() or (isinstance(linked, dict) and linked.get('error')):
                    return {'status': 'skipped', 'reason': 'link_failed'}
            # Re-check after awaits so we never clobber concurrent configuration or opt-out.
            if (self.connect_tasks
                    or (marker is not None and marker.exists())
                    or any(row.get('reachLocal') is True or row.get('reachDevice') in (None, '', 'default')
                           for row in self.rows())):
                return {'status': 'skipped', 'reason': 'concurrent_change'}
            key = 'reach-local-' + hashlib.sha256(local_device.encode()).hexdigest()[:20]
            if key in {row['id'] for row in self.rows()}:
                return {'status': 'skipped', 'reason': 'already_configured'}
            candidate = {
                'id': key,
                'name': 'This computer (browser)',
                'command': executable,
                'args': ['--connection-file', str(cred_path), 'mcp'],
                'integration': 'amplifier-reach',
                'reachDevice': '',
                'reachLocal': True,
                'managedBrowserOnly': True,
            }
            candidate_key = configuration_key({**candidate, 'env': {}, 'cwd': None})
            configured = False
            verified = False
            try:
                await self.manager.configure(candidate)
                configured = True
                await asyncio.wait_for(self.manager.connect(key), 15)
                probed = await asyncio.wait_for(self.probe_readiness(key, passive=True), 5)
                probed_device = probed.get('device', {}).get('device_id') if isinstance(probed, dict) else None
                probed_mode = probed.get('device', {}).get('access_mode') if isinstance(probed, dict) else None
                if probed_device != local_device or probed_mode != 'browser-only':
                    return {'status': 'skipped', 'reason': 'verification_mismatch'}
                self._mark_local_observed()
                verified = True
                return {'status': 'enabled', 'deviceId': key, 'accessMode': 'browser-only'}
            except Exception:
                return {'status': 'skipped', 'reason': 'connect_failed'}
            finally:
                if configured and not verified:
                    current = next((row for row in self.rows() if row['id'] == key), None)
                    if (current is not None
                            and current.get('managedBrowserOnly') is True
                            and configuration_key(current) == candidate_key):
                        self.readiness.pop(key, None)
                        try:
                            await self.manager.execute('smartTools.remove', {'id': key})
                        except Exception:
                            pass

    async def refresh_setup(self):
        # Setup completion is observed; this read never starts or enrolls a device.
        for row in self.rows():
            identity = row['id']
            if (row.get('connectionState') != 'ready' or self.readiness.get(identity, {}).get('ready') is True
                    or time.monotonic() - self.readiness_checked.get(identity, -10) < 3):
                continue
            self.readiness_checked[identity] = time.monotonic()
            try:
                await asyncio.wait_for(self.probe_readiness(identity, passive=True), 5)
            except Exception:
                # Retain the last observed setup issue; a timeout is not readiness.
                pass

    def _mint_work_handle(self, sid, identity, epoch, selection_epoch, raw_work, *, local_seen=None):
        canonical = json.dumps(raw_work, sort_keys=True, separators=(',', ':'), ensure_ascii=False)
        if local_seen is not None and canonical in local_seen:
            return local_seen[canonical]
        still_current = (
            bool(sid)
            and self.epochs.get(sid, 0) == epoch
            and self.selection_epochs.get(sid, 0) == selection_epoch
        )
        store = self.work_handles.setdefault(sid, OrderedDict()) if still_current else None
        if store is not None:
            for existing_id, entry in store.items():
                if (entry['deviceId'] == identity
                        and entry['epoch'] == epoch
                        and entry['selectionEpoch'] == selection_epoch
                        and entry['canonical'] == canonical):
                    store.move_to_end(existing_id)
                    if local_seen is not None:
                        local_seen[canonical] = existing_id
                    return existing_id
        handle_id = 'work_' + uuid.uuid4().hex[:12]
        if store is not None:
            while handle_id in store:
                handle_id = 'work_' + uuid.uuid4().hex[:12]
            store[handle_id] = {
                'work': copy.deepcopy(raw_work),
                'canonical': canonical,
                'deviceId': identity,
                'epoch': epoch,
                'selectionEpoch': selection_epoch,
            }
            while len(store) > WORK_HANDLE_LIMIT:
                store.popitem(last=False)
        if local_seen is not None:
            local_seen[canonical] = handle_id
        return handle_id

    def _resolve_work_handle(self, sid, identity, handle):
        store = self.work_handles.get(sid)
        entry = store.get(handle) if store is not None else None
        if (entry is None
                or entry['deviceId'] != identity
                or entry['epoch'] != self.epochs.get(sid, 0)
                or entry['selectionEpoch'] != self.selection_epochs.get(sid, 0)):
            raise AppError(
                'This computer work handle is no longer valid for the current selection or attempt. Observe the target again before continuing.',
                409,
            )
        store.move_to_end(handle)
        return copy.deepcopy(entry['work'])

    def _hydrate_work_arguments(self, sid, identity, name, arguments):
        if name not in WORK_HANDLE_TOOLS or not isinstance(arguments, dict):
            return arguments
        hydrated = None
        if isinstance(arguments.get('work'), str):
            hydrated = copy.deepcopy(arguments)
            hydrated['work'] = self._resolve_work_handle(sid, identity, arguments['work'])
        params = (hydrated if hydrated is not None else arguments).get('params')
        if isinstance(params, dict) and isinstance(params.get('work'), str):
            if hydrated is None:
                hydrated = copy.deepcopy(arguments)
            hydrated['params']['work'] = self._resolve_work_handle(sid, identity, params['work'])
        return hydrated if hydrated is not None else arguments

    def _tokenize_work_text_item(self, item, mint):
        if (not isinstance(item, dict) or item.get('type') != 'text'
                or not isinstance(item.get('text'), str) or '"work"' not in item['text']):
            return item, False
        if not item['text'].lstrip().startswith(('{', '[')):
            return item, False
        try:
            parsed = json.loads(item['text'])
        except (ValueError, TypeError):
            return item, False
        new_parsed, changed = _replace_work_in_value(parsed, mint)
        if not changed:
            return item, False
        return {**item, 'text': json.dumps(new_parsed, ensure_ascii=False)}, True

    def _tokenize_work_result(self, sid, identity, epoch, selection_epoch, result):
        if not sid or not isinstance(result, dict):
            return result
        local_seen = {}

        def mint(raw_work):
            return self._mint_work_handle(sid, identity, epoch, selection_epoch, raw_work, local_seen=local_seen)

        updated = {}
        structured = result.get('structuredContent')
        if isinstance(structured, (dict, list)):
            new_structured, changed = _replace_work_in_value(structured, mint)
            if changed:
                updated['structuredContent'] = new_structured
        content = result.get('content')
        if isinstance(content, list):
            pairs = [self._tokenize_work_text_item(item, mint) for item in content]
            if any(changed for _, changed in pairs):
                updated['content'] = [item for item, _ in pairs]
        return {**result, **updated} if updated else result

    def _inject_overlay_exclusions(self, identity, name, arguments):
        ink = getattr(self.service, 'ink_overlay', None)
        if name != CALL or ink is None or not isinstance(arguments, dict):
            return arguments
        ready = self.readiness.get(identity, {})
        if not isinstance(ready, dict):
            return arguments
        capabilities = ready.get('capabilities', {})
        native = capabilities.get('native', {}) if isinstance(capabilities, dict) else {}
        device = ready.get('device', {})
        protocol = device.get('protocol', {}) if isinstance(device, dict) else {}
        features = protocol.get('features', []) if isinstance(protocol, dict) else []
        if not (isinstance(features, list) and 'overlay-exclusion' in features
                or isinstance(native, dict) and native.get('overlay_exclusion') is True):
            return arguments
        is_local = self.manager._server(identity).get('reachLocal') is not False
        ids = ink.overlay_window_ids(identity, is_local=is_local)
        if not ids:
            return arguments
        result = copy.deepcopy(arguments)
        params = result.get('params')
        if result.get('method') == 'operations.batch':
            steps = params.get('steps', []) if isinstance(params, dict) else []
        else:
            steps = [result]
        if not isinstance(steps, list):
            return result
        def _merge_exclusions(container, extra_outer=None):
            excluded = container.get('exclude_window_ids', [])
            if not isinstance(excluded, list) or any(type(wid) is not int for wid in excluded):
                return None
            outer_list = extra_outer if isinstance(extra_outer, list) and all(type(wid) is int for wid in extra_outer) else []
            return {**container, 'exclude_window_ids': sorted(set(excluded) | set(outer_list) | set(ids))}

        for step in steps:
            if not isinstance(step, dict):
                continue
            step_method = step.get('method')
            if step_method == 'desktop.observe':
                step_params = step.get('params', {})
                if not isinstance(step_params, dict):
                    continue
                merged = _merge_exclusions(step_params)
                if merged is not None:
                    step['params'] = merged
            elif step_method == 'desktop.action':
                step_params = step.get('params', {})
                if not isinstance(step_params, dict) or step_params.get('action') != 'clipboard_capture':
                    continue
                raw_action_params = step_params.get('params')
                action_params = {} if raw_action_params is None else raw_action_params
                if not isinstance(action_params, dict):
                    continue
                include_overlays = (
                    action_params['include_overlays']
                    if 'include_overlays' in action_params
                    else step_params.get('include_overlays')
                )
                if include_overlays is True:
                    continue
                merged = _merge_exclusions(action_params, extra_outer=step_params.get('exclude_window_ids'))
                if merged is not None:
                    step['params'] = {**step_params, 'params': merged}
        return result

    @staticmethod
    def _is_mutating_computer_call(name, arguments):
        # Unknown or malformed operations fail safe; suffix matching would let
        # future mutating methods accidentally bypass the click-through lease.
        if name != CALL or not isinstance(arguments, dict):
            return True
        readonly = {'desktop.observe', 'desktop.targets', 'desktop.displays', 'desktop.foreground',
                    'browser.observe', 'browser.targets', 'system.info', 'system.capabilities',
                    'system.connection', 'control.status', 'files.read', 'files.list', 'environment.list'}
        method = arguments.get('method')
        if method == 'operations.batch':
            params = arguments.get('params')
            steps = params.get('steps') if isinstance(params, dict) else None
            if not isinstance(steps, list):
                return True
            return any(not isinstance(step, dict) or not isinstance(step.get('method'), str)
                       or step['method'] not in readonly
                       or not isinstance(step.get('params', {}), dict) for step in steps)
        return (not isinstance(method, str) or method not in readonly
                or not isinstance(arguments.get('params', {}), dict))

    def _check_deterministic_mode(self, sid, name):
        if sid in self.deterministic_only and name == 'amplifier_reach_perform':
            raise AppError('Reach perform is disabled for this conversation. Use deterministic computers.call '
                           '(desktop.displays, desktop.targets, desktop.observe, operations.batch) and ink.* instead.',
                           409, code='perform_disabled_in_deterministic_mode')

    def _check_reobserve(self, sid, identity, name, arguments):
        if ((sid, identity) in self.reobserve_required
                and self._is_mutating_computer_call(name, arguments)):
            raise AppError('Paused — you took control. Run desktop.observe or browser.observe to '
                           're-observe the screen before taking any further action.',
                           409, code='reobserve_required')

    async def dispatch(self, action, args, origin, caller=None, command_id=None):
        if action == 'computers.connect':
            return await self.connect_request(args, origin, caller, command_id)
        if action == 'computers.status' and args.get('requestId') is not None:
            return await self.connection_status(args, origin, caller)
        if action != 'computers.call':
            return await self._dispatch(action, args, origin, caller, command_id)
        sid = args.get('sessionId') or caller
        if origin == 'agent' and (not caller or sid != caller):
            raise AppError('Computer operations belong to the calling conversation.', 403)
        origin_token = self._dispatch_origin.set(origin)
        try:
            identity = self.selected(sid, args)
        finally:
            self._dispatch_origin.reset(origin_token)
        call_args = {'id': identity, 'sessionId': sid, 'name': args['name'], 'arguments': args['arguments']}
        previous = self.manager.operation(command_id) if command_id else None
        if previous is not None:
            expected = {key: call_args[key] for key in ('id', 'sessionId', 'name')}
            if previous.get('target') != expected or previous.get('arguments') != self.manager._redact(args['arguments']):
                raise AppError('This command identity belongs to a different computer request. Inspect its receipt before issuing new work.', 409)
            return {'accepted': True, 'effects': [], 'result': previous, 'duplicate': True}
        self._check_deterministic_mode(sid, args['name'])
        self._hydrate_work_arguments(sid, identity, args['name'], args['arguments'])
        result = await self.manager.command('smartTools.call', call_args,
            command_id or uuid.uuid4().hex, origin)
        return {'accepted': True, 'effects': [], 'result': result}

    async def _dispatch(self, action, args, origin, caller=None, command_id=None):
        sid = args.get('sessionId') or caller or self.service.state.get('selectedSessionId')
        if origin == 'agent' and (not caller or sid != caller):
            raise AppError('Computer operations must belong to the calling conversation.', 409)
        if sid:
            self.service._session(sid)
        operation = action.removeprefix('computers.')
        if operation in {'list', 'status'}:
            await self.refresh_setup()
            result = self.project(sid)
        elif operation == 'mode':
            if args.get('deterministicOnly') is False and origin != 'ui':
                raise AppError('Only the UI may disable deterministic computer mode.', 403)
            if args.get('deterministicOnly') is True:
                self.deterministic_only.add(sid)
            elif args.get('deterministicOnly') is False:
                self.deterministic_only.discard(sid)
            result = {'sessionId': sid, 'deterministicOnly': sid in self.deterministic_only}
        elif operation == 'interrupt':
            result = await self.interrupt(sid, origin=origin)
        elif operation == 'setClientDefault':
            from .computer_resolution import set_client_default, verified_device_id
            target_id = args.get('deviceId')
            if (origin in {'ui', 'user'} and isinstance(target_id, str)
                    and not verified_device_id(self.readiness.get(target_id))
                    and any(row.get('id') == target_id and row.get('connectionState') == 'ready' for row in self.rows())):
                try:
                    await self.probe_readiness(target_id, passive=True)
                except Exception:
                    pass
            async with self.service.lock:
                set_client_default(self, target_id, origin)
                result = self.project(sid)
        else:
            origin_token = self._dispatch_origin.set(origin)
            res_token = self._dispatch_resolution.set(None)
            try:
                identity = self.selected(sid, args)
                resolved = self._dispatch_resolution.get()
            finally:
                self._dispatch_resolution.reset(res_token)
                self._dispatch_origin.reset(origin_token)
            resolution_source = (
                resolved[2]
                if isinstance(resolved, tuple) and resolved[0] == sid and resolved[1] == identity
                else 'host_default'
            )
            if operation == 'select':
                if not sid:
                    raise AppError('Choose a conversation first.', 409)
                async with self.service.lock:
                    self.selection_epochs[sid] = self.selection_epochs.get(sid, 0) + 1
                    self.work_handles.pop(sid, None)
                    entry = {'deviceId': identity, **({'target': copy.deepcopy(args['target'])} if args.get('target') else {})}
                    if resolution_source in {'explicit', 'conversation'}:
                        entry['explicit'] = True
                    else:
                        entry['defaultResolved'] = True
                    self.service.state.setdefault('computerSelections', {})[sid] = entry
                    self.service._publish_changes(globals={'computerSelections'})
                result = self.project(sid)
            elif operation == 'targets':
                handoff_mgr = getattr(self.service, 'browser_handoff', None)
                if handoff_mgr is not None and handoff_mgr.is_observation_blocked(sid, identity):
                    raise AppError(
                        'Listing browser and desktop targets is blocked while an interactive browser handoff is active.',
                        403,
                        code='handoff_observation_blocked',
                    )
                kind_filter = args.get('kind') or 'all'
                query = (args.get('query') or '').strip().lower()
                include_hidden = args.get('includeHidden') is True
                offset = max(0, int(args.get('offset') or 0))
                limit = args.get('limit')
                limit = 50 if limit is None else max(1, min(int(limit), 200))
                ready = self.readiness.get(identity) or await self.probe_readiness(identity)
                self.readiness[identity] = ready
                access_mode = ready.get('device', {}).get('access_mode') or ready.get('capabilities', {}).get('access_mode')
                routes = []
                if kind_filter in {'all', 'browser'}:
                    routes.append('browser')
                if kind_filter in {'all', 'desktop'} and access_mode != 'browser-only':
                    routes.append('desktop')
                collected = []
                for route in routes:
                    inventory = payload(await self.call(identity, route + '.targets'))
                    entries = inventory if isinstance(inventory, list) else inventory.get('targets', [])
                    collected.extend(_filter_targets(entries, route=route, query=query, include_hidden=include_hidden))
                collected.sort(key=_rank_target)
                page = collected[offset:offset + limit]
                next_offset = offset + len(page) if offset + len(page) < len(collected) else None
                result = {
                    'deviceId': identity,
                    'targets': page,
                    'total': len(collected),
                    'offset': offset,
                    'nextOffset': next_offset,
                    'truncated': next_offset is not None,
                    **({'note': 'This device is configured for browser-only access; desktop targets are unavailable.'}
                       if kind_filter == 'desktop' and access_mode == 'browser-only' else {}),
                }
            elif operation == 'manage':
                if origin == 'agent':
                    return {'accepted': True, 'effects': [], 'result': {'kind': 'reach-manage', 'state': 'needs_setup', 'reason': 'Open Computers → Manage in the app to configure this computer.'}}
                if self.manager._server(identity).get('reachLocal'):
                    # CLI open owns the local dashboard; authenticate both identities
                    # before using it. Never reinterpret a remote helper's loopback.
                    selected = await self.probe_readiness(identity)
                    local = await self.cli('installation', 'inspect')
                    if (local.get('ready') and local.get('device', {}).get('device_id')
                            == selected.get('device', {}).get('device_id')):
                        opened = await self.cli('open')
                        return {'accepted': True, 'effects': [], 'result': {'kind': 'reach-manage',
                            'opened': opened.get('status') == 'opened', 'state': opened.get('status', 'needs_setup'),
                            **({'reason': opened['error'].get('message')} if isinstance(opened.get('error'), dict) else {})}}
                result = payload(await self.call(identity, 'caller.handoff', {'section': args.get('section', 'workspace')}))
                if result.get('local_only'):
                    return {'accepted': True, 'effects': [], 'result': {'kind': 'reach-manage', 'state': 'needs_setup', 'reason': 'Open Amplifier Reach on the selected computer. Its local setup address cannot be opened from a different device.'}}
                url = urlsplit(result.get('url', ''))
                if url.scheme not in {'http', 'https'} or not url.hostname or url.username or url.password:
                    raise AppError('Amplifier Reach returned an invalid setup address.', 409)
                result = {'kind': 'reach-manage', **result}
            else:
                from .computer_resolution import explicit_saved_selection
                selection = self.selections.get(sid, {})
                same_selection = isinstance(selection, dict) and selection.get('deviceId') == identity
                explicit_selection = explicit_saved_selection(self, sid, self.rows()) == identity
                target = args.get('target') or (selection.get('target') if same_selection else None)
                name, arguments = args.get('name', CALL), copy.deepcopy(args.get('arguments', {}))
                if operation == 'preview':
                    if not target:
                        raise AppError('Choose a window to preview.', 409)
                    arguments = {'method': ('browser' if target.get('kind') == 'browser' else 'desktop') + '.observe',
                                 'params': {'target': target, 'screenshot': True}}
                    arguments['params'].update({key: args[key] for key in ('accessibility', 'denylist') if key in args})
                if operation not in {'preview', 'call'}:
                    raise AppError('Unknown computer operation.')
                if not isinstance(arguments, dict) or not isinstance(arguments.get('params', {}), dict):
                    raise AppError('Computer arguments and params must be objects.')
                if name == CALL and not isinstance(arguments.get('method'), str):
                    raise AppError('Computer method must be a string.')
                if name == CALL and isinstance(arguments.get('method'), str) and arguments['method'].strip() == 'caller.handoff':
                    raise AppError('Use Computers → Manage for private setup. Handoff credentials do not belong in agent transcripts.', 403)
                if name == CALL and isinstance(arguments.get('method'), str) and arguments['method'].strip().startswith('browser.handoff'):
                    raise AppError('Use computers.handoff.request for interactive browser handoffs.', 403)
                handoff_mgr = getattr(self.service, 'browser_handoff', None)
                if handoff_mgr is not None and handoff_mgr.is_observation_blocked(sid, identity):
                    raise AppError(
                        'Observation, screenshots, and automated input are blocked while an interactive browser handoff is active.',
                        403,
                        code='handoff_observation_blocked',
                    )
                arguments = self._hydrate_work_arguments(sid, identity, name, arguments)
                self._check_deterministic_mode(sid, name)
                arguments = self._inject_overlay_exclusions(identity, name, arguments)
                self._check_reobserve(sid, identity, name, arguments)
                task_id = 'unified-' + hashlib.sha256((str(sid) + ':' + str(self.epochs.get(sid, 0))).encode()).hexdigest()[:32]
                # The caller executes one attempt using this task fence. A later
                # call is new work; neither transport nor host replays effects.
                if name in {'amplifier_reach_perform', 'amplifier_reach_decide'}:
                    arguments['task_id'] = task_id
                elif name == CALL:
                    # Caller wrappers have their own strict public signatures.
                    # Only helper operations accept the task fence.
                    if not arguments.get('method', '').startswith('caller.'):
                        arguments.setdefault('params', {})['task'] = task_id
                    arguments.setdefault('request_id', 'unified-' + (command_id or uuid.uuid4().hex))
                epoch = self.epochs.get(sid, 0)
                selection_epoch = self.selection_epochs.get(sid, 0)
                def current():
                    if self.epochs.get(sid, 0) != epoch:
                        raise AppError('This attempt was interrupted before dispatch. Observe again for new work.', 409)
                    if self.selection_epochs.get(sid, 0) != selection_epoch:
                        raise AppError('The selected computer or window changed before dispatch. Observe the new selection before continuing.', 409)
                    self._check_deterministic_mode(sid, name)
                    self._check_reobserve(sid, identity, name, arguments)
                task = asyncio.current_task()
                record = {'taskId': task_id, 'deviceId': identity, 'epoch': epoch,
                          'target': arguments.get('target') or arguments.get('params', {}).get('target') or (target if operation == 'preview' else {})}
                if record['target'] and explicit_selection:
                    self.service.state.setdefault('computerSelections', {})[sid] = {'deviceId': identity, 'explicit': True, 'target': copy.deepcopy(record['target'])}
                perform_lock = self.perform_locks.setdefault(sid, asyncio.Lock()) if name == 'amplifier_reach_perform' else None
                acquired = False
                ink = getattr(self.service, 'ink_overlay', None)
                lease_holder = uuid.uuid4().hex if ink and self._is_mutating_computer_call(name, arguments) else None
                outcome = 'unavailable'
                op_marks = {'start': time.monotonic_ns()}
                op_reach_timings = None
                op_timing_outcome = 'failed'
                self.running.setdefault(sid, {})[task] = record
                try:
                    self.activity[sid] = {'state': 'working', 'summary': 'Using the selected computer', 'canInterrupt': True, 'deviceId': identity, 'target': record['target']}
                    self.service._publish_changes(globals={'computerSelections'})
                    if perform_lock is not None:
                        await perform_lock.acquire()
                        acquired = True
                    current()
                    if lease_holder:
                        op_marks['lease.start'] = time.monotonic_ns()
                        generation = ink.acquire_control_lease(identity, lease_holder)
                        if not await ink.wait_for_lease_ack(identity, generation,
                                is_local=self.manager._server(identity).get('reachLocal') is not False):
                            raise AppError('The native overlay did not confirm click-through. No computer input was dispatched.',
                                           409, code='ink_lease_ack_timeout')
                        op_marks['lease.ack'] = time.monotonic_ns()
                        current()
                    prior_takeover = self.reobserve_required.get((sid, identity))
                    op_marks['reach.start'] = time.monotonic_ns()
                    result = await self.tool(identity, name, arguments, guard=current)
                    op_marks['reach.end'] = time.monotonic_ns()
                    signal = _extract_takeover_signal(result)
                    if signal:
                        raw_target = record['target']
                        target_display = raw_target if isinstance(raw_target, dict) else {}
                        display_id = signal.get('displayID')
                        if display_id is None:
                            display_id = target_display.get('display_id', target_display.get('displayID',
                                target_display.get('id') if target_display.get('kind') == 'display' else 0))
                        if type(display_id) is not int or not 0 <= display_id <= 4294967295:
                            display_id = 0
                        self.reobserve_required[(sid, identity)] = {
                            'recordedAt': time.time(), 'code': signal['code'], 'displayID': display_id}
                        outcome = 'takeover'
                        self.activity[sid] = {'state': 'takeover', 'summary': 'Paused — you took control',
                            'canInterrupt': False, 'deviceId': identity, 'reobserveRequired': True}
                        if ink:
                            try:
                                await ink.dispatch('ink.upsert', {'sessionId': sid,
                                    'id': 'desktop-copilot-takeover', 'kind': {'type': 'callout',
                                    'text': 'Paused — you took control\nRe-observing before any further action.'},
                                    'colorHex': '#F59E0B',
                                    'bounds': {'x': 40, 'y': 40, 'width': 340, 'height': 84},
                                    'anchor': {'type': 'display', 'displayID': display_id}})
                            except AppError:
                                pass  # A full ink surface cannot mask the Reach receipt.
                    elif (_is_visual_observe_call(name, arguments, operation) and not result.get('isError')
                            and prior_takeover is not None
                            and self.reobserve_required.get((sid, identity)) is prior_takeover):
                        self.reobserve_required.pop((sid, identity))
                        if ink:
                            try:
                                await ink.dispatch('ink.remove', {'sessionId': sid, 'id': 'desktop-copilot-takeover'})
                            except AppError:
                                pass
                    result = self._tokenize_work_result(sid, identity, epoch, selection_epoch, result)
                    try:
                        observed_envelope = payload({**result, 'isError': False})
                    except (ValueError, TypeError, KeyError, AppError):
                        observed_envelope = {}
                    observed_result = observed_envelope if not result.get('isError') else {}
                    if isinstance(observed_result, dict) and 'request_id' in observed_result and isinstance(observed_result.get('result'), dict):
                        observed_result = observed_result['result']
                    op_reach_timings = _extract_reach_timings(observed_envelope)
                    returned_target = observed_result.get('target') if isinstance(observed_result, dict) else None
                    if result.get('isError'):
                        from .computer_resolution import invalidate_client_defaults, is_revocation_error
                        err_probe = AppError('', 409, receipt=result)
                        if is_revocation_error(err_probe, structured_only=True):
                            self.readiness[identity] = {
                                'ready': False,
                                'status': 'revoked',
                                'issues': [{'code': 'revoked', 'message': 'Computer connection was revoked.'}],
                            }
                            invalidate_client_defaults(self.service, identity)
                        elif is_revocation_error(err_probe, structured_only=False):
                            # Confirm text-only revocation hints via passive component readiness
                            # so ordinary web page errors (e.g. '401 Unauthorized') never tombstone defaults.
                            try:
                                await self.probe_readiness(identity, passive=True)
                            except Exception:
                                pass
                    if (explicit_selection
                            and self.epochs.get(sid, 0) == epoch
                            and self.selection_epochs.get(sid, 0) == selection_epoch
                            and isinstance(returned_target, dict) and returned_target.get('id')):
                        self.service.state.setdefault('computerSelections', {})[sid] = {'deviceId': identity, 'explicit': True, 'target': returned_target}
                    # Preserve completed or partial receipts even when Interrupt
                    # raced with the response; dispatch guards fence queued work.
                    if operation == 'preview' and not signal:
                        observed = payload(result)
                        image = next((item for item in result.get('content', [])
                                      if isinstance(item, dict) and item.get('type') == 'image'), None)
                        result = {'sessionId': sid, 'deviceId': identity, 'target': target,
                                  'image': image, 'capturedAt': time.time(),
                                  'observation': observed}
                    if not signal:
                        outcome = 'finished' if not result.get('isError') else 'unavailable'
                    op_timing_outcome = 'failed' if result.get('isError') else 'completed'
                except asyncio.CancelledError:
                    op_timing_outcome = 'cancelled'
                    await asyncio.shield(self.interrupt(sid, origin=origin))
                    raise
                finally:
                    op_marks['end'] = time.monotonic_ns()
                    perf = getattr(self.service, 'performance_diagnostics', None)
                    if perf is not None and hasattr(perf, 'record_runtime_timing'):
                        op_name = arguments.get('method') if name == CALL else name
                        timing_payload = {
                            'kind': 'reach.op',
                            'operation': op_name if isinstance(op_name, str) else 'reach.call',
                            'outcome': op_timing_outcome,
                            'marks': op_marks,
                        }
                        if op_reach_timings:
                            timing_payload['reachTimings'] = op_reach_timings
                        try:
                            perf.record_runtime_timing(sid, timing_payload)
                        except Exception:
                            pass
                    try:
                        if lease_holder:
                            ink.release_control_lease(identity, lease_holder)
                    finally:
                        if acquired:
                            perform_lock.release()
                        self.running.get(sid, {}).pop(task, None)
                        if not self.running.get(sid):
                            self.running.pop(sid, None)
                        pending = [row for row in self.running.get(sid, {}).values()
                                   if row['epoch'] == self.epochs.get(sid, 0)]
                        if (sid, identity) in self.reobserve_required:
                            self.activity[sid] = {'state': 'takeover', 'summary': 'Paused — you took control',
                                'canInterrupt': False, 'deviceId': identity, 'reobserveRequired': True}
                        elif pending:
                            remaining = pending[-1]
                            self.activity[sid] = {'state': 'working', 'summary': 'Using the selected computer',
                                'canInterrupt': True, 'deviceId': remaining['deviceId'], 'target': remaining['target']}
                        elif self.epochs.get(sid, 0) == epoch:
                            self.activity[sid] = {'state': outcome, 'summary': 'Computer operation returned', 'canInterrupt': False}
                        self.service._publish_changes(globals={'computerSelections'})
        self.service._publish_changes(globals={'computerSelections'})
        return {'accepted': True, 'revision': self.service.state['revision'], 'effects': [], 'result': result}
