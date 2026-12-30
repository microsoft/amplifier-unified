"""Contract tests for capability-driven participant dispatch and action guards."""
import pytest

from amplifier_web.participant_capabilities import (
    EXTERNAL_DIRECT_CAPABILITIES,
    EXTERNAL_SHARED_CAPABILITIES,
    NATIVE_CAPABILITIES,
    capabilities_for,
    unsupported_action_error,
)


def test_capabilities_for_returns_frozen_singletons_for_all_session_shapes():
    assert capabilities_for(None) is NATIVE_CAPABILITIES
    assert capabilities_for({}) is NATIVE_CAPABILITIES
    assert capabilities_for({'id': 'n1', 'externalAgent': None}) is NATIVE_CAPABILITIES
    assert capabilities_for({'id': 'n2', 'externalAgent': False}) is NATIVE_CAPABILITIES

    assert capabilities_for({'id': 'e1', 'externalAgent': {'id': 'soren'}}) is EXTERNAL_DIRECT_CAPABILITIES
    assert capabilities_for({'id': 'e2', 'externalAgent': {}}) is EXTERNAL_DIRECT_CAPABILITIES
    assert capabilities_for({'id': 'e3', 'externalAgent': True}) is EXTERNAL_DIRECT_CAPABILITIES

    shared = {'id': 's1', 'externalAgent': {'participation': 'shared', 'participants': [{'id': 'a'}, {'id': 'b'}]}}
    assert capabilities_for(shared) is EXTERNAL_SHARED_CAPABILITIES


def test_capability_matrix_distinguishes_native_direct_and_shared():
    assert NATIVE_CAPABILITIES.native_runtime is True
    assert NATIVE_CAPABILITIES.bundle_config is True
    assert NATIVE_CAPABILITIES.workers is True
    assert NATIVE_CAPABILITIES.steering is True
    assert NATIVE_CAPABILITIES.queued_delivery is True
    assert NATIVE_CAPABILITIES.auto_naming is True
    assert NATIVE_CAPABILITIES.native_history_io is True
    assert NATIVE_CAPABILITIES.update_drain_pause is True
    assert NATIVE_CAPABILITIES.voice_call is True
    assert NATIVE_CAPABILITIES.retry is True
    assert NATIVE_CAPABILITIES.recipient_targeting is False
    assert NATIVE_CAPABILITIES.shared_room is False

    assert EXTERNAL_DIRECT_CAPABILITIES.native_runtime is False
    assert EXTERNAL_DIRECT_CAPABILITIES.bundle_config is False
    assert EXTERNAL_DIRECT_CAPABILITIES.workers is False
    assert EXTERNAL_DIRECT_CAPABILITIES.steering is False
    assert EXTERNAL_DIRECT_CAPABILITIES.queued_delivery is False
    assert EXTERNAL_DIRECT_CAPABILITIES.auto_naming is False
    assert EXTERNAL_DIRECT_CAPABILITIES.native_history_io is False
    assert EXTERNAL_DIRECT_CAPABILITIES.update_drain_pause is False
    assert EXTERNAL_DIRECT_CAPABILITIES.voice_call is False
    assert EXTERNAL_DIRECT_CAPABILITIES.retry is True
    assert EXTERNAL_DIRECT_CAPABILITIES.recipient_targeting is True
    assert EXTERNAL_DIRECT_CAPABILITIES.shared_room is False

    assert EXTERNAL_SHARED_CAPABILITIES.retry is False
    assert EXTERNAL_SHARED_CAPABILITIES.shared_room is True
    assert EXTERNAL_SHARED_CAPABILITIES.recipient_targeting is True


@pytest.mark.parametrize('action,args', [
    ('call.start', {}),
    ('worker.spawn', {'sessionId': 's1'}),
    ('worker.message', {'sessionId': 's1'}),
    ('runtime.control', {}),
    ('context.recovery.request', {}),
    ('context.recovery.status', {}),
    ('configuration.inspect', {}),
    ('configuration.apply', {}),
    ('bundle.switch', {}),
    ('bundle.preview', {}),
    ('bundle.fork', {}),
    ('bundle.save', {}),
    ('bundle.export', {}),
    ('conversation.configure', {}),
    ('message.edit', {}),
    ('session.fork', {}),
    ('session.recover', {}),
    ('session.takeover', {}),
    ('history.export', {}),
    ('session.naming', {'id': 's1', 'regenerate': True}),
])
def test_unsupported_action_error_allows_native_and_blocks_external(action, args):
    native = {'id': 's1'}
    direct = {'id': 's1', 'externalAgent': {'id': 'soren'}}
    shared = {'id': 's1', 'externalAgent': {'participation': 'shared', 'participants': []}}

    assert unsupported_action_error(native, action, args) is None
    assert unsupported_action_error(direct, action, args) == 'This operation is not supported by the external ACP participant.'
    assert unsupported_action_error(shared, action, args) == 'This operation is not supported by the external ACP participant.'


def test_unsupported_action_error_allows_supported_actions_and_gates_shared_retry():
    direct = {'id': 's1', 'externalAgent': {'id': 'soren'}}
    shared = {'id': 's1', 'externalAgent': {'participation': 'shared', 'participants': []}}

    # Supported on both direct and shared external chats.
    assert unsupported_action_error(direct, 'session.rename', {'id': 's1', 'title': 'Renamed'}) is None
    assert unsupported_action_error(shared, 'session.rename', {'id': 's1', 'title': 'Renamed'}) is None
    assert unsupported_action_error(direct, 'session.naming', {'id': 's1', 'automatic': False}) is None
    assert unsupported_action_error(shared, 'session.naming', {'id': 's1', 'automatic': False}) is None
    # Worker action targeting a different sessionId is not blocked by this session's worker capability.
    assert unsupported_action_error(direct, 'worker.message', {'sessionId': 'other'}) is None

    # Retry is supported on direct external chats, rejected on shared rooms.
    assert unsupported_action_error(direct, 'conversation.retry', {'id': 's1', 'inputId': 'i1'}) is None
    assert unsupported_action_error(shared, 'conversation.retry', {'id': 's1', 'inputId': 'i1'}) == (
        'This operation is not supported by shared external conversations.'
    )


def test_naming_has_native_metadata_delegates_to_auto_naming_capability():
    from amplifier_web.naming import has_native_metadata

    assert has_native_metadata({'id': 'n1'}) is True
    assert has_native_metadata({'id': 'e1', 'externalAgent': {'id': 'soren'}}) is False
    assert has_native_metadata({'id': 'e2', 'externalAgent': {}}) is False
    assert has_native_metadata({'id': 'e3', 'externalAgent': True}) is False
