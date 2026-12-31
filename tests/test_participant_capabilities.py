"""Contract tests for capability-driven participant dispatch and action guards."""
from dataclasses import FrozenInstanceError

import pytest

from amplifier_web.cold_display import ColdRecord, MARKER
from amplifier_web.errors import AppError
from amplifier_web.external_conversation import ExternalConversations
from amplifier_web.participant_capabilities import (
    EXTERNAL_DIRECT_CAPABILITIES,
    EXTERNAL_SHARED_CAPABILITIES,
    NATIVE_CAPABILITIES,
    capabilities_for,
    is_external_guarded_action,
    unsupported_action_error,
)


def test_capabilities_for_returns_frozen_singletons_and_preserves_truthiness():
    assert capabilities_for(None) is NATIVE_CAPABILITIES
    assert capabilities_for({}) is NATIVE_CAPABILITIES
    assert capabilities_for({'id': 'n1', 'externalAgent': None}) is NATIVE_CAPABILITIES
    assert capabilities_for({'id': 'n2', 'externalAgent': False}) is NATIVE_CAPABILITIES
    # Empty dict preserves prior truthiness semantics for migrated predicates.
    assert capabilities_for({'id': 'n3', 'externalAgent': {}}) is NATIVE_CAPABILITIES

    assert capabilities_for({'id': 'e1', 'externalAgent': {'id': 'soren'}}) is EXTERNAL_DIRECT_CAPABILITIES
    assert capabilities_for({'id': 'e2', 'externalAgent': True}) is EXTERNAL_DIRECT_CAPABILITIES

    shared = {'id': 's1', 'externalAgent': {'participation': 'shared', 'participants': [{'id': 'a'}, {'id': 'b'}]}}
    assert capabilities_for(shared) is EXTERNAL_SHARED_CAPABILITIES

    with pytest.raises(FrozenInstanceError):
        NATIVE_CAPABILITIES.native_runtime = False


def test_capabilities_for_does_not_hydrate_cold_record():
    class NoHydration:
        def __getattr__(self, name):
            raise AssertionError(f'ColdRecord should not be hydrated ({name})')

    native_cold = ColdRecord({'id': 'c1', MARKER: {'messages': {'$resource': 'a' * 64}}}, NoHydration())
    ext_cold = ColdRecord(
        {'id': 'c2', 'externalAgent': {'id': 'soren'}, MARKER: {'messages': {'$resource': 'b' * 64}}},
        NoHydration(),
    )
    assert capabilities_for(native_cold) is NATIVE_CAPABILITIES
    assert capabilities_for(ext_cold) is EXTERNAL_DIRECT_CAPABILITIES
    assert 'messages' in dict.get(native_cold, MARKER)
    assert 'messages' in dict.get(ext_cold, MARKER)


def test_capability_matrix_distinguishes_native_direct_and_shared():
    assert NATIVE_CAPABILITIES.native_runtime is True
    assert NATIVE_CAPABILITIES.bundle_config is True
    assert NATIVE_CAPABILITIES.workers is True
    assert NATIVE_CAPABILITIES.native_metadata is True
    assert NATIVE_CAPABILITIES.native_history_io is True
    assert NATIVE_CAPABILITIES.update_drain_pause is True
    assert NATIVE_CAPABILITIES.voice_call is True
    assert NATIVE_CAPABILITIES.retry is True
    assert NATIVE_CAPABILITIES.queue_send_now is True
    assert NATIVE_CAPABILITIES.question_attachments is True

    assert EXTERNAL_DIRECT_CAPABILITIES.native_runtime is False
    assert EXTERNAL_DIRECT_CAPABILITIES.bundle_config is False
    assert EXTERNAL_DIRECT_CAPABILITIES.workers is False
    assert EXTERNAL_DIRECT_CAPABILITIES.native_metadata is False
    assert EXTERNAL_DIRECT_CAPABILITIES.native_history_io is False
    assert EXTERNAL_DIRECT_CAPABILITIES.update_drain_pause is False
    assert EXTERNAL_DIRECT_CAPABILITIES.voice_call is False
    assert EXTERNAL_DIRECT_CAPABILITIES.retry is True
    assert EXTERNAL_DIRECT_CAPABILITIES.queue_send_now is False
    assert EXTERNAL_DIRECT_CAPABILITIES.question_attachments is False

    assert EXTERNAL_SHARED_CAPABILITIES.retry is False
    assert EXTERNAL_SHARED_CAPABILITIES.queue_send_now is False
    assert EXTERNAL_SHARED_CAPABILITIES.question_attachments is False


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

    assert is_external_guarded_action(action) is True
    assert unsupported_action_error(native, action, args) is None
    assert unsupported_action_error(direct, action, args) == 'This operation is not supported by the external ACP participant.'
    assert unsupported_action_error(shared, action, args) == 'This operation is not supported by the external ACP participant.'


def test_is_external_guarded_action_matches_conversation_and_worker_scope():
    assert is_external_guarded_action('conversation.send') is True
    assert is_external_guarded_action('conversation.retry') is True
    assert is_external_guarded_action('worker.stop') is True
    assert is_external_guarded_action('worker.steer') is True
    assert is_external_guarded_action('session.rename') is False
    assert is_external_guarded_action('session.select') is False
    assert is_external_guarded_action('session.pin') is False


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


def test_external_guard_preserves_empty_dict_contract_separately_from_truthiness():
    # ExternalConversations.guard uses dict-based is_external(), so empty dict {} stays guarded there.
    guard_owner = object.__new__(ExternalConversations)
    with pytest.raises(AppError, match='external ACP participant'):
        guard_owner.guard({'id': 's1', 'externalAgent': {}}, 'call.start', {})
    # Non-dict truthy marker is ignored by dict-based guard(), matching legacy behavior.
    guard_owner.guard({'id': 's1', 'externalAgent': True}, 'call.start', {})


def test_naming_has_native_metadata_delegates_to_native_metadata_capability():
    from amplifier_web.naming import has_native_metadata

    assert has_native_metadata({'id': 'n1'}) is True
    assert has_native_metadata({'id': 'n2', 'externalAgent': {}}) is True
    assert has_native_metadata({'id': 'e1', 'externalAgent': {'id': 'soren'}}) is False
    assert has_native_metadata({'id': 'e2', 'externalAgent': True}) is False


def test_capabilities_for_recognizes_explicit_participants_and_mixed_rooms():
    from amplifier_web.cold_display import ColdRecord, MARKER
    from amplifier_web.participant_capabilities import (
        EXTERNAL_PARTICIPANT_KIND,
        MIXED_SHARED_CAPABILITIES,
        NATIVE_PARTICIPANT_KIND,
    )

    native_explicit = {'id': 'n1', 'participants': [{'id': 'local', 'kind': NATIVE_PARTICIPANT_KIND}]}
    assert capabilities_for(native_explicit) is NATIVE_CAPABILITIES

    direct_ext = {'id': 'e1', 'participants': [{'id': 'soren', 'kind': EXTERNAL_PARTICIPANT_KIND}]}
    assert capabilities_for(direct_ext) is EXTERNAL_DIRECT_CAPABILITIES

    shared_ext = {
        'id': 'e2',
        'participants': [
            {'id': 'a', 'kind': EXTERNAL_PARTICIPANT_KIND},
            {'id': 'b', 'kind': EXTERNAL_PARTICIPANT_KIND},
        ],
    }
    assert capabilities_for(shared_ext) is EXTERNAL_SHARED_CAPABILITIES

    single_shared_ext = {
        'id': 'e3',
        'externalAgent': {'participation': 'shared'},
        'participants': [{'id': 'solo', 'kind': EXTERNAL_PARTICIPANT_KIND}],
    }
    assert capabilities_for(single_shared_ext) is EXTERNAL_SHARED_CAPABILITIES

    mixed = {
        'id': 'm1',
        'participants': [
            {'id': 'local', 'kind': NATIVE_PARTICIPANT_KIND},
            {'id': 'soren', 'kind': EXTERNAL_PARTICIPANT_KIND},
        ],
    }
    caps = capabilities_for(mixed)
    assert caps is MIXED_SHARED_CAPABILITIES
    assert caps.native_runtime is True and caps.bundle_config is True and caps.workers is True
    assert caps.native_metadata is True and caps.native_history_io is True
    assert caps.voice_call is False and caps.retry is False and caps.queue_send_now is False
    assert unsupported_action_error(mixed, 'call.start', {}) == (
        'This operation is not supported by shared multi-participant conversations.'
    )
    assert unsupported_action_error(mixed, 'conversation.retry', {'id': 'm1'}) == (
        'This operation is not supported by shared multi-participant conversations.'
    )
    assert unsupported_action_error(mixed, 'bundle.switch', {}) is None
    assert unsupported_action_error(mixed, 'worker.spawn', {'sessionId': 'm1'}) is None

    # ColdRecord safety: capabilities_for never hydrates retired fields.
    class FailDb:
        def execute(self, *_args, **_kwargs):
            raise AssertionError('capabilities_for must not hydrate ColdRecord')

    cold_mixed = ColdRecord({**mixed, MARKER: {'messages': {'$resource': 'c' * 64}}}, FailDb())
    assert capabilities_for(cold_mixed) is MIXED_SHARED_CAPABILITIES
