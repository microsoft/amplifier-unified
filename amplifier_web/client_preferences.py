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

This is the host half only. A browser reports and applies values when its client
bundle implements the bridge. Until a browser has reported, ``values`` is null:
host defaults are never presented as that browser's values.
"""
from __future__ import annotations

import copy
import json
import uuid

from .errors import AppError

SCHEMA_VERSION = 1

# Registry of browser-local preference keys, matching the storage contract of the
# shipped client (amplifier-client-web: composer-return.js, chat-reading.js,
# chat-layout.js, dictation.js). ``storageField`` marks one property of a JSON
# object stored under ``storageKey``; otherwise the stored value is the string.
# ``controls`` maps each settings-catalog control ID to its shipped label.
_LAYOUT_KEY = 'amplifier.chat.layout.v1'
_CHAT_WIDTH_CONTROL = {'appearance.chat-width': 'Chat width'}
_START_VALUES = ('layout', 'open', 'closed')

PREFERENCE_SPECS: dict[str, dict] = {
    'enterReturnKey': {
        'label': 'Enter / Return key',
        'controls': {'chat-input.enter-return-key': 'Enter / Return key'},
        'pageId': 'chat-input',
        'storageKey': 'amplifier.composer.returnKey.v1',
        'type': 'enum',
        'values': ('automatic', 'newline', 'send'),
        'default': 'automatic',
        'description': 'Return key behavior: "automatic" (platform default), "newline", or "send".',
    },
    'sendScrollBehavior': {
        'label': 'When sending a message',
        'controls': {'chat-input.when-sending-a-message': 'When sending a message'},
        'pageId': 'chat-input',
        'storageKey': 'amplifier.chat.sendScroll.v1',
        'type': 'enum',
        'values': ('pin', 'follow'),
        'default': 'pin',
        'description': '"pin" stays at the start of the reply; "follow" follows live output.',
    },
    'chatWidth': {
        'label': 'Chat width',
        'controls': _CHAT_WIDTH_CONTROL,
        'pageId': 'appearance',
        'storageKey': _LAYOUT_KEY,
        'storageField': 'widthMode',
        'type': 'enum',
        'values': ('fixed', 'percentage', 'full'),
        'default': 'fixed',
        'description': 'Width mode: "fixed" (maximum pixels), "percentage" of the chat panel, or "full".',
    },
    'chatWidthPercent': {
        'label': 'Chat width percentage',
        'controls': _CHAT_WIDTH_CONTROL,
        'pageId': 'appearance',
        'storageKey': _LAYOUT_KEY,
        'storageField': 'percentage',
        'type': 'integer',
        'minimum': 50,
        'maximum': 100,
        'default': 100,
        'description': 'Chat panel percentage used when chatWidth is "percentage".',
    },
    'chatWidthPixels': {
        'label': 'Chat maximum width (pixels)',
        'controls': _CHAT_WIDTH_CONTROL,
        'pageId': 'appearance',
        'storageKey': _LAYOUT_KEY,
        'storageField': 'width',
        'type': 'integer',
        'minimum': 480,
        'maximum': 2400,
        'default': 960,
        'description': 'Maximum column width in pixels used when chatWidth is "fixed".',
    },
    'navigationStarts': {
        'label': 'Navigation starts',
        'controls': {'appearance.navigation-starts': 'Navigation starts'},
        'pageId': 'appearance',
        'storageKey': _LAYOUT_KEY,
        'storageField': 'navigation',
        'type': 'enum',
        'values': _START_VALUES,
        'default': 'layout',
        'description': 'Navigation in new chats: "layout" (follow layout), "open", or "closed".',
    },
    'canvasStarts': {
        'label': 'Canvas starts',
        'controls': {'appearance.canvas-starts': 'Canvas starts'},
        'pageId': 'appearance',
        'storageKey': _LAYOUT_KEY,
        'storageField': 'canvas',
        'type': 'enum',
        'values': _START_VALUES,
        'default': 'layout',
        'description': 'Canvas in new chats: "layout" (follow layout), "open", or "closed".',
    },
    'dictationVisibility': {
        'label': 'Microphone in the message box',
        'controls': {
            'voice.dictation': 'Dictation',
            'voice.microphone-in-the-message-box': 'Microphone in the message box',
        },
        'pageId': 'voice',
        'storageKey': 'amplifier.dictation.visibility',
        'type': 'enum',
        'values': ('auto', 'show', 'hide'),
        'default': 'auto',
        'description': 'Dictation microphone in the message box: "auto", "show", or "hide".',
    },
}

DEFAULTS: dict[str, object] = {key: spec['default'] for key, spec in PREFERENCE_SPECS.items()}

# Derived from PREFERENCE_SPECS: catalog control ID -> preference keys.
CATALOG_CONTROL_KEYS: dict[str, tuple[str, ...]] = {
    control_id: tuple(key for key, spec in PREFERENCE_SPECS.items() if control_id in spec['controls'])
    for spec in PREFERENCE_SPECS.values()
    for control_id in spec['controls']
}

BRIDGE_NOTE = (
    'Live browser values and updates require client-side preference bridge support; '
    'until this browser reports, its values are unknown.'
)

ACTIONS = frozenset({
    'client.preferences.read',
    'client.preferences.update',
    'client.preferences.report',
})


def _value_schema(spec: dict) -> dict:
    if spec['type'] == 'enum':
        return {'enum': list(spec['values'])}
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
            'panel start states, dictation visibility) for one targeted attached browser client. '
            'Values are null until that browser reports them through client-side bridge support.',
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
            'Fails closed on unknown preference keys, invalid values, unattached/wrong clients, or a browser '
            'that has not reported or has no live connection. Queues a command; storage is confirmed only '
            'by that browser.',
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
            'for the calling signed-in browser client only.',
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
            'catalogIds': list(spec['controls']),
            'pageId': spec['pageId'],
            'storageKey': spec['storageKey'],
            **({'storageField': spec['storageField']} if 'storageField' in spec else {}),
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
            'values': {},  # Only values this browser explicitly reported.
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

    def _live_queues(self, identity: str) -> list:
        """The one eligibility rule for a live browser-state stream.

        Session-only subscriptions never carry browser-wide state, and
        non-browser-reportable streams (Bearer/paired-device) never receive
        clientPreferences, so they count neither for admission nor for delivery.
        """
        reportable = getattr(self.service, 'queue_browser_reportable', {})
        return [
            queue for queue in self.service.queues
            if self.service.queue_clients.get(queue) == identity
            and self.service.queue_sessions.get(queue) is None
            and reportable.get(queue) is not False
        ]

    def _require_connected(self, identity: str) -> None:
        if not self._live_queues(identity):
            raise AppError(
                'The targeted browser client has no live browser-state connection.',
                409,
                code='client_disconnected',
            )

    def _notify_client(self, identity: str) -> None:
        """Invalidate cached snapshot and push an updated state snapshot to the targeted browser's live queue(s)."""
        self.service._client_snapshots.pop(identity, None)
        observed = None
        for queue in self._live_queues(identity):
            if observed is None:
                with self.service.clients.bind(identity):
                    observed = self.service.browser_state(respect_http_context=False)
            if queue.full():
                queue.get_nowait()
            queue.put_nowait(observed)

    def _observed(self, identity: str, keys: list[str] | None = None) -> dict:
        entry = self._entry(identity)
        values = None
        if entry['reported']:
            values = {key: entry['values'].get(key) for key in (keys if keys is not None else PREFERENCE_SPECS)}
        return {
            'schemaVersion': SCHEMA_VERSION,
            'clientId': identity,
            'generation': entry['generation'],
            'reported': entry['reported'],
            'revision': entry['revision'],
            'storageVersion': entry['storageVersion'],
            'values': values,
            'command': copy.deepcopy(entry['command']),
            'lastError': entry['lastError'],
        }

    def read(self, client_id: str | None = None, *, keys: list[str] | None = None) -> dict:
        """Return observed state, schema metadata, and any pending command for one client."""
        identity = self._attached_client(client_id, require_match_bound=True)
        selected_keys = validate_keys(keys)
        connected = bool(self._live_queues(identity))
        observed = self._observed(identity, selected_keys)
        if not observed['reported']:
            availability = 'awaiting_client_report'
        else:
            availability = 'reported_live' if connected else 'reported_disconnected'
        return {
            **observed,
            'connected': connected,
            'availability': availability,
            **({} if observed['reported'] else {'note': BRIDGE_NOTE}),
            'defaults': {key: DEFAULTS[key] for key in (selected_keys if selected_keys is not None else DEFAULTS)},
            'supportedKeys': sorted(PREFERENCE_SPECS),
        }

    def project(self, client_id: str) -> dict | None:
        """Lightweight client-snapshot projection for web clients (never raises for attached clients)."""
        from .live_clients import HTTP_BROWSER_REPORTABLE
        record = self.service.clients.records.get(client_id) or {}
        if record.get('deviceOwner') is not None or HTTP_BROWSER_REPORTABLE.get() is False:
            return None
        return self._observed(client_id)

    def _require_browser_report(self, args: dict, origin: str) -> str:
        """Only the signed-in browser that owns the bound client may report its storage."""
        from .prompt_suggestions import BROWSER
        bound = self.service.clients.current.get()
        browser = BROWSER.get()
        if origin != 'ui' or not bound or not browser or not browser['valid']():
            raise AppError(
                'Storage reports require the originating signed-in browser connection.',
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
        if self.service.clients.records.get(bound, {}).get('deviceOwner') is not None:
            raise AppError(
                'This client belongs to a paired device, not the signed-in browser.',
                403,
                code='client_ownership',
            )
        return bound

    def _apply_report(self, identity: str, args: dict) -> dict:
        reported_values = validate_patch(args.get('values'), require_nonempty=False)
        entry = self._entry(identity)
        generation = args['generation']
        revision = args['revision']
        status = args['status']
        ack_command_id = args.get('commandId')
        error_text = args.get('error')

        if generation < entry['generation']:
            raise AppError(
                'Ignored stale browser preference report from an older client generation.',
                409,
                code='stale_generation',
            )
        # Also applies after a failed observation, so a delayed older report
        # cannot restore readiness.
        if generation == entry['generation'] and revision < entry['revision']:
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
            if generation != command['generation']:
                raise AppError(
                    'Browser preference acknowledgement is from a different client generation than the command.',
                    409,
                    code='stale_command_generation',
                )
            if status == 'stored':
                # Every patched key must be observed in this report. Previously
                # cached values are never evidence that this write happened.
                mismatched = {
                    key: {'expected': expected, 'observed': reported_values.get(key)}
                    for key, expected in command['patch'].items()
                    if reported_values.get(key) != expected
                }
                if mismatched:
                    raise AppError(
                        f'Browser report did not confirm requested preference values: {json.dumps(mismatched, sort_keys=True)}.',
                        409,
                        code='unconfirmed_preference_values',
                    )
                entry['values'].update(reported_values)
                entry['lastError'] = None
            elif status == 'failed':
                entry['lastError'] = error_text or 'The browser refused to store the preference update.'
            else:
                raise AppError(
                    'A command acknowledgement must report status "stored" or "failed".',
                    400,
                    code='invalid_ack_status',
                )
            entry['command'] = None
            acknowledged = True
        else:
            if generation > entry['generation']:
                # A new document: earlier observations and commands are not its own.
                entry.update(values={}, reported=False, command=None)
            if status == 'ready' and reported_values:
                entry['values'].update(reported_values)
                entry['reported'] = True
            else:
                # A failed or empty observation: earlier values no longer describe
                # this browser until it reports successfully again.
                entry.update(values={}, reported=False)
            entry['lastError'] = (
                (error_text or 'Browser local storage is unavailable.') if status == 'failed' else None
            )

        entry['generation'] = generation
        entry['revision'] = revision
        entry['storageVersion'] = args.get('storageVersion')
        return {
            'status': status,
            'stored': status == 'stored' and acknowledged,
            'acknowledged': acknowledged,
        }

    async def dispatch(self, action: str, args: dict, origin: str, command_id: str | None = None) -> dict:
        if action not in ACTIONS:
            raise AppError(f'Unknown browser preference action: {action}.', 400)
        if action == 'client.preferences.read':
            async with self.service.lock:
                result = self.read(args.get('clientId'), keys=args.get('keys'))
                return {'accepted': True, 'result': result, 'effects': []}

        if action == 'client.preferences.report':
            bound = self._require_browser_report(args, origin)
            async with self.service.lock:
                identity = self._attached_client(bound, require_match_bound=True)
                self._require_connected(identity)
                outcome = self._apply_report(identity, args)
                self._notify_client(identity)
                return {
                    'accepted': True,
                    'result': {**self.read(identity), **outcome},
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
                    'This browser has not reported its current local preferences. ' + BRIDGE_NOTE,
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
                    'current': self._observed(identity)['values'],
                    'requested': copy.deepcopy(after),
                },
                'effects': [{'type': 'client.preferences.command', 'clientId': identity, 'command': copy.deepcopy(command)}],
            }
