"""Contract tests for canonical conversation participants and execution-session identity."""
from dataclasses import fields
import json
from types import SimpleNamespace

import pytest

from amplifier_web import session_creation, session_projection
from amplifier_web.cold_display import ColdRecord, MARKER
from amplifier_web.conversation_participants import (
    EXTERNAL_PARTICIPANT_KIND,
    LOCAL_PARTICIPANT_ID,
    NATIVE_PARTICIPANT_KIND,
    _CAPABILITY_KEYS,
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
    ParticipantCapabilities,
)
from amplifier_web.session_files import chat_files_identity
from amplifier_web.session_identity import native_id
from amplifier_web.session_projection import hydrate, persist, view_path


def test_capabilities_dict_covers_every_participant_capabilities_field():
    expected_attrs = {f.name for f in fields(ParticipantCapabilities)}
    mapped_attrs = {attr for _, attr in _CAPABILITY_KEYS}
    assert mapped_attrs == expected_attrs
    assert len(capabilities_dict(NATIVE_CAPABILITIES)) == len(expected_attrs)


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
    assert native_execution_id(session, include_native_identity=False) == 'rt-1'
    assert native_id(session) == 'nat-1'
    assert chat_files_identity(session) == 'rt-1'
    assert has_decoupled_execution_id(session) is True


def test_native_identity_only_row_preserves_legacy_storage_and_creation_precedence(tmp_path):
    ws = tmp_path / 'ws'
    ws.mkdir()
    session = {
        'id': 'conv-only-1',
        'workspace': str(ws),
        'nativeIdentity': 'imported-child_foundation:file-ops',
        'messages': [{'id': 'm1', 'role': 'user', 'text': 'hello'}],
    }
    # native_execution_id with include_native_identity=False ignores nativeIdentity.
    assert native_execution_id(session, include_native_identity=False) == 'conv-only-1'
    assert native_execution_id(session) == 'imported-child_foundation:file-ops'
    assert native_id(session) == 'imported-child_foundation:file-ops'
    assert chat_files_identity(session) == 'imported-child_foundation:file-ops'

    # view_path stays on session['id'] (never routes through unvalidated nativeIdentity).
    vp = view_path(tmp_path, session)
    assert vp.parent.parent.name == 'conv-only-1'

    # DB-less persist() -> hydrate() round-trips cleanly without FileNotFoundError.
    persisted = persist(tmp_path, {'sessions': [session]}, {}, db=None)
    assert persisted['sessions'][0]['$view'] == 1
    assert 'runtimeSessionId' not in persisted['sessions'][0]
    hydrate(tmp_path, persisted, db=None)
    assert persisted['sessions'][0]['id'] == 'conv-only-1'
    assert persisted['sessions'][0]['messages'][0]['text'] == 'hello'


def test_session_creation_and_migrate_ignore_native_identity_without_runtime_id(tmp_path, monkeypatch):
    ws = tmp_path / 'ws'
    ws.mkdir()
    service = SimpleNamespace(data_dir=tmp_path)
    source = {'id': 'web-id', 'workspace': str(ws), 'bundle': 'work', 'nativeIdentity': 'foreign-nat-id'}

    # scheduled_controls reads sessions/<id>/control-state.json, not <nativeIdentity>.
    ctrl_dir = tmp_path / 'sessions' / 'web-id'
    ctrl_dir.mkdir(parents=True)
    (ctrl_dir / 'control-state.json').write_text(json.dumps({'mode': 'plan'}), encoding='utf-8')
    foreign_dir = tmp_path / 'sessions' / 'foreign-nat-id'
    foreign_dir.mkdir(parents=True)
    (foreign_dir / 'control-state.json').write_text(json.dumps({'mode': 'wrong'}), encoding='utf-8')
    ctrl = session_creation.scheduled_controls(service, source, selection={})
    assert ctrl['controls']['mode'] == 'plan'

    # template reads sessions/<id>/effective-configuration.json, not <nativeIdentity>.
    (ctrl_dir / 'effective-configuration.json').write_text(json.dumps({'session': {'marker': 'web'}}), encoding='utf-8')
    (foreign_dir / 'effective-configuration.json').write_text(json.dumps({'session': {'marker': 'foreign'}}), encoding='utf-8')
    tpl, _ = session_creation.template(service, source)
    assert tpl['plan']['session']['marker'] == 'web'

    # apply writes under sessions/<id>/, not <nativeIdentity> (spy write_private for Windows owned_root safety).
    written = []
    monkeypatch.setattr(session_creation, 'write_private', lambda path, _text, **_kw: written.append(path))
    target = {'id': 'target-web', 'workspace': str(ws), 'nativeIdentity': 'target-nat'}
    session_creation.apply(service, target, {'plan': {'session': {}}, 'controls': {'mode': 'focus'}})
    assert written == [
        tmp_path / 'sessions' / 'target-web' / 'configuration.json',
        tmp_path / 'sessions' / 'target-web' / 'control-state.json',
    ]

    # _project_host_policy prefers runtimeSessionId over nativeIdentity.
    policy_sids = []
    from amplifier_web.host import config as host_config
    real_read_config = host_config.read_config

    def spy_read_config(workspace, *, session_id=None, **kwargs):
        policy_sids.append(session_id)
        return real_read_config(workspace, session_id=session_id, **kwargs)

    monkeypatch.setattr(host_config, 'read_config', spy_read_config)
    session_creation._project_host_policy(
        service,
        {'id': 'p-conv', 'workspace': str(ws), 'runtimeSessionId': 'p-rt', 'nativeIdentity': 'p-nat'},
        {'tools': []},
    )
    assert policy_sids == ['p-rt']

    # source_settings resolves settings_paths using session['id'], not nativeIdentity.
    seen_session_ids = []
    real_settings_paths = session_creation.settings_paths

    def spy_settings_paths(workspace, *, session_id=None, **kwargs):
        seen_session_ids.append(session_id)
        return real_settings_paths(workspace, session_id=session_id, **kwargs)

    monkeypatch.setattr(session_creation, 'settings_paths', spy_settings_paths)
    assert session_creation.source_settings(service, source, {'tools': []}) == {}
    assert seen_session_ids == ['web-id']

    # migrate keys workspaces by runtimeSessionId or id, never nativeIdentity.
    migrated = []

    class FakeStore:
        def _migrate(self, sid):
            migrated.append(sid)

    monkeypatch.setattr(session_projection.SessionStore, 'for_app', lambda _home, _ws: FakeStore())
    (ctrl_dir / 'checkpoint.json').write_text(json.dumps({'metadata': {}}), encoding='utf-8')
    (foreign_dir / 'checkpoint.json').write_text(json.dumps({'metadata': {}}), encoding='utf-8')
    session_projection.migrate(tmp_path, {'sessions': [source]})
    assert migrated == ['web-id']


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

    # Single-member shared room is still shared/multi-participant and requires participant_id,
    # even after attaching its canonical participants projection (PR 3B dual-format compatibility).
    single_shared = {
        'id': 'conv-room-single',
        'externalAgent': {
            'participation': 'shared',
            'participants': [{'id': 'solo', 'label': 'Solo', 'sessionId': 'rem-solo'}],
        },
    }
    assert is_multi_participant(single_shared) is True
    assert execution_session_id(single_shared) is None
    assert execution_session_id(single_shared, 'solo') == 'rem-solo'
    dual = {**single_shared, 'participants': participants_for(single_shared)}
    assert is_multi_participant(dual) is True
    assert execution_session_id(dual) is None
    assert execution_session_id(dual, 'solo') == 'rem-solo'


def test_explicit_mixed_participants_and_decoupled_native_execution_id(tmp_path):
    ws = tmp_path / 'ws'
    ws.mkdir()
    mixed = {
        'id': 'conv-mixed-1',
        'workspace': str(ws),
        'messages': [{'id': 'm1', 'role': 'user', 'text': 'hi mixed'}],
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
    assert native_execution_id(mixed, include_native_identity=False) == 'exec-local-99'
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

    # DB-less persist() -> hydrate() preserves decoupled sidecar lookup identity.
    persisted = persist(tmp_path, {'sessions': [mixed]}, {}, db=None)
    assert persisted['sessions'][0]['runtimeSessionId'] == 'exec-local-99'
    hydrate(tmp_path, persisted, db=None)
    assert persisted['sessions'][0]['id'] == 'conv-mixed-1'
    assert persisted['sessions'][0]['messages'][0]['text'] == 'hi mixed'


@pytest.mark.parametrize('legacy_runtime_id,explicit_exec_id,expected_sidecar_id', [
    ('ABSENT', 'exec-new', 'exec-new'),
    (None, 'exec-new', 'exec-new'),
    ('exec-old', 'exec-new', 'exec-new'),
    ('exec-old', None, 'conv-rt-case'),
])
def test_dbless_persist_hydrate_roundtrips_explicit_participants_with_stale_runtime_id(
    tmp_path, legacy_runtime_id, explicit_exec_id, expected_sidecar_id,
):
    ws = tmp_path / 'ws'
    ws.mkdir()
    session = {
        'id': 'conv-rt-case',
        'workspace': str(ws),
        'messages': [{'id': 'm1', 'role': 'user', 'text': 'roundtrip'}],
        'participants': [make_native_participant(execution_session_id=explicit_exec_id)],
    }
    if legacy_runtime_id != 'ABSENT':
        session['runtimeSessionId'] = legacy_runtime_id

    persisted = persist(tmp_path, {'sessions': [session]}, {}, db=None)
    assert persisted['sessions'][0]['runtimeSessionId'] == expected_sidecar_id
    hydrate(tmp_path, persisted, db=None)
    assert persisted['sessions'][0]['id'] == 'conv-rt-case'
    assert persisted['sessions'][0]['messages'][0]['text'] == 'roundtrip'


def test_persist_history_managed_catalog_id_prefers_native_identity(tmp_path):
    import uuid
    expected_catalog_id = uuid.uuid5(uuid.NAMESPACE_URL, 'amplifier-session:proj-1/nat-canon').hex
    # When session['id'] equals the nativeIdentity-derived catalog ID (and no other customization),
    # persist() treats the historyManaged row as uncustomized and omits it.
    row = {
        'id': expected_catalog_id,
        'historyManaged': True,
        'nativeProject': 'proj-1',
        'nativeIdentity': 'nat-canon',
        'runtimeSessionId': 'rt-other',
        'nativeRevision': [10**9],
        'recentActivityAt': 0,
        'titleSource': 'native',
    }
    saved = persist(tmp_path, {'sessions': [row]}, {}, db=None)
    assert saved['sessions'] == []


def test_single_explicit_external_participant_gets_direct_capabilities():
    session = {
        'id': 'conv-ext-direct',
        'participants': [{'id': 'soren', 'kind': EXTERNAL_PARTICIPANT_KIND, 'executionSessionId': 'rem-1'}],
    }
    rows = participants_for(session)
    assert len(rows) == 1
    assert rows[0]['capabilities'] == capabilities_dict(EXTERNAL_DIRECT_CAPABILITIES)
    assert rows[0]['capabilities']['retry'] is True
    assert execution_session_id(session) == 'rem-1'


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


def test_explicit_participants_returns_fresh_copies_and_filters_capabilities():
    session = {
        'id': 'conv-cap',
        'participants': [
            {
                'id': 'soren',
                'kind': EXTERNAL_PARTICIPANT_KIND,
                'capabilities': {'retry': False, 'workers': 1, 'unknownFlag': True, 'bad': 'ignored'},
            },
        ],
    }
    first = participants_for(session)
    assert first[0]['label'] == 'soren'
    assert first[0]['status'] == 'idle'
    assert first[0]['capabilities']['retry'] is False
    assert first[0]['capabilities']['workers'] is False  # int 1 rejected; default preserved
    assert 'unknownFlag' not in first[0]['capabilities']
    assert 'bad' not in first[0]['capabilities']
    first[0]['capabilities']['retry'] = True
    # Mutating a projected dict never corrupts subsequent projections or templates.
    second = participants_for(session)
    assert second[0]['capabilities']['retry'] is False


@pytest.mark.parametrize('bad_participants', [
    # Unhashable JSON kinds must never raise TypeError.
    [{'id': 'a', 'kind': []}],
    [{'id': 'a', 'kind': {}}],
    [{'id': 'a', 'kind': 123}],
    # Blank / whitespace-only IDs.
    [{'id': '   ', 'kind': NATIVE_PARTICIPANT_KIND}],
    # Duplicate participant IDs in both orderings must not produce contradictory IDs.
    [
        {'id': LOCAL_PARTICIPANT_ID, 'kind': EXTERNAL_PARTICIPANT_KIND, 'executionSessionId': 'ext-1'},
        {'id': LOCAL_PARTICIPANT_ID, 'kind': NATIVE_PARTICIPANT_KIND, 'executionSessionId': 'nat-1'},
    ],
    [
        {'id': LOCAL_PARTICIPANT_ID, 'kind': NATIVE_PARTICIPANT_KIND, 'executionSessionId': 'nat-1'},
        {'id': LOCAL_PARTICIPANT_ID, 'kind': EXTERNAL_PARTICIPANT_KIND, 'executionSessionId': 'ext-1'},
    ],
    # Multiple native participants are rejected.
    [
        {'id': 'local-1', 'kind': NATIVE_PARTICIPANT_KIND, 'executionSessionId': 'nat-1'},
        {'id': 'local-2', 'kind': NATIVE_PARTICIPANT_KIND, 'executionSessionId': 'nat-2'},
    ],
])
def test_malformed_or_ambiguous_explicit_participants_are_rejected_cleanly(bad_participants):
    session = {'id': 'conv-malformed', 'participants': bad_participants}
    # Falls back cleanly to legacy native single-participant projection without raising or contradicting.
    rows = participants_for(session)
    assert len(rows) == 1
    assert rows[0]['id'] == LOCAL_PARTICIPANT_ID
    assert rows[0]['kind'] == NATIVE_PARTICIPANT_KIND
    assert native_execution_id(session) == 'conv-malformed'
    assert execution_session_id(session, LOCAL_PARTICIPANT_ID) == 'conv-malformed'


def test_whitespace_values_and_factory_validation():
    with pytest.raises(ValueError):
        make_native_participant(participant_id='')
    with pytest.raises(ValueError):
        make_external_participant('   ', 'Blank')
    p = make_native_participant(execution_session_id='   ', label='   ', status='   ', instance_id='   ')
    assert p['executionSessionId'] is None
    assert p['label'] == 'Amplifier'
    assert p['status'] == 'idle'
    assert 'instanceId' not in p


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
