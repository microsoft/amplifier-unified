"""Explicit conversation-level capability model for participants.

Replaces scattered ``if session.get('externalAgent'):`` checks with named
capability predicates so local Amplifier loops, direct ACP participants,
shared multi-participant rooms, and mixed rooms share one capability vocabulary.

Note: These flags describe the *conversation-level* capabilities exposed to
host subsystems (distinct from per-binding ACP protocol ``capabilities`` dicts).
"""
from dataclasses import dataclass

NATIVE_PARTICIPANT_KIND = 'native-amplifier'
EXTERNAL_PARTICIPANT_KIND = 'external-acp'
PARTICIPANT_KINDS = frozenset({NATIVE_PARTICIPANT_KIND, EXTERNAL_PARTICIPANT_KIND})


@dataclass(frozen=True, slots=True)
class ParticipantCapabilities:
    """Conversation-level capabilities exposed by the bound participant(s)."""

    native_runtime: bool
    bundle_config: bool
    workers: bool
    native_metadata: bool
    native_history_io: bool
    update_drain_pause: bool
    voice_call: bool
    retry: bool
    queue_send_now: bool
    question_attachments: bool


NATIVE_CAPABILITIES = ParticipantCapabilities(
    native_runtime=True,
    bundle_config=True,
    workers=True,
    native_metadata=True,
    native_history_io=True,
    update_drain_pause=True,
    voice_call=True,
    retry=True,
    queue_send_now=True,
    question_attachments=True,
)

EXTERNAL_DIRECT_CAPABILITIES = ParticipantCapabilities(
    native_runtime=False,
    bundle_config=False,
    workers=False,
    native_metadata=False,
    native_history_io=False,
    update_drain_pause=False,
    voice_call=False,
    retry=True,
    queue_send_now=False,
    question_attachments=False,
)

EXTERNAL_SHARED_CAPABILITIES = ParticipantCapabilities(
    native_runtime=False,
    bundle_config=False,
    workers=False,
    native_metadata=False,
    native_history_io=False,
    update_drain_pause=False,
    voice_call=False,
    retry=False,
    queue_send_now=False,
    question_attachments=False,
)

MIXED_SHARED_CAPABILITIES = ParticipantCapabilities(
    native_runtime=True,
    bundle_config=True,
    workers=True,
    native_metadata=True,
    native_history_io=True,
    update_drain_pause=True,
    voice_call=False,
    retry=False,
    queue_send_now=False,
    question_attachments=True,
)

_BUNDLE_CONFIG_ACTIONS = frozenset({
    'configuration.inspect', 'configuration.apply',
    'bundle.switch', 'bundle.preview', 'bundle.fork', 'bundle.save', 'bundle.export',
    'conversation.configure',
})
_NATIVE_RUNTIME_ACTIONS = frozenset({
    'runtime.control', 'context.recovery.request', 'context.recovery.status',
    'session.takeover',
})
_NATIVE_HISTORY_IO_ACTIONS = frozenset({
    'message.edit', 'session.fork', 'session.recover', 'history.export',
})
_WORKER_GUARDED_ACTIONS = frozenset({
    'worker.spawn', 'worker.stop', 'worker.steer', 'worker.message',
})
_EXTERNAL_GUARDED_ACTIONS = (
    _BUNDLE_CONFIG_ACTIONS
    | _NATIVE_RUNTIME_ACTIONS
    | _NATIVE_HISTORY_IO_ACTIONS
    | _WORKER_GUARDED_ACTIONS
    | frozenset({'call.start', 'session.naming'})
)


def _validated_explicit_participants(session):
    """Return validated explicit ``session['participants']`` or None if absent/malformed.

    Uses ``dict.get`` at top level so calling on a ``ColdRecord`` never triggers
    cold hydration. Requires every entry to be a dict with a unique non-blank
    string ``id``, a string ``kind`` in ``PARTICIPANT_KINDS``, and at most one
    native participant.
    """
    if not isinstance(session, dict):
        return None
    raw = dict.get(session, 'participants')
    if not isinstance(raw, list) or not raw:
        return None
    seen_ids = set()
    native_count = 0
    for row in raw:
        if not isinstance(row, dict):
            return None
        identity = row.get('id')
        kind = row.get('kind')
        if not isinstance(identity, str) or not identity.strip() or identity in seen_ids:
            return None
        if not isinstance(kind, str) or kind not in PARTICIPANT_KINDS:
            return None
        seen_ids.add(identity)
        if kind == NATIVE_PARTICIPANT_KIND:
            native_count += 1
            if native_count > 1:
                return None
    return raw


def is_external_guarded_action(action):
    """True when ``action`` may require external-participant capability/state guards."""
    return action.startswith('conversation.') or action in _EXTERNAL_GUARDED_ACTIONS


def capabilities_for(session):
    """Return the immutable capability set for a conversation's participant(s)."""
    if not isinstance(session, dict):
        return NATIVE_CAPABILITIES
    external = dict.get(session, 'externalAgent')
    explicit = _validated_explicit_participants(session)
    if explicit is not None:
        kinds = {row['kind'] for row in explicit}
        if NATIVE_PARTICIPANT_KIND in kinds:
            return MIXED_SHARED_CAPABILITIES if EXTERNAL_PARTICIPANT_KIND in kinds else NATIVE_CAPABILITIES
        shared = len(explicit) > 1 or (isinstance(external, dict) and external.get('participation') == 'shared')
        return EXTERNAL_SHARED_CAPABILITIES if shared else EXTERNAL_DIRECT_CAPABILITIES
    if not external:
        return NATIVE_CAPABILITIES
    if isinstance(external, dict) and external.get('participation') == 'shared':
        return EXTERNAL_SHARED_CAPABILITIES
    return EXTERNAL_DIRECT_CAPABILITIES


def unsupported_action_error(session, action, args, *, capabilities=None):
    """Return a rejection message when ``action`` exceeds the session's capabilities, or None."""
    caps = capabilities if capabilities is not None else capabilities_for(session)
    if action == 'call.start' and not caps.voice_call:
        if caps.native_runtime:
            return 'This operation is not supported by shared multi-participant conversations.'
        return 'This operation is not supported by the external ACP participant.'
    if not caps.workers and (
        action == 'worker.spawn'
        or (action.startswith('worker.') and args.get('sessionId') == session['id'])
    ):
        return 'This operation is not supported by the external ACP participant.'
    if action in _BUNDLE_CONFIG_ACTIONS and not caps.bundle_config:
        return 'This operation is not supported by the external ACP participant.'
    if action in _NATIVE_RUNTIME_ACTIONS and not caps.native_runtime:
        return 'This operation is not supported by the external ACP participant.'
    if action in _NATIVE_HISTORY_IO_ACTIONS and not caps.native_history_io:
        return 'This operation is not supported by the external ACP participant.'
    if action == 'session.naming' and args.get('regenerate') and not caps.native_metadata:
        return 'This operation is not supported by the external ACP participant.'
    if action == 'conversation.retry' and not caps.retry:
        if caps.native_runtime:
            return 'This operation is not supported by shared multi-participant conversations.'
        return 'This operation is not supported by shared external conversations.'
    return None
