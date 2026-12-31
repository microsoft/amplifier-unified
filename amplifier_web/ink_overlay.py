"""Conversation answer ink and host-owned control leases, separate from chat state."""
from __future__ import annotations

import asyncio
import copy
from datetime import datetime, timedelta, timezone
import ipaddress
import json
import math
import re
import time
import uuid

from aiohttp import web
from jsonschema import ValidationError, validate

from .action_schema import schema, string
from .errors import AppError


def definitions(schema, string):
    number = {'type': 'number'}
    point = schema({'x': number, 'y': number})
    rect = schema({**point['properties'],
                   'width': {'type': 'number', 'exclusiveMinimum': 0, 'maximum': 32768},
                   'height': {'type': 'number', 'exclusiveMinimum': 0, 'maximum': 32768}})
    color = {'type': 'string', 'pattern': r'^#[0-9a-fA-F]{6}([0-9a-fA-F]{2})?$'}
    integer = {'type': 'integer', 'minimum': 1, 'maximum': 4294967295}
    kind = {'oneOf': [
        schema({'type': {'const': 'callout'}, 'text': string(16000)}),
        schema({'type': {'const': 'box'}, 'label': string(2000)}, ['type']),
        schema({'type': {'const': 'arrow'}, 'from': point, 'to': point, 'label': string(2000)}, ['type', 'from', 'to']),
        schema({'type': {'const': 'freehand'}, 'points': {'type': 'array', 'maxItems': 16384, 'items': point}}),
        schema({'type': {'const': 'marker'},
                'points': {'type': 'array', 'maxItems': 16384, 'items': point},
                'opacity': {'type': 'number', 'exclusiveMinimum': 0, 'maximum': 1}}, ['type', 'points']),
        schema({'type': {'const': 'diagram'}, 'title': string(2000),
                'nodes': {'type': 'array', 'maxItems': 256, 'items': schema({
                    'id': string(200), 'label': string(2000), 'frame': rect, 'colorHex': color},
                    ['id', 'label', 'frame'])},
                'edges': {'type': 'array', 'maxItems': 1024, 'items': schema({
                    'fromNodeID': string(200), 'toNodeID': string(200), 'label': string(2000)},
                    ['fromNodeID', 'toNodeID'])}}, ['type', 'nodes', 'edges']),
    ]}
    anchor = {'oneOf': [
        schema({'type': {'const': 'display'}, 'displayID': {**integer, 'minimum': 0}}),
        schema({'type': {'const': 'window'}, 'windowID': integer,
                'pid': {'type': 'integer', 'minimum': 1, 'maximum': 2147483647},
                'originBounds': rect, 'spaceVisible': {'type': 'boolean'}},
               ['type', 'windowID', 'pid', 'originBounds']),
    ]}
    session = {'sessionId': string(200), 'nativeProject': string(4000)}
    return {
        'ink.list': ('Read this conversation’s answer ink, status and host control lease.', schema(session, ['sessionId'])),
        'ink.upsert': ('Add or replace persistent answer ink in global display points: callout, box, arrow, freehand, marker or diagram. kind and anchor use InkOverlayKit tagged objects; ink never expires.', schema({
            **session, 'id': string(200), 'kind': kind, 'bounds': rect,
            'colorHex': color, 'strokeWidth': {'type': 'number', 'exclusiveMinimum': 0, 'maximum': 256},
            'anchor': anchor, 'anchorStatus': {'enum': ['active', 'stale']}},
            ['sessionId', 'id', 'kind', 'bounds'])),
        'ink.remove': ('Remove one persistent ink item.', schema({**session, 'id': string(200)}, ['sessionId', 'id'])),
        'ink.clear': ('Clear persistent answer ink, leaving the separate status pill unchanged.', schema(session, ['sessionId'])),
        'ink.status': ('Set or clear the separate transient status pill; never removes answer ink.', schema({
            **session, 'text': string(2000), 'level': {'enum': ['info', 'working', 'attention', 'error']},
            'ttlSeconds': {'type': 'number', 'exclusiveMinimum': 0, 'maximum': 86400},
            'clear': {'type': 'boolean'}}, ['sessionId'])),
    }


_DEFINITIONS = definitions(schema, string)


def _normalized(value):
    """Reject non-JSON numbers everywhere; clamp every drawable point."""
    if isinstance(value, float) and not math.isfinite(value):
        raise AppError('Ink coordinates and numbers must be finite.')
    if isinstance(value, dict):
        normalized = {key: _normalized(item) for key, item in value.items()}
        return {key: max(-32768, min(32768, item)) if key in {'x', 'y'} else item
                for key, item in normalized.items()}
    if isinstance(value, list):
        return [_normalized(item) for item in value]
    return value


def _iso(value):
    return value.isoformat(timespec='milliseconds').replace('+00:00', 'Z')


def _bounded_text(value, limit):
    # Only display authored text fields, never stringify tool arguments/details.
    if not isinstance(value, str):
        return ''
    value = value[:4096]
    value = re.sub(r'(?i)\b(authorization\s*:\s*(?:basic|bearer)|bearer)\s+\S+',
                   r'\1 [redacted]', value)
    value = re.sub(r'''(?ix)((?<![\w-])(?:--(?:password|token|api-key|secret|user)|-u)\s+)
                   (?:"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*'|\S+)''', r'\1[redacted]', value)
    value = re.sub(r'''(?ix)((?<![\w-])["']?(?:[\w-]*(?:password|passwd|secret(?:[_-]access)?|token)(?:[_-]key)?
                   |(?:[\w-]+[_-])?api[_-]?key|authorization)["']?\s*[:=]\s*)
                   (?:"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*'|[^\s,;}]+)''',
                   r'\1[redacted]', value)
    value = ''.join(char for char in value if char.isprintable() or char in '\n\t')
    return value.strip()[:limit]


def _approval_summary(value):
    if not isinstance(value, str):
        return ''
    value = value[:4096]
    if value.lstrip().startswith(('{', '[')):
        return 'Review request details in Amplifier'
    # The runtime appends serialized ApprovalRequest.details to its prompt.
    # Keep the authored lead, never the detail/argument block (even non-secrets).
    lead = re.split(r'(?im)(?:\{|^[^\S\n]*\[|\b(?:details|arguments)\s*:)', value, maxsplit=1)[0]
    return _bounded_text(lead, 280)


def _loopback(request):
    from .trusted_proxies import is_proxied
    if is_proxied(request):
        return False
    try:
        addr = ipaddress.ip_address(request.remote)
        return (getattr(addr, 'ipv4_mapped', None) or addr).is_loopback
    except (ValueError, TypeError):
        return request.remote == 'localhost'


class InkOverlayManager:
    def __init__(self, service):
        self.service = service
        self.sessions = {}
        self.overlay_windows: dict[str, tuple[str, list[int], float]] = {}
        self.lease_holders: dict[str, set[str]] = {}
        self._lease_generation: int = 0
        self._device_lease_generations: dict[str, int] = {}
        self._lease_ack_changed = asyncio.Event()
        self._subscribers: dict[asyncio.Queue, dict] = {}
        self.last_active_session_id: str | None = None

    def _state(self, session_id):
        return self.sessions.setdefault(session_id, {'items': {}, 'status': None})

    def overlay_window_ids(self, device_id, *, is_local=False):
        now = time.monotonic()
        for client, (_, _, expires) in list(self.overlay_windows.items()):
            if expires <= now:
                self.overlay_windows.pop(client, None)
        return sorted({wid for device, ids, _ in self.overlay_windows.values()
                       if (is_local if device == 'local' else device == device_id) for wid in ids})

    def disconnect_client(self, client_id):
        self.overlay_windows.pop(client_id, None)
        self._broadcast_leases()
        self._lease_ack_changed.set()

    def disconnect_if_idle(self, client_id):
        if not any(row['client_id'] == client_id for row in self._subscribers.values()):
            self.disconnect_client(client_id)

    def register_windows(self, data):
        current = self.service.clients.current.get()
        if not current or self.service.clients.records.get(current, {}).get('kind') != 'native':
            raise AppError('Attach the native client registering its own overlay windows.', 403, code='ink_client_required')
        try:
            validate(data, schema({
                'windowIds': {'type': 'array', 'maxItems': 64, 'items': {
                    'type': 'integer', 'minimum': 1, 'maximum': 4294967295}},
                'deviceId': string(200)}, ['windowIds', 'deviceId']))
        except ValidationError as exc:
            raise AppError('Supply at most 64 positive overlay window IDs and an explicit deviceId.') from exc
        device = data['deviceId']
        if not device.strip() or device != 'local' and device not in {row['id'] for row in self.service.computers.rows()}:
            raise AppError('deviceId must be "local" or an exact configured computer ID.')
        if any(type(wid) is not int for wid in data['windowIds']):
            raise AppError('Overlay window IDs must be positive integers.')
        ids = sorted(set(data['windowIds']))
        # An empty window list still registers the overlay's device binding.
        self.overlay_windows[current] = (device, ids, time.monotonic() + 120.0)
        self._broadcast_leases()
        self._lease_ack_changed.set()
        return {'overlayWindowIDs': ids}

    def _device_for(self, client_id):
        registration = self.overlay_windows.get(client_id)
        return registration[0] if registration and registration[2] > time.monotonic() else 'local'

    def _lease_active(self, device_id='local'):
        # "local" is a binding to host-local Reach connections, never a remote
        # connection that happens to have that name.
        if device_id == 'local':
            return any(self.lease_holders.get(row['id']) for row in self.service.computers.rows()
                       if row.get('reachLocal') is not False)
        return bool(self.lease_holders.get(device_id))

    @staticmethod
    def _lease_event(subscriber):
        return {'type': 'ink.lease', 'active': subscriber['lease_active'],
                'generation': subscriber['lease_generation']}

    def _broadcast_leases(self, *, generation=None):
        changed = []
        for queue, row in self._subscribers.items():
            active = self._lease_active(self._device_for(row['client_id']))
            if active != row['lease_active']:
                changed.append((queue, row, active))
        if changed and (generation is None or generation <= max(
                row['lease_generation'] for _, row, _ in changed)):
            self._lease_generation += 1
            generation = self._lease_generation
        for queue, subscriber, active in changed:
            subscriber.update(lease_active=active, lease_generation=generation)
            self._enqueue(queue, self._lease_event(subscriber))
        if changed:
            self._lease_ack_changed.set()

    def acquire_control_lease(self, device_id, holder_id):
        holders = self.lease_holders.setdefault(device_id, set())
        if not holders:
            self._lease_generation += 1
            self._device_lease_generations[device_id] = self._lease_generation
        holders.add(holder_id)
        self._broadcast_leases(generation=self._device_lease_generations[device_id])
        return self._device_lease_generations[device_id]

    def release_control_lease(self, device_id, holder_id):
        holders = self.lease_holders.get(device_id)
        if holders is not None:
            holders.discard(holder_id)
            if not holders:
                self.lease_holders.pop(device_id, None)
                self._device_lease_generations.pop(device_id, None)
                self._lease_generation += 1
        self._broadcast_leases(generation=self._lease_generation)

    def acknowledge_lease(self, data):
        client_id = self.service.clients.current.get()
        subscribers = [row for row in self._subscribers.values() if row['client_id'] == client_id]
        if not subscribers:
            raise AppError('Open the native ink stream before acknowledging its lease.', 409)
        generation = data.get('generation') if isinstance(data, dict) else None
        if (type(generation) is not int or generation < 0 or set(data) != {'generation'}
                or generation > max(row['lease_generation'] for row in subscribers)):
            raise AppError('Supply an integer generation received on this native ink stream.')
        for row in subscribers:
            row['ack_generation'] = max(row['ack_generation'], generation)
        self._lease_ack_changed.set()
        return {'acknowledged': True, 'generation': generation}

    async def wait_for_lease_ack(self, device_id, generation, *, is_local=False, timeout=0.5) -> bool:
        deadline = None
        required: dict[asyncio.Queue, int] = {}
        while True:
            self._lease_ack_changed.clear()
            pending = False
            for queue, required_gen in list(required.items()):
                row = self._subscribers.get(queue)
                if row is None:
                    # A native overlay disconnected while its ACK was outstanding:
                    # fail closed for this attempt rather than dispatching unconfirmed input.
                    return False
                if row['ack_generation'] < required_gen:
                    pending = True
            for queue, row in self._subscribers.items():
                if self.service.clients.records.get(row['client_id'], {}).get('kind') != 'native':
                    continue
                device = self._device_for(row['client_id'])
                if not (is_local if device == 'local' else device == device_id):
                    continue
                # Two local Reach connections can share an already-active
                # overlay. Send the newer transition before requiring its ACK.
                if row['lease_generation'] < generation:
                    row['lease_generation'] = generation
                    self._enqueue(queue, self._lease_event(row))
                if row['ack_generation'] < row['lease_generation']:
                    required[queue] = max(required.get(queue, -1), row['lease_generation'])
                    pending = True
            if not pending:
                # No scheduling or timer allocation without attached overlays,
                # or when the current state is already acknowledged.
                return True
            if deadline is None:
                deadline = asyncio.get_running_loop().time() + timeout
            try:
                async with asyncio.timeout_at(deadline):
                    await self._lease_ack_changed.wait()
            except TimeoutError:
                return False

    def _session_for(self, subscriber):
        host_state = getattr(self.service, '_state', self.service.state)
        return subscriber['session_id'] or self.last_active_session_id or self.service.clients.records.get(
            subscriber['client_id'], {}).get('selectedSessionId') or host_state.get(
                'selectedSessionId')

    def subscribe(self, client_id, session_id=None):
        queue = asyncio.Queue(maxsize=64)
        subscriber = {'client_id': client_id, 'session_id': session_id}
        subscriber['resolved_session_id'] = self._session_for(subscriber)
        subscriber['lease_active'] = self._lease_active(self._device_for(client_id))
        subscriber.update(lease_generation=self._lease_generation, ack_generation=-1)
        self._subscribers[queue] = subscriber
        self._lease_ack_changed.set()
        return queue

    def unsubscribe(self, queue):
        subscriber = self._subscribers.pop(queue, None)
        if subscriber:
            self.disconnect_if_idle(subscriber['client_id'])
            self._lease_ack_changed.set()

    @staticmethod
    def _resync(queue):
        # Drop incremental events only in this dedicated queue. The consumer
        # rebuilds from authoritative state when it reads the marker.
        while not queue.empty():
            queue.get_nowait()
        queue.put_nowait({'resync': True})

    def reconcile_client(self, client_id):
        for queue, subscriber in self._subscribers.items():
            if subscriber['client_id'] == client_id:
                sid = self._session_for(subscriber)
                if sid != subscriber['resolved_session_id']:
                    subscriber['resolved_session_id'] = sid
                    self._resync(queue)

    def reconciliation(self, queue):
        self._broadcast_leases()
        subscriber = self._subscribers[queue]
        subscriber['resolved_session_id'] = self._session_for(subscriber)
        state = self.project(subscriber['resolved_session_id'],
                             device_id=self._device_for(subscriber['client_id']))
        subscriber['lease_active'] = state['controlLeaseActive']
        return [self._lease_event(subscriber),
                {'type': 'ink.clear'},
                *({'type': 'ink.upsert', 'item': item} for item in state['items']),
                {'type': 'ink.status', 'status': state['status']},
                {'type': 'ink.approval', 'approval': state['approval']}]

    def _enqueue(self, queue, payload):
        if queue.full():
            self._resync(queue)
        else:
            queue.put_nowait(copy.deepcopy(payload))

    def _broadcast_ink_event(self, payload, session_id=None):
        for queue, subscriber in self._subscribers.items():
            sid = self._session_for(subscriber)
            if sid != subscriber['resolved_session_id']:
                subscriber['resolved_session_id'] = sid
                self._resync(queue)
                continue
            if session_id is not None and sid != session_id:
                continue
            self._enqueue(queue, payload)

    def pending_approval_payload(self, session_id):
        session = next((row for row in self.service.state.get('sessions', [])
                        if row.get('id') == session_id), None)
        if session is None:
            return None
        access = getattr(self.service, 'access_mode', None)
        full = access is not None and access.full(session)

        def auto_eligible(row):
            # Match AccessMode._settle_once's ordinary-tool options predicate.
            options = row.get('options')
            return (full and not row.get('deliveryError') and row.get('requiresHuman') is not True
                    and not row.get('resolutionReason') and row.get('source') != 'external'
                    and isinstance(options, list) and bool(options)
                    and all(isinstance(option, str) for option in options)
                    and set(options).issubset({'allow', 'deny', 'approve', 'reject'})
                    and any(option in options for option in ('allow', 'approve')))

        approval = next((row for row in session.get('approvals', [])
                         if row.get('status') == 'pending' and isinstance(row.get('id'), str)
                         and not row['id'].startswith(('external:', 'capability:', 'provider-handoff:', 'setup-proxy:', 'browser-handoff:',
                                                   'remote-install:'))
                         and (row.get('approvedBy') != 'full-access'
                              or row.get('deliveryError') or row.get('requiresHuman'))
                         and not auto_eligible(row)
                         and row.get('resolutionReason') != 'host_restarted'), None)
        if approval is None:
            return None
        text = {key: value[:4096] if isinstance(value := approval.get(key), str) else value
                for key in ('title', 'tool', 'prompt', 'detail', 'message')}
        tools = getattr(self.service, 'smart_tools', None)
        if tools is not None:
            text = tools._redact(text)
        from .approval_policy import descriptor
        scope = descriptor(self.service, session, approval)
        return {
            'sessionId': session_id, 'id': str(approval['id']),
            'title': _bounded_text(text.get('title') or text.get('tool') or 'Approval required', 120),
            'prompt': _approval_summary(text.get('prompt') or text.get('detail') or text.get('message') or ''),
            'tool': _bounded_text(text['tool'], 80) if isinstance(text.get('tool'), str) and text['tool'].strip() else None,
            'options': ['allow', 'deny'],
            'requestHash': self.service.approval_request_hash(session, approval),
            'approvalScope': scope['key'] if scope is not None else None,
        }

    def notify_approval(self, session_id):
        payload = self.pending_approval_payload(session_id)
        self._broadcast_ink_event({'type': 'ink.approval', 'approval': payload}, session_id)

    def project(self, session_id, *, device_id=None):
        state = self.sessions.get(session_id, {})
        status = state.get('status')
        if status and status.get('expiresAt') and status['expiresAt'] <= _iso(datetime.now(timezone.utc)):
            status = None
        return copy.deepcopy({'sessionId': session_id, 'items': list(state.get('items', {}).values()),
                              'approval': self.pending_approval_payload(session_id),
                              'status': status, 'controlLeaseActive': self._lease_active(
                                  device_id if device_id is not None else self._device_for(
                                      self.service.clients.current.get()))})

    async def dispatch(self, action, args):
        if action not in _DEFINITIONS:
            raise AppError('Unknown ink action.', 404)
        try:
            validate(args, _DEFINITIONS[action][1])
            # Validate before clamping so booleans/strings cannot become points.
            args = _normalized(args)
        except ValidationError as exc:
            raise AppError('Invalid ink request: ' + exc.message) from exc
        sid = args['sessionId']
        self.service._session(sid, hydrate=False)
        if action in {'ink.upsert', 'ink.remove'} and not args['id'].strip():
            raise AppError('Ink item id must not be empty or whitespace.')
        state = self.sessions.get(sid, {'items': {}, 'status': None})
        now = datetime.now(timezone.utc)
        event = None
        if action == 'ink.upsert':
            if args['id'] not in state['items'] and len(state['items']) >= 200:
                raise AppError('A conversation can contain at most 200 ink items.', 409)
            old = state['items'].get(args['id'], {})
            item = {key: args[key] for key in ('id', 'kind', 'bounds')}
            marker = args['kind']['type'] == 'marker'
            item.update(colorHex=args.get('colorHex', '#FACC15' if marker else '#38BDF8'),
                        strokeWidth=args.get('strokeWidth', 18.0 if marker else 2.5),
                        anchor=args.get('anchor', {'type': 'display', 'displayID': 0}),
                        anchorStatus=args.get('anchorStatus', 'active'), createdAt=old.get('createdAt', _iso(now)),
                        updatedAt=_iso(now), ephemeral=False)
            event = {'type': action, 'item': item}
            if len(json.dumps(event).encode('utf-8')) > 200 * 1024:
                raise AppError('Serialized ink item exceeds the 200 KiB event limit.', 409)
            self._state(sid)['items'][item['id']] = item
        elif action == 'ink.remove':
            state['items'].pop(args['id'], None)
            event = {'type': action, 'id': args['id']}
        elif action == 'ink.clear':
            state['items'].clear()
            event = {'type': action}
        elif action == 'ink.status':
            if args.get('clear') is True:
                status = None
            else:
                if not args.get('text'):
                    raise AppError('Supply status text or clear: true.')
                status = {'id': uuid.uuid4().hex, 'text': args['text'], 'level': args.get('level', 'info')}
                if 'ttlSeconds' in args:
                    status['expiresAt'] = _iso(now + timedelta(seconds=args['ttlSeconds']))
            if status is not None or sid in self.sessions:
                self._state(sid)['status'] = status
            event = {'type': action, 'status': status}
        if event:
            if action in {'ink.upsert', 'ink.status'}:
                self.last_active_session_id = sid
            self._broadcast_ink_event(event, sid)
        return {'accepted': True, 'effects': [], 'result': self.project(sid)}


def setup_routes(app, streams):
    service = app['service']
    manager = service.ink_overlay

    def require_client(request):
        client_id = service.clients.current.get()
        if not client_id or not request.headers.get('X-Amplifier-Client'):
            raise AppError('Attach a client and send X-Amplifier-Client.', 400)
        require_native(request, client_id)
        return client_id

    def require_native(request, client_id):
        record = service.clients.records.get(client_id, {})
        if record.get('kind') != 'native' or (request.get('companion_device')
                and record.get('deviceOwner') != request['companion_device']):
            raise AppError('Attach a native client owned by this device.', 403)

    async def windows(request):
        # The application's auth and client_context middleware authenticate and
        # bind this request; a body cannot impersonate a different client.
        require_native(request, service.clients.current.get())
        data = await request.json()
        loopback = _loopback(request)
        if request.get('companion_device') and (not loopback or not isinstance(data, dict)
                                               or data.get('deviceId') != 'local'):
            raise AppError('Paired native overlays must register deviceId "local" from loopback.', 403)
        if isinstance(data, dict) and data.get('deviceId') == 'local' and not loopback:
            raise AppError('Remote native clients must supply an explicit computer deviceId.', 403)
        return web.json_response(manager.register_windows(data))

    async def lease_ack(request):
        require_client(request)
        return web.json_response(manager.acknowledge_lease(await request.json()))

    async def approval_respond(request):
        require_client(request)
        if request.get('companion_device') and not _loopback(request):
            raise AppError('Paired native overlay approvals require loopback.', 403)
        try:
            data = await request.json()
        except (ValueError, UnicodeDecodeError) as exc:
            raise AppError('Supply an approval response JSON object.', 400) from exc
        if (not isinstance(data, dict)
                or set(data) - {'sessionId', 'id', 'decision', 'expectedRequestHash', 'expectedApprovalScope'}
                or any(not isinstance(data.get(key), str) or not data[key].strip()
                       or len(data[key]) > limit for key, limit in (
                           ('sessionId', 200), ('id', 100), ('expectedRequestHash', 64)))
                or not isinstance(data.get('decision'), str)
                or data['decision'] not in {'allow', 'deny', 'approve', 'reject'}
                or 'expectedApprovalScope' in data and (
                    not isinstance(data['expectedApprovalScope'], str)
                    or not data['expectedApprovalScope'].strip() or len(data['expectedApprovalScope']) > 64)):
            raise AppError('Supply sessionId, id, an allow/deny decision and non-empty expectedRequestHash.', 400)
        if data['id'].startswith('external:'):
            raise AppError('Answer external agent choices in chat.', 409)
        if data['id'].startswith('capability:'):
            raise AppError('Review configuration permission requests in Amplifier.', 409)
        if data['id'].startswith('provider-handoff:'):
            raise AppError('Review provider API key handoffs in Amplifier.', 409)
        if data['id'].startswith('setup-proxy:'):
            raise AppError('Review local setup proxy requests in Amplifier.', 409)
        if data['id'].startswith('browser-handoff:'):
            raise AppError('Review interactive browser handoffs in Amplifier.', 409)
        if data['id'].startswith('remote-install:'):
            raise AppError('Review remote install requests in Amplifier.', 409)
        from .approval_policy import descriptor
        from .device_pairing import command_admission, companion_receipt
        session = service._session(data['sessionId'])
        approval = next((row for row in session.get('approvals', []) if row['id'] == data['id']), None)
        if approval is not None and descriptor(service, session, approval) is not None and not data.get('expectedApprovalScope'):
            raise AppError('Supply expectedApprovalScope for this scope-bound request.', 400)
        task = service._task(service.dispatch('approval.respond', data, origin='ui',
                            include_state=False, admission_check=command_admission(request)))
        receipt = await asyncio.shield(task)
        return web.json_response(companion_receipt(receipt) if request.get('companion_device') else receipt)

    async def events(request):
        client_id = require_client(request)
        session_id = request.query.get('sessionId')
        if session_id is not None:
            if not session_id.strip():
                raise AppError('sessionId must not be empty.')
            service._session(session_id, hydrate=False)
        response = web.StreamResponse(headers={'Content-Type': 'text/event-stream',
            'Cache-Control': 'no-cache', 'X-Accel-Buffering': 'no'})
        queue = manager.subscribe(client_id, session_id)
        task = asyncio.current_task()
        streams.add(task)

        async def write(payload):
            await response.write(('event: ' + payload['type'] + '\nid: ink-' + uuid.uuid4().hex
                                  + '\ndata: ' + json.dumps(payload) + '\n\n').encode())

        try:
            await response.prepare(request)
            for payload in manager.reconciliation(queue):
                await write(payload)
            idle_seconds = 0
            while True:
                transport = getattr(request, 'transport', None)
                if transport is not None and transport.is_closing():
                    break
                wait_seconds = 1.0 if transport is not None else 20
                try:
                    payload = await asyncio.wait_for(queue.get(), wait_seconds)
                    idle_seconds = 0
                except TimeoutError:
                    if transport is None:
                        await response.write(b': heartbeat\n\n')
                        continue
                    idle_seconds += 1
                    if transport.is_closing():
                        break
                    if idle_seconds >= 20:
                        await response.write(b': heartbeat\n\n')
                        idle_seconds = 0
                    continue
                for event in manager.reconciliation(queue) if payload.get('resync') else [payload]:
                    await write(event)
        except (ConnectionResetError, asyncio.CancelledError):
            pass
        finally:
            streams.discard(task)
            manager.unsubscribe(queue)
        return response

    app.router.add_post('/api/ink/windows', windows)
    app.router.add_post('/api/ink/lease-ack', lease_ack)
    app.router.add_post('/api/ink/approval-respond', approval_respond)
    app.router.add_get('/api/ink/events', events)