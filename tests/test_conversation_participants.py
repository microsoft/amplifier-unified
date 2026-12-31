"""Contract tests for canonical conversation participants and execution-session identity."""
from pathlib import Path

import pytest

from amplifier_web.cold_display import ColdRecord, MARKER
from amplifier_web.conversation_participants import (
    EXTERNAL_PARTICIPANT_KIND,
    LOCAL_PARTICIPANT_ID,
    NATIVE_PARTICIPANT_KIND,
    capabilities_dict,
    execution_session_id,
    has_decoupled_execution_id,
    is_mixed_conversation,
    is_multi_participant,
    make_external_participant,
    make_native_participant,
    native_execution_id,
    native_participant,
    participant_by_id,
    participants_for,
)
from amplifier_web.participant_capabilities import (
    EXTERNAL_DIRECT_CAPABILITIES,
    EXTERNAL_SHARED_CAPABILITIES,
    NATIVE_CAPABILITIES,
)
from amplifier_web.session_files import chat_files_identity
from amplifier_web.session_identity import native_id
from amplifier_web.session_projection import view_path


def test_legacy_native_session_projects_single_native_participant():
    session = {'id': 'conv-native-1', 'workspace': '/tmp/ws', 'status': 'working'}
    participants = participants_for(session)
    assert len(participants) == 1
    row = participants[0]
    assert row['id'] == LOCAL_PARTICIPANT_ID
    assert row['kind'] == NATIVE_PARTICIPANT_KIND
    assert row['label'] == 'Amplifier'
    assert row['executionSessionId'] == 'conv-native-1'
    assert row['status'] == 'working'
    assert row['capabilities'] == capabilities_dict(NATIVE_CAPABILITIES)
    assert native_participant(session) == row
    assert participant_by_id(session, LOCAL_PARTICIPANT_ID) == row
    assert native_execution_id(session) == 'conv-native-1'
    assert execution_session_id(session) == 'conv-native-1'
    assert execution_session_id(session, LOCAL_PARTICIPANT_ID) == 'conv-native-1'
    assert has_decoupled_execution_id(session) is False
    assert is_mixed_conversation(session) is False
    assert is_multi_participant(session) is False


def test_legacy_native_session_with_runtime_and_native_identity_precedence():
    session = {
        'id': 'conv-1',
        'runtimeSessionId': 'rt-1',
        'nativeIdentity': 'nat-1',
        'primaryAgent': {'id': 'custom-bundle', 'label': 'Research Agent'},
    }
    row = native_participant(session)
    assert row is not None
    assert row['label'] == 'Research Agent'
    assert row['executionSessionId'] == 'rt-1'
    assert native_execution_id(session) == 'rt-1'
    assert native_execution_id(session, prefer_native_identity=True) == 'nat-1'
    assert native_id(session) == 'nat-1'
    assert chat_files_identity(session) == 'rt-1'
    assert has_decoupled_execution_id(session) is True


def test_legacy_direct_external_session_never_falls_back_to_conversation_id():
    unbound = {
        'id': 'conv-ext-1',
        'status': 'idle',
        'externalAgent': {'id': 'soren', 'label': 'Soren', 'status': 'idle'},
    }
    participants = participants_for(unbound)
    assert len(participants) == 1
    assert participants[0] == {
        'id': 'soren',
        'kind': EXTERNAL_PARTICIPANT_KIND,
        'label': 'Soren',
        'executionSessionId': None,
        'status': 'idle',
        'capabilities': capabilities_dict(EXTERNAL_DIRECT_CAPABILITIES),
    }
    assert native_participant(unbound) is None
    assert native_execution_id(unbound) is None
    assert execution_session_id(unbound) is None
    assert execution_session_id(unbound, 'soren') is None
    assert has_decoupled_execution_id(unbound) is False
    # session_identity.native_id preserves its string-return contract for existing callers.
    assert native_id(unbound) == 'conv-ext-1'

    bound = {
        'id': 'conv-ext-1',
        'status': 'idle',
        'externalAgent': {
            'id': 'soren',
            'label': 'Soren',
            'status': 'working',
            'sessionId': 'remote-soren-42',
            'instanceId': 'inst-soren-1',
        },
    }
    assert execution_session_id(bound) == 'remote-soren-42'
    assert execution_session_id(bound, 'soren') == 'remote-soren-42'
    assert native_execution_id(bound) is None
    assert has_decoupled_execution_id(bound) is True
    assert participants_for(bound)[0]['instanceId'] == 'inst-soren-1'


def test_legacy_shared_external_room_requires_participant_id_for_execution_session():
    room = {
        'id': 'conv-room-1',
        'externalAgent': {
            'participation': 'shared',
            'label': 'Alpha, Beta',
            'status': 'idle',
            'participants': [
                {'id': 'alpha', 'label': 'Alpha', 'status': 'idle', 'sessionId': 'rem-a'},
                {'id': 'beta', 'label': 'Beta', 'status': 'working'},
            ],
        },
    }
    participants = participants_for(room)
    assert [p['id'] for p in participants] == ['alpha', 'beta']
    assert all(p['kind'] == EXTERNAL_PARTICIPANT_KIND for p in participants)
    assert all(p['capabilities'] == capabilities_dict(EXTERNAL_SHARED_CAPABILITIES) for p in participants)
    assert native_participant(room) is None
    assert native_execution_id(room) is None
    assert execution_session_id(room) is None  # Ambiguous across multiple participants
    assert execution_session_id(room, 'alpha') == 'rem-a'
    assert execution_session_id(room, 'beta') is None
    assert execution_session_id(room, 'missing') is None
    assert has_decoupled_execution_id(room, 'alpha') is True
    assert has_decoupled_execution_id(room, 'beta') is False
    assert is_mixed_conversation(room) is False
    assert is_multi_participant(room) is True


def test_explicit_mixed_participants_and_decoupled_native_execution_id(tmp_path):
    mixed = {
        'id': 'conv-mixed-1',
        'workspace': str(tmp_path),
        'participants': [
            make_native_participant(execution_session_id='exec-local-99', status='idle'),
            make_external_participant('soren', 'Soren', execution_session_id='exec-soren-7', shared=True, instance_id='inst-7'),
        ],
    }
    participants = participants_for(mixed)
    assert [p['id'] for p in participants] == [LOCAL_PARTICIPANT_ID, 'soren']
    assert [p['kind'] for p in participants] == [NATIVE_PARTICIPANT_KIND, EXTERNAL_PARTICIPANT_KIND]
    assert native_participant(mixed)['executionSessionId'] == 'exec-local-99'
    assert native_execution_id(mixed) == 'exec-local-99'
    assert native_execution_id(mixed, prefer_native_identity=True) == 'exec-local-99'
    assert native_id(mixed) == 'exec-local-99'
    assert chat_files_identity(mixed) == 'exec-local-99'
    assert view_path(tmp_path, mixed).parent.parent.name == 'exec-local-99'
    assert execution_session_id(mixed) is None
    assert execution_session_id(mixed, LOCAL_PARTICIPANT_ID) == 'exec-local-99'
    assert execution_session_id(mixed, 'soren') == 'exec-soren-7'
    assert has_decoupled_execution_id(mixed, LOCAL_PARTICIPANT_ID) is True
    assert has_decoupled_execution_id(mixed, 'soren') is True
    assert is_mixed_conversation(mixed) is True
    assert is_multi_participant(mixed) is True


def test_explicit_unbound_native_participant_does_not_fabricate_conversation_id():
    unbound_native = {
        'id': 'conv-unbound-native',
        'participants': [
            make_native_participant(execution_session_id=None),
            make_external_participant('soren', 'Soren', shared=True),
        ],
    }
    assert native_execution_id(unbound_native) is None
    assert execution_session_id(unbound_native, LOCAL_PARTICIPANT_ID) is None
    assert has_decoupled_execution_id(unbound_native, LOCAL_PARTICIPANT_ID) is False


def test_explicit_participants_returns_fresh_copies_and_handles_capability_overrides():
    session = {
        'id': 'conv-cap',
        'participants': [
            {'id': 'soren', 'kind': EXTERNAL_PARTICIPANT_KIND, 'capabilities': {'retry': False, 'bad': 'ignored'}},
        ],
    }
    first = participants_for(session)
    assert first[0]['label'] == 'soren'
    assert first[0]['status'] == 'idle'
    assert first[0]['capabilities']['retry'] is False
    assert 'bad' not in first[0]['capabilities']
    first[0]['capabilities']['retry'] = True
    # Mutating a projected dict never corrupts subsequent projections or templates.
    second = participants_for(session)
    assert second[0]['capabilities']['retry'] is False


def test_participants_for_never_hydrates_cold_record():
    class FailDb:
        def execute(self, *_args, **_kwargs):
            raise AssertionError('participants_for must not trigger ColdRecord hydration')

    record = ColdRecord({
        'id': 'conv-cold-1',
        'workspace': '/tmp/ws',
        'status': 'idle',
        MARKER: {'messages': {'$resource': 'a' * 64}},
    }, FailDb())
    rows = participants_for(record)
    assert len(rows) == 1
    assert rows[0]['kind'] == NATIVE_PARTICIPANT_KIND
    assert native_execution_id(record) == 'conv-cold-1'
    assert is_mixed_conversation(record) is False


@pytest.mark.parametrize('bad', [None, 'not-a-dict', 42, []])
def test_non_dict_inputs_are_safe(bad):
    assert participants_for(bad) == []
    assert native_participant(bad) is None
    assert participant_by_id(bad, 'local') is None
    assert native_execution_id(bad) is None
    assert execution_session_id(bad) is None
    assert has_decoupled_execution_id(bad) is False
    assert is_mixed_conversation(bad) is False
    assert is_multi_participant(bad) is False
