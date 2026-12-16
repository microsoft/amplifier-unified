"""Conversation answer ink and host-owned control leases, separate from chat state."""
from __future__ import annotations

import copy
from datetime import datetime, timedelta, timezone
import math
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
        'ink.list': ('Read this conversation’s answer ink, status, control lease and native overlay window IDs.', schema(session, ['sessionId'])),
        'ink.upsert': ('Add or replace persistent answer ink in global display points. kind and anchor use InkOverlayKit tagged objects; ink never expires.', schema({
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
        'ink.windows': ('Register this attached native client’s current overlay windows for capture exclusion; send an empty list to unregister.', schema({
            **session, 'windowIds': {'type': 'array', 'maxItems': 64, 'items': integer},
            'deviceId': string(200), 'clientId': string(100)}, ['sessionId', 'windowIds'])),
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


class InkOverlayManager:
    def __init__(self, service):
        self.service = service
        self.sessions = {}
        self.overlay_windows: dict[str, tuple[str | None, list[int]]] = {}

    def _state(self, session_id):
        return self.sessions.setdefault(session_id, {
            'items': {}, 'status': None, 'control_lease_active': False, 'lease_holders': set()})

    def overlay_window_ids(self, device_id=None):
        return sorted({wid for device, ids in self.overlay_windows.values()
                       if device_id is None or device in (None, device_id) for wid in ids})

    def disconnect_client(self, client_id):
        self.overlay_windows.pop(client_id, None)

    def register_windows(self, data, client_id=None):
        current = self.service.clients.current.get()
        if not current or client_id not in (None, current):
            raise AppError('Attach the native client registering its own overlay windows.', 403, code='ink_client_required')
        spec = _DEFINITIONS['ink.windows'][1]['properties']
        try:
            validate(data, schema({key: spec[key] for key in ('windowIds', 'deviceId')}, ['windowIds']))
        except ValidationError as exc:
            raise AppError('Supply at most 64 positive overlay window IDs and an optional deviceId.') from exc
        if any(type(wid) is not int for wid in data['windowIds']):
            raise AppError('Overlay window IDs must be positive integers.')
        ids = sorted(set(data['windowIds']))
        if ids:
            self.overlay_windows[current] = (data.get('deviceId'), ids)
        else:
            self.disconnect_client(current)
        return {'overlayWindowIDs': ids}

    def _lease_changed(self, session_id, state):
        active = bool(state['lease_holders'])
        if state['control_lease_active'] != active:
            state['control_lease_active'] = active
            self._broadcast_ink_event('ink.lease', {'type': 'ink.lease', 'active': active}, session_id)

    def acquire_control_lease(self, session_id, holder_id):
        state = self._state(session_id)
        state['lease_holders'].add(holder_id)
        self._lease_changed(session_id, state)

    def release_control_lease(self, session_id, holder_id):
        state = self._state(session_id)
        state['lease_holders'].discard(holder_id)
        self._lease_changed(session_id, state)

    def clear_control_leases(self, session_id):
        state = self._state(session_id)
        state['lease_holders'].clear()
        self._lease_changed(session_id, state)

    def _broadcast_ink_event(self, event_type, payload, session_id=None):
        message = {'inkEvent': {'event': event_type, 'id': 'ink-' + uuid.uuid4().hex,
                               'sessionId': session_id, 'data': copy.deepcopy(payload)}}
        for queue in self.service.queues:
            # Versioned session readers accept snapshots only. Ink uses the
            # browser/native event stream, bound to the client's displayed chat.
            if self.service.queue_sessions.get(queue) is not None:
                continue
            client_id = self.service.queue_clients.get(queue)
            record = self.service.clients.records.get(client_id, {})
            if not client_id or (session_id is not None and record.get('selectedSessionId') != session_id):
                continue
            if queue.full():
                queue.get_nowait()
            queue.put_nowait(message)

    def project(self, session_id):
        state = self.sessions.get(session_id, {})
        status = state.get('status')
        if status and status.get('expiresAt') and status['expiresAt'] <= _iso(datetime.now(timezone.utc)):
            status = None
        return copy.deepcopy({'sessionId': session_id, 'items': list(state.get('items', {}).values()),
                              'status': status, 'controlLeaseActive': state.get('control_lease_active', False),
                              'overlayWindowIDs': self.overlay_window_ids()})

    async def dispatch(self, action, args):
        try:
            validate(args, _DEFINITIONS[action][1])
            # Validate before clamping so booleans/strings cannot become points.
            args = _normalized(args)
        except ValidationError as exc:
            raise AppError('Invalid ink request: ' + exc.message) from exc
        sid = args['sessionId']
        self.service._session(sid)
        state = self._state(sid)
        now = datetime.now(timezone.utc)
        event = None
        if action == 'ink.windows':
            return {'accepted': True, 'effects': [], 'result': self.register_windows(
                {key: args[key] for key in ('windowIds', 'deviceId') if key in args}, args.get('clientId'))}
        if action == 'ink.upsert':
            old = state['items'].get(args['id'], {})
            item = {key: args[key] for key in ('id', 'kind', 'bounds')}
            item.update(colorHex=args.get('colorHex', '#38BDF8'), strokeWidth=args.get('strokeWidth', 2.5),
                        anchor=args.get('anchor', {'type': 'display', 'displayID': 0}),
                        anchorStatus=args.get('anchorStatus', 'active'), createdAt=old.get('createdAt', _iso(now)),
                        updatedAt=_iso(now), ephemeral=False)
            state['items'][item['id']] = item
            event = {'type': action, 'item': item}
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
            state['status'] = status
            event = {'type': action, 'status': status}
        if event:
            self._broadcast_ink_event(action, event, sid)
        return {'accepted': True, 'effects': [], 'result': self.project(sid)}


def setup_routes(app):
    service = app['service']

    async def windows(request):
        # The application's auth and client_context middleware authenticate and
        # bind this request; a body cannot impersonate a different client.
        return web.json_response(service.ink_overlay.register_windows(await request.json()))

    app.router.add_post('/api/ink/windows', windows)