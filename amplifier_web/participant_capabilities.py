"""Explicit capability model for conversation participants.

Replaces scattered ``if session.get('externalAgent'):`` checks with named
capability predicates so local Amplifier loops, direct ACP participants, and
shared multi-participant rooms share one capability vocabulary.
"""
from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class ParticipantCapabilities:
    """Capabilities exposed by the participant(s) bound to a conversation."""

    native_runtime: bool
    bundle_config: bool
    workers: bool
    steering: bool
    queued_delivery: bool
    auto_naming: bool
    native_history_io: bool
    update_drain_pause: bool
    voice_call: bool
    retry: bool
    recipient_targeting: bool
    shared_room: bool


NATIVE_CAPABILITIES = ParticipantCapabilities(
    native_runtime=True,
    bundle_config=True,
    workers=True,
    steering=True,
    queued_delivery=True,
    auto_naming=True,
    native_history_io=True,
    update_drain_pause=True,
    voice_call=True,
    retry=True,
    recipient_targeting=False,
    shared_room=False,
)

EXTERNAL_DIRECT_CAPABILITIES = ParticipantCapabilities(
    native_runtime=False,
    bundle_config=False,
    workers=False,
    steering=False,
    queued_delivery=False,
    auto_naming=False,
    native_history_io=False,
    update_drain_pause=False,
    voice_call=False,
    retry=True,
    recipient_targeting=True,
    shared_room=False,
)

EXTERNAL_SHARED_CAPABILITIES = ParticipantCapabilities(
    native_runtime=False,
    bundle_config=False,
    workers=False,
    steering=False,
    queued_delivery=False,
    auto_naming=False,
    native_history_io=False,
    update_drain_pause=False,
    voice_call=False,
    retry=False,
    recipient_targeting=True,
    shared_room=True,
)

_BUNDLE_CONFIG_ACTIONS = frozenset({
    'configuration.inspect', 'configuration.apply',
    'bundle.switch', 'bundle.preview', 'bundle.fork', 'bundle.save', 'bundle.export',
    'conversation.configure',
})
_NATIVE_RUNTIME_ACTIONS = frozenset({
    'runtime.control', 'context.recovery.request', 'context.recovery.status',
})
_NATIVE_HISTORY_IO_ACTIONS = frozenset({
    'message.edit', 'session.fork', 'session.recover', 'session.takeover', 'history.export',
})


def capabilities_for(session):
    """Return the immutable capability set for a conversation's participant(s)."""
    if not session:
        return NATIVE_CAPABILITIES
    external = session.get('externalAgent')
    if not external and not isinstance(external, dict):
        return NATIVE_CAPABILITIES
    if isinstance(external, dict) and external.get('participation') == 'shared':
        return EXTERNAL_SHARED_CAPABILITIES
    return EXTERNAL_DIRECT_CAPABILITIES


def unsupported_action_error(session, action, args):
    """Return a rejection message when ``action`` exceeds the session's capabilities, or None."""
    caps = capabilities_for(session)
    if action == 'call.start' and not caps.voice_call:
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
    if action == 'session.naming' and args.get('regenerate') and not caps.auto_naming:
        return 'This operation is not supported by the external ACP participant.'
    if action == 'conversation.retry' and not caps.retry:
        return 'This operation is not supported by shared external conversations.'
    return None
