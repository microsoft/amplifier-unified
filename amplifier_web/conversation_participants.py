"""Canonical participant model and execution-session identity helpers.

Unifies native Amplifier sessions, direct external ACP conversations, shared
external rooms, and mixed multi-participant conversations behind one
``participants[]`` projection while keeping conversation identity
(``session['id']``) cleanly decoupled from per-participant execution session IDs
(Foundation runtime session IDs or remote ACP session IDs).

All readers use ``dict.get`` so projecting a ``ColdRecord`` never triggers cold
body hydration.
"""
from __future__ import annotations

from .participant_capabilities import (
    EXTERNAL_DIRECT_CAPABILITIES,
    EXTERNAL_SHARED_CAPABILITIES,
    NATIVE_CAPABILITIES,
    ParticipantCapabilities,
)

NATIVE_PARTICIPANT_KIND = 'native-amplifier'
EXTERNAL_PARTICIPANT_KIND = 'external-acp'
PARTICIPANT_KINDS = frozenset({NATIVE_PARTICIPANT_KIND, EXTERNAL_PARTICIPANT_KIND})
LOCAL_PARTICIPANT_ID = 'local'

_CAPABILITY_KEYS = (
    ('nativeRuntime', 'native_runtime'),
    ('bundleConfig', 'bundle_config'),
    ('workers', 'workers'),
    ('nativeMetadata', 'native_metadata'),
    ('nativeHistoryIo', 'native_history_io'),
    ('updateDrainPause', 'update_drain_pause'),
    ('voiceCall', 'voice_call'),
    ('retry', 'retry'),
    ('queueSendNow', 'queue_send_now'),
    ('questionAttachments', 'question_attachments'),
)


def capabilities_dict(caps: ParticipantCapabilities) -> dict[str, bool]:
    """Return a fresh camelCase JSON capability dict from ``ParticipantCapabilities``."""
    return {wire_key: getattr(caps, attr) for wire_key, attr in _CAPABILITY_KEYS}


_NATIVE_CAPABILITIES_TEMPLATE = capabilities_dict(NATIVE_CAPABILITIES)
_EXTERNAL_DIRECT_CAPABILITIES_TEMPLATE = capabilities_dict(EXTERNAL_DIRECT_CAPABILITIES)
_EXTERNAL_SHARED_CAPABILITIES_TEMPLATE = capabilities_dict(EXTERNAL_SHARED_CAPABILITIES)


def _get(row, key):
    # dict.get avoids triggering ColdRecord hydration for retired fields.
    return dict.get(row, key) if isinstance(row, dict) else None


def _non_empty_str(value) -> str | None:
    return value if isinstance(value, str) and value else None


def _default_capabilities_for_kind(kind: str, *, shared: bool = False) -> dict[str, bool]:
    if kind == NATIVE_PARTICIPANT_KIND:
        return dict(_NATIVE_CAPABILITIES_TEMPLATE)
    return dict(_EXTERNAL_SHARED_CAPABILITIES_TEMPLATE if shared else _EXTERNAL_DIRECT_CAPABILITIES_TEMPLATE)


def _merge_capabilities(kind: str, raw, *, shared: bool = False) -> dict[str, bool]:
    merged = _default_capabilities_for_kind(kind, shared=shared)
    if isinstance(raw, dict):
        for key, value in raw.items():
            if isinstance(key, str) and isinstance(value, bool):
                merged[key] = value
    return merged


def _native_label(session) -> str:
    primary = _get(session, 'primaryAgent')
    if isinstance(primary, dict):
        label = _non_empty_str(primary.get('label')) or _non_empty_str(primary.get('id'))
        if label:
            return label
    elif isinstance(primary, str) and primary.strip():
        return primary.strip()
    return 'Amplifier'


def _explicit_participants(session) -> list[dict] | None:
    raw = _get(session, 'participants')
    if not isinstance(raw, list) or not raw:
        return None
    if not all(
        isinstance(row, dict)
        and isinstance(row.get('id'), str)
        and row['id']
        and row.get('kind') in PARTICIPANT_KINDS
        for row in raw
    ):
        return None
    return raw


def make_native_participant(
    *,
    execution_session_id: str | None = None,
    label: str = 'Amplifier',
    status: str = 'idle',
    participant_id: str = LOCAL_PARTICIPANT_ID,
    instance_id: str | None = None,
) -> dict:
    """Build a canonical ``native-amplifier`` participant record."""
    record = {
        'id': participant_id,
        'kind': NATIVE_PARTICIPANT_KIND,
        'label': label or 'Amplifier',
        'executionSessionId': _non_empty_str(execution_session_id),
        'status': _non_empty_str(status) or 'idle',
        'capabilities': dict(_NATIVE_CAPABILITIES_TEMPLATE),
    }
    if _non_empty_str(instance_id):
        record['instanceId'] = instance_id
    return record


def make_external_participant(
    participant_id: str,
    label: str,
    *,
    execution_session_id: str | None = None,
    status: str = 'idle',
    shared: bool = False,
    instance_id: str | None = None,
) -> dict:
    """Build a canonical ``external-acp`` participant record."""
    record = {
        'id': participant_id,
        'kind': EXTERNAL_PARTICIPANT_KIND,
        'label': label or participant_id,
        'executionSessionId': _non_empty_str(execution_session_id),
        'status': _non_empty_str(status) or 'idle',
        'capabilities': dict(
            _EXTERNAL_SHARED_CAPABILITIES_TEMPLATE if shared else _EXTERNAL_DIRECT_CAPABILITIES_TEMPLATE
        ),
    }
    if _non_empty_str(instance_id):
        record['instanceId'] = instance_id
    return record


def _normalize_explicit_entry(entry: dict, *, shared: bool) -> dict:
    kind = entry['kind']
    identity = entry['id']
    default_label = 'Amplifier' if kind == NATIVE_PARTICIPANT_KIND else identity
    record = {
        'id': identity,
        'kind': kind,
        'label': _non_empty_str(entry.get('label')) or default_label,
        'executionSessionId': _non_empty_str(entry.get('executionSessionId')),
        'status': _non_empty_str(entry.get('status')) or 'idle',
        'capabilities': _merge_capabilities(kind, entry.get('capabilities'), shared=shared),
    }
    instance_id = _non_empty_str(entry.get('instanceId'))
    if instance_id:
        record['instanceId'] = instance_id
    return record


def participants_for(session) -> list[dict]:
    """Return canonical participant records for any conversation shape.

    Supports:
    - Explicit ``session['participants']`` (single, shared, or mixed rooms).
    - Legacy shared external rooms (``session['externalAgent']['participants']``).
    - Legacy direct external chats (``session['externalAgent']``).
    - Legacy single-participant native Amplifier chats.
    """
    if not isinstance(session, dict):
        return []
    explicit = _explicit_participants(session)
    if explicit is not None:
        shared = len(explicit) > 1
        return [_normalize_explicit_entry(row, shared=shared) for row in explicit]
    external = _get(session, 'externalAgent')
    if external:
        if isinstance(external, dict):
            room = external.get('participants')
            if isinstance(room, list):
                result = []
                for row in room:
                    if not isinstance(row, dict) or not _non_empty_str(row.get('id')):
                        continue
                    result.append(make_external_participant(
                        row['id'],
                        _non_empty_str(row.get('label')) or row['id'],
                        execution_session_id=_non_empty_str(row.get('sessionId')),
                        status=_non_empty_str(row.get('status')) or 'idle',
                        shared=True,
                        instance_id=_non_empty_str(row.get('instanceId')),
                    ))
                return result
            identity = _non_empty_str(external.get('id')) or 'external'
            return [make_external_participant(
                identity,
                _non_empty_str(external.get('label')) or identity,
                execution_session_id=_non_empty_str(external.get('sessionId')),
                status=_non_empty_str(external.get('status')) or _non_empty_str(_get(session, 'status')) or 'idle',
                shared=external.get('participation') == 'shared',
                instance_id=_non_empty_str(external.get('instanceId')),
            )]
        return [make_external_participant(
            'external',
            'External agent',
            status=_non_empty_str(_get(session, 'status')) or 'idle',
        )]
    return [make_native_participant(
        execution_session_id=native_execution_id(session),
        label=_native_label(session),
        status=_non_empty_str(_get(session, 'status')) or 'idle',
    )]


def native_participant(session) -> dict | None:
    """Return the canonical ``native-amplifier`` participant record, or None."""
    for row in participants_for(session):
        if row['kind'] == NATIVE_PARTICIPANT_KIND:
            return row
    return None


def participant_by_id(session, participant_id: str | None) -> dict | None:
    """Return the canonical participant with ``id == participant_id``, or None."""
    if not _non_empty_str(participant_id):
        return None
    for row in participants_for(session):
        if row['id'] == participant_id:
            return row
    return None


def native_execution_id(session, *, prefer_native_identity: bool = False) -> str | None:
    """Return the Foundation execution session ID for a conversation's native participant.

    Returns ``None`` for conversations with no native participant (such as pure
    external ACP chats) or for an explicit unbound native participant whose
    ``executionSessionId`` has not yet been assigned.
    """
    if not isinstance(session, dict):
        return None
    explicit = _explicit_participants(session)
    if explicit is not None:
        native = next((row for row in explicit if row['kind'] == NATIVE_PARTICIPANT_KIND), None)
        if native is None:
            return None
        return _non_empty_str(native.get('executionSessionId'))
    if _get(session, 'externalAgent'):
        return None
    if prefer_native_identity:
        return (
            _non_empty_str(_get(session, 'nativeIdentity'))
            or _non_empty_str(_get(session, 'runtimeSessionId'))
            or _non_empty_str(_get(session, 'id'))
        )
    return (
        _non_empty_str(_get(session, 'runtimeSessionId'))
        or _non_empty_str(_get(session, 'nativeIdentity'))
        or _non_empty_str(_get(session, 'id'))
    )


def execution_session_id(session, participant_id: str | None = None) -> str | None:
    """Return the execution session ID for one participant, or the sole participant.

    - For single-participant conversations (native or direct external), omitting
      ``participant_id`` returns that participant's execution session ID (never
      falling back to ``session['id']`` for an unbound external participant).
    - For multi-participant rooms, ``participant_id`` selects a specific
      participant; omitting it returns ``None`` to avoid ambiguity.
    """
    if not isinstance(session, dict):
        return None
    if participant_id is not None:
        participant = participant_by_id(session, participant_id)
        return participant['executionSessionId'] if participant is not None else None
    participants = participants_for(session)
    if len(participants) == 1:
        return participants[0]['executionSessionId']
    return None


def has_decoupled_execution_id(session, participant_id: str | None = None) -> bool:
    """True when the resolved execution session ID is distinct from ``session['id']``."""
    exec_id = execution_session_id(session, participant_id)
    conv_id = _non_empty_str(_get(session, 'id'))
    return bool(exec_id and conv_id and exec_id != conv_id)


def is_mixed_conversation(session) -> bool:
    """True when the conversation binds both native and external participants."""
    kinds = {row['kind'] for row in participants_for(session)}
    return NATIVE_PARTICIPANT_KIND in kinds and EXTERNAL_PARTICIPANT_KIND in kinds


def is_multi_participant(session) -> bool:
    """True when the conversation has more than one participant or shared participation."""
    if not isinstance(session, dict):
        return False
    explicit = _explicit_participants(session)
    if explicit is not None:
        return len(explicit) > 1
    external = _get(session, 'externalAgent')
    if isinstance(external, dict) and external.get('participation') == 'shared':
        return True
    return len(participants_for(session)) > 1
