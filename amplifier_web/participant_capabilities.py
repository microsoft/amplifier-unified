"""Explicit conversation-level capability model for participants.

Replaces scattered ``if session.get('externalAgent'):`` checks with named
capability predicates so local Amplifier loops, direct ACP participants, and
shared multi-participant rooms share one capability vocabulary.

Note: These flags describe the *conversation-level* capabilities exposed to
host subsystems (distinct from per-binding ACP protocol ``capabilities`` dicts).
"""
from dataclasses import dataclass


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


def is_external_guarded_action(action):
    """True when ``action`` may require external-participant capability/state guards."""
    return action.startswith('conversation.') or action in _EXTERNAL_GUARDED_ACTIONS


def capabilities_for(session):
    """Return the immutable capability set for a conversation's participant(s)."""
    if session is None:
        return NATIVE_CAPABILITIES
    external = session.get('externalAgent')
    if not external:
        return NATIVE_CAPABILITIES
    if isinstance(external, dict) and external.get('participation') == 'shared':
        return EXTERNAL_SHARED_CAPABILITIES
    return EXTERNAL_DIRECT_CAPABILITIES


def unsupported_action_error(session, action, args, *, capabilities=None):
    """Return a rejection message when ``action`` exceeds the session's capabilities, or None."""
    caps = capabilities if capabilities is not None else capabilities_for(session)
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
    if action == 'session.naming' and args.get('regenerate') and not caps.native_metadata:
        return 'This operation is not supported by the external ACP participant.'
    if action == 'conversation.retry' and not caps.retry:
        return 'This operation is not supported by shared external conversations.'
    return None
