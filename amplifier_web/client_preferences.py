"""Generic host-side browser-local preference bridge.

Browser-local preferences live in each browser's localStorage (not shared host
settings). This module provides an explicit host-side bridge mirroring the
admission/acknowledgement boundary used by ``appearance_preferences.py``:

- Browsers report their observed localStorage values via
  ``client.preferences.report``.
- Agents and UI read current per-client values via ``client.preferences.read``
  (targeting an explicit attached client or the bound client; fail-closed on
  unattached, detached, or mismatched clients).
- Agents and UI request changes via ``client.preferences.update`` with CAS
  revision checking, strict preference-key/value schema validation, and
  explicit fail-closed refusal on unknown keys, invalid values, or
  unattached/wrong clients.
- Queued changes are recorded as pending client commands until acknowledged by
  the exact targeted browser via ``client.preferences.report``.
"""
from __future__ import annotations

import copy
import json
import uuid

from .errors import AppError

SCHEMA_VERSION = 1

# Authoritative registry of browser-local preference keys and their storage
# contracts, matching shipped client settings controls.
PREFERENCE_SPECS: dict[str, dict] = {
    'enterReturnKey': {
        'label': 'Enter / Return key',
        'catalogId': 'chat-input.enter-return-key',
        'pageId': 'chat-input',
        'storageKey': 'amplifier.chat.return.v1',
        'type': 'enum',
        'values': ('send', 'newline'),
        'default': 'send',
        'description': 'Whether Enter sends the message ("send") or inserts a new line ("newline").',
    },
    'sendScrollBehavior': {
        'label': 'When sending a message',
        'catalogId': 'chat-input.when-sending-a-message',
        'pageId': 'chat-input',
        'storageKey': 'amplifier.chat.sendScroll.v1',
        'type': 'enum',
        'values': ('bottom', 'top'),
        'default': 'bottom',
        'description': 'Scroll position when sending a message ("bottom" or "top").',
    },
    'chatWidth': {
        'label': 'Chat width',
        'catalogId': 'appearance.chat-width',
        'pageId': 'appearance',
        'storageKey': 'amplifier.chat.layout.v1',
        'type': 'enum',
        'values': ('normal', 'full', 'custom'),
        'default': 'normal',
        'description': 'Reading width mode for the chat column ("normal", "full", or "custom").',
    },
    'chatWidthPercent': {
        'label': 'Chat width percentage',
        'catalogId': 'appearance.chat-width',
        'pageId': 'appearance',
        'storageKey': 'amplifier.chat.layout.v1',
        'type': 'integer',
        'minimum': 45,
        'maximum': 100,
        'default': 72,
        'description': 'Custom chat column width percentage (45-100) when chatWidth is "custom".',
    },
    'navigationStarts': {
        'label': 'Navigation starts',
        'catalogId': 'appearance.navigation-starts',
        'pageId': 'appearance',
        'storageKey': 'amplifier.chat.layout.v1',
        'type': 'enum',
        'values': ('expanded', 'collapsed'),
        'default': 'expanded',
        'description': 'Initial navigation sidebar state for this browser ("expanded" or "collapsed").',
    },
    'canvasStarts': {
        'label': 'Canvas starts',
        'catalogId': 'appearance.canvas-starts',
        'pageId': 'appearance',
        'storageKey': 'amplifier.chat.layout.v1',
        'type': 'enum',
        'values': ('auto', 'closed'),
        'default': 'auto',
        'description': 'Initial canvas pane behavior for this browser ("auto" or "closed").',
    },
    'dictationEnabled': {
        'label': 'Dictation',
        'catalogId': 'voice.dictation',
        'pageId': 'voice',
        'storageKey': 'amplifier.dictation.visibility',
        'type': 'boolean',
        'default': True,
        'description': 'Whether browser dictation support is enabled in this browser.',
    },
    'microphoneInComposer': {
        'label': 'Microphone in the message box',
        'catalogId': 'voice.microphone-in-the-message-box',
        'pageId': 'voice',
        'storageKey': 'amplifier.dictation.visibility',
        'type': 'boolean',
        'default': True,
        'description': 'Whether the microphone dictation button is shown in the message composer.',
    },
}

DEFAULTS: dict[str, object] = {key: spec['default'] for key, spec in PREFERENCE_SPECS.items()}

CATALOG_CONTROL_KEYS: dict[str, tuple[str, ...]] = {
    'chat-input.enter-return-key': ('enterReturnKey',),
    'chat-input.when-sending-a-message': ('sendScrollBehavior',),
    'appearance.chat-width': ('chatWidth', 'chatWidthPercent'),
    'appearance.navigation-starts': ('navigationStarts',),
    'appearance.canvas-starts': ('canvasStarts',),
    'voice.dictation': ('dictationEnabled',),
    'voice.microphone-in-the-message-box': ('microphoneInComposer',),
}

ACTIONS = frozenset({
    'client.preferences.read',
    'client.preferences.update',
    'client.preferences.report',
})


def _value_schema(spec: dict) -> dict:
    if spec['type'] == 'enum':
        return {'enum': list(spec['values'])}
    if spec['type'] == 'boolean':
        return {'type': 'boolean'}
    if spec['type'] == 'integer':
        return {'type': 'integer', 'minimum': spec['minimum'], 'maximum': spec['maximum']}
    return {'type': 'string'}


def _patch_schema() -> dict:
    return {
        'type': 'object',
        'additionalProperties': False,
        'minProperties': 1,
        'properties': {key: _value_schema(spec) for key, spec in PREFERENCE_SPECS.items()},
    }


def definitions(schema, string) -> dict[str, tuple[str, dict]]:
    values_schema = {
        'type': 'object',
        'additionalProperties': False,
        'properties': {key: _value_schema(spec) for key, spec in PREFERENCE_SPECS.items()},
    }
    return {
        'client.preferences.read': (
            'Read observed browser-local preferences (Enter/Return key, send-scroll behavior, chat width, '
            'panel start states, dictation visibility) for one targeted attached browser client.',
            schema({
                'clientId': string(120),
                'keys': {
                    'type': 'array',
                    'maxItems': len(PREFERENCE_SPECS),
                    'items': {'enum': sorted(PREFERENCE_SPECS)},
                },
            }, []),
        ),
        'client.preferences.update': (
            'Request a browser-local preference update (Enter/Return key, send-scroll behavior, chat width, '
            'panel start states, dictation visibility) for one targeted attached browser client. '
            'Fails closed on unknown preference keys, invalid values, or unattached/wrong clients.',
            schema({
                'clientId': string(120),
                'patch': _patch_schema(),
                'expectedRevision': {'type': 'integer', 'minimum': 0},
                'expectedStorageVersion': {'type': ['string', 'null'], 'maxLength': 200},
                'generation': {'type': 'integer', 'minimum': 0},
            }, ['patch']),
        ),
        'client.preferences.report': (
            'Report the browser-observed localStorage preference values and acknowledge queued updates '
            'for the calling browser client.',
            schema({
                'clientId': string(120),
                'generation': {'type': 'integer', 'minimum': 0},
                'revision': {'type': 'integer', 'minimum': 0},
                'storageVersion': {'type': ['string', 'null'], 'maxLength': 200},
                'values': values_schema,
                'commandId': {'type': ['string', 'null'], 'maxLength': 120},
                'status': {'enum': ['ready', 'stored', 'failed']},
                'error': {'type': ['string', 'null'], 'maxLength': 400},
            }, ['generation', 'revision', 'values', 'status']),
        ),
    }


def validate_patch(patch, *, require_nonempty: bool = True) -> dict[str, object]:
    """Validate browser-local preference keys and values strictly (fail-closed)."""
    if not isinstance(patch, dict):
        raise AppError('Browser preference patch must be an object.', 400, code='invalid_preference_patch')
    if require_nonempty and not patch:
        raise AppError('Choose at least one browser preference to update.', 400, code='empty_preference_patch')
    unknown = sorted(set(patch) - set(PREFERENCE_SPECS))
    if unknown:
        raise AppError(
            f'Unknown browser preference key(s): {", ".join(unknown)}.',
            400,
            code='unknown_preference_key',
        )
    validated: dict[str, object] = {}
    for key, value in patch.items():
        spec = PREFERENCE_SPECS[key]
        kind = spec['type']
        if kind == 'enum':
            if not isinstance(value, str) or value not in spec['values']:
                allowed = ', '.join(spec['values'])
                raise AppError(
                    f'Preference "{key}" must be one of: {allowed}.',
                    400,
                    code='invalid_preference_value',
                )
        elif kind == 'boolean':
            if not isinstance(value, bool):
                raise AppError(
                    f'Preference "{key}" must be a boolean.',
                    400,
                    code='invalid_preference_value',
                )
        elif kind == 'integer':
            if isinstance(value, bool) or not isinstance(value, int) or not (spec['minimum'] <= value <= spec['maximum']):
                raise AppError(
                    f'Preference "{key}" must be an integer between {spec["minimum"]} and {spec["maximum"]}.',
                    400,
                    code='invalid_preference_value',
                )
        validated[key] = value
    return validated


def validate_keys(keys) -> list[str] | None:
    if keys is None:
        return None
    if not isinstance(keys, list) or not all(isinstance(item, str) for item in keys):
        raise AppError('Preference keys filter must be a list of preference key names.', 400, code='invalid_preference_key')
    unknown = sorted(set(keys) - set(PREFERENCE_SPECS))
    if unknown:
        raise AppError(
            f'Unknown browser preference key(s): {", ".join(unknown)}.',
            400,
            code='unknown_preference_key',
        )
    return list(dict.fromkeys(keys))


def preference_catalog_metadata() -> dict[str, dict]:
    """Return read-only descriptor metadata for all supported browser-local preference keys."""
    return {
        key: {
            'label': spec['label'],
            'catalogId': spec['catalogId'],
            'pageId': spec['pageId'],
            'storageKey': spec['storageKey'],
            'type': spec['type'],
            **({'values': list(spec['values'])} if 'values' in spec else {}),
            **({'minimum': spec['minimum'], 'maximum': spec['maximum']} if spec['type'] == 'integer' else {}),
            'default': spec['default'],
        }
        for key, spec in PREFERENCE_SPECS.items()
    }


class ClientPreferences:
    """Host-side coordinator for per-browser localStorage preferences."""

    def __init__(self, service):
        self.service = service
        self._clients: dict[str, dict] = {}

    def _entry(self, identity: str) -> dict:
        return self._clients.setdefault(identity, {
            'generation': 0,
            'reported': False,
            'revision': 0,
            'storageVersion': None,
            'values': copy.deepcopy(DEFAULTS),
            'command': None,
            'lastError': None,
        })

    def _attached_client(self, requested_client_id: str | None, *, require_match_bound: bool = True) -> str:
        """Resolve and verify one exact attached web browser client; fail closed otherwise."""
        bound = self.service.clients.current.get()
        if requested_client_id is not None:
            if not isinstance(requested_client_id, str) or not requested_client_id.strip():
                raise AppError('Choose a valid attached browser client.', 400, code='client_required')
            if require_match_bound and bound is not None and requested_client_id != bound:
                raise AppError(
                    'Browser preference request targets a different client than the bound browser.',
                    409,
                    code='client_mismatch',
                )
            identity = requested_client_id
        else:
            identity = bound
        if not identity:
            raise AppError(
                'Choose an explicit attached browser client for browser-local preferences.',
                409,
                code='client_required',
            )
        record = self.service.clients.records.get(identity)
        if not record:
            raise AppError(
                'The requested browser client is not attached to this host.',
                409,
                code='client_unattached',
            )
        if record.get('kind') != 'web':
            raise AppError(
                'Browser-local preferences are only supported on attached web browser clients.',
                409,
                code='unsupported_client_kind',
            )
        return identity

    def _require_connected(self, identity: str) -> None:
        """Ensure the targeted browser client currently has a live SSE/state subscription."""
        if identity not in self.service.queue_clients.values():
            raise AppError(
                'The targeted browser client is not currently connected; no local storage command was issued.',
                409,
                code='client_disconnected',
            )

    def _notify_client(self, identity: str) -> None:
        """Invalidate cached snapshot and push an updated state snapshot to the targeted browser's live queue(s)."""
        self.service._client_snapshots.pop(identity, None)
        observed = None
        for queue in self.service.queues:
            if self.service.queue_sessions.get(queue) is not None:
                continue
            if self.service.queue_clients.get(queue) != identity:
                continue
            if observed is None:
                with self.service.clients.bind(identity):
                    observed = self.service.browser_state()
            if queue.full():
                queue.get_nowait()
            queue.put_nowait(observed)

    def read(self, client_id: str | None = None, *, keys: list[str] | None = None) -> dict:
        """Return observed state, schema metadata, and any pending command for one client."""
        identity = self._attached_client(client_id, require_match_bound=True)
        selected_keys = validate_keys(keys)
        entry = self._entry(identity)
        values = copy.deepcopy(entry['values'])
        if selected_keys is not None:
            values = {k: values[k] for k in selected_keys}
        return {
            'schemaVersion': SCHEMA_VERSION,
            'clientId': identity,
            'generation': entry['generation'],
            'reported': entry['reported'],
            'revision': entry['revision'],
            'storageVersion': entry['storageVersion'],
            'values': values,
            'defaults': copy.deepcopy(DEFAULTS if selected_keys is None else {k: DEFAULTS[k] for k in selected_keys}),
            'command': copy.deepcopy(entry['command']),
            'lastError': entry['lastError'],
            'supportedKeys': sorted(PREFERENCE_SPECS),
        }

    def project(self, client_id: str) -> dict:
        """Lightweight client-snapshot projection for web clients (never raises for attached clients)."""
        entry = self._entry(client_id)
        return {
            'schemaVersion': SCHEMA_VERSION,
            'clientId': client_id,
            'generation': entry['generation'],
            'reported': entry['reported'],
            'revision': entry['revision'],
            'storageVersion': entry['storageVersion'],
            'values': copy.deepcopy(entry['values']),
            'command': copy.deepcopy(entry['command']),
            'lastError': entry['lastError'],
        }

    async def dispatch(self, action: str, args: dict, origin: str, command_id: str | None = None) -> dict:
        if action not in ACTIONS:
            raise AppError(f'Unknown browser preference action: {action}.', 400)
        if action == 'client.preferences.read':
            async with self.service.lock:
                result = self.read(args.get('clientId'), keys=args.get('keys'))
                return {'accepted': True, 'result': result, 'effects': []}

        if action == 'client.preferences.report':
            bound = self.service.clients.current.get()
            if not bound or origin != 'ui':
                raise AppError(
                    'Storage reports require the originating browser connection.',
                    403,
                    code='browser_report_only',
                )
            requested = args.get('clientId')
            if requested is not None and requested != bound:
                raise AppError(
                    'Storage report targets a different client than the bound browser connection.',
                    403,
                    code='client_mismatch',
                )
            async with self.service.lock:
                identity = self._attached_client(bound, require_match_bound=True)
                reported_values = validate_patch(args.get('values'), require_nonempty=False)
                entry = self._entry(identity)
                generation = args['generation']
                revision = args['revision']
                storage_version = args.get('storageVersion')
                status = args['status']
                ack_command_id = args.get('commandId')
                error_text = args.get('error')

                if generation < entry['generation']:
                    raise AppError(
                        'Ignored stale browser preference report from an older client generation.',
                        409,
                        code='stale_generation',
                    )
                if generation == entry['generation'] and entry['reported'] and revision < entry['revision']:
                    raise AppError(
                        'Ignored stale browser preference report from an older revision.',
                        409,
                        code='stale_revision',
                    )

                command = entry['command']
                acknowledged = False
                if ack_command_id is not None:
                    if command is None or command['id'] != ack_command_id:
                        raise AppError(
                            'Browser preference acknowledgement does not match any pending command for this client.',
                            409,
                            code='unknown_command_ack',
                        )
                    if status == 'stored':
                        # Verify reported values actually include the requested patch.
                        merged = {**entry['values'], **reported_values}
                        mismatched = {
                            k: {'expected': expected, 'observed': merged.get(k)}
                            for k, expected in command['patch'].items()
                            if merged.get(k) != expected
                        }
                        if mismatched:
                            raise AppError(
                                f'Browser report did not confirm requested preference values: {json.dumps(mismatched, sort_keys=True)}.',
                                409,
                                code='unconfirmed_preference_values',
                            )
                        entry['values'] = {**DEFAULTS, **entry['values'], **reported_values}
                        entry['command'] = None
                        entry['lastError'] = None
                        acknowledged = True
                    elif status == 'failed':
                        entry['command'] = None
                        entry['lastError'] = error_text or 'The browser refused to store the preference update.'
                        acknowledged = True
                    else:
                        raise AppError(
                            'A command acknowledgement must report status "stored" or "failed".',
                            400,
                            code='invalid_ack_status',
                        )
                else:
                    if status == 'failed':
                        entry['lastError'] = error_text or 'Browser local storage is unavailable.'
                    else:
                        entry['values'] = {**DEFAULTS, **entry['values'], **reported_values}
                        entry['lastError'] = None
                        if generation > entry['generation']:
                            entry['command'] = None

                entry['generation'] = generation
                entry['revision'] = revision
                entry['storageVersion'] = storage_version
                entry['reported'] = True
                self._notify_client(identity)
                return {
                    'accepted': True,
                    'result': {
                        **self.read(identity),
                        'status': status,
                        'stored': status == 'stored' and acknowledged,
                        'acknowledged': acknowledged,
                    },
                    'effects': [],
                }

        # client.preferences.update
        async with self.service.lock:
            identity = self._attached_client(args.get('clientId'), require_match_bound=True)
            self._require_connected(identity)
            patch = validate_patch(args.get('patch'), require_nonempty=True)
            entry = self._entry(identity)

            if not entry['reported']:
                raise AppError(
                    'This browser has not reported its current local preferences yet. Wait for the browser to attach and report before updating.',
                    409,
                    code='client_preferences_unreported',
                )
            if entry['command'] is not None:
                raise AppError(
                    'A browser preference update is already pending storage acknowledgement on this client.',
                    409,
                    code='preference_update_pending',
                )
            if 'generation' in args and args['generation'] != entry['generation']:
                raise AppError(
                    'The targeted browser reloaded since preferences were read. Read current preferences and retry.',
                    409,
                    code='stale_generation',
                )
            if 'expectedRevision' in args and args['expectedRevision'] != entry['revision']:
                raise AppError(
                    'Browser preferences changed since they were read. Refresh and retry.',
                    409,
                    code='stale_revision',
                )
            if 'expectedStorageVersion' in args and args['expectedStorageVersion'] != entry['storageVersion']:
                raise AppError(
                    'Browser local storage changed since preferences were read. Refresh and retry.',
                    409,
                    code='stale_storage_version',
                )

            after = {**entry['values'], **patch}
            cmd_id = command_id or uuid.uuid4().hex
            command = {
                'id': cmd_id,
                'clientId': identity,
                'generation': entry['generation'],
                'expectedRevision': entry['revision'],
                'expectedStorageVersion': entry['storageVersion'],
                'patch': copy.deepcopy(patch),
                'after': copy.deepcopy(after),
                'storageKeys': sorted({PREFERENCE_SPECS[k]['storageKey'] for k in patch}),
            }
            entry['command'] = command
            entry['lastError'] = None
            self._notify_client(identity)
            return {
                'accepted': True,
                'result': {
                    'clientId': identity,
                    'status': 'awaiting-storage',
                    'stored': False,
                    'activated': False,
                    'command': copy.deepcopy(command),
                    'current': copy.deepcopy(entry['values']),
                    'requested': copy.deepcopy(after),
                },
                'effects': [{'type': 'client.preferences.command', 'clientId': identity, 'command': copy.deepcopy(command)}],
            }
