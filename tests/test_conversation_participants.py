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
    session_creation._project_host_policy(
        service,
        {'id': 'p-conv2', 'workspace': str(ws), 'nativeIdentity': 'p-nat-only'},
        {'tools': []},
    )
    assert policy_sids == ['p-rt', 'p-nat-only']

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


def test_sparse_explicit_entry_in_shared_room_gets_shared_capabilities():
    sparse_shared = {
        'id': 'conv-sparse-shared',
        'externalAgent': {'participation': 'shared', 'participants': [{'id': 'soren', 'label': 'Soren'}]},
        'participants': [{'id': 'soren', 'kind': EXTERNAL_PARTICIPANT_KIND}],
    }
    rows = participants_for(sparse_shared)
    assert len(rows) == 1
    assert rows[0]['capabilities'] == capabilities_dict(EXTERNAL_SHARED_CAPABILITIES)
    assert rows[0]['capabilities']['retry'] is False


def test_interrupted_stream_author_and_settle_stream_across_shapes():
    from amplifier_web.conversation_participants import interrupted_stream_author
    from amplifier_web.service import settle_stream

    # 1. Native single-participant chat omits agentId/agentLabel.
    native = {
        'id': 'n1', 'streaming': 'partial native', 'streamingInputId': 'in-1',
        'messages': [{'id': 'm1', 'role': 'user', 'inputId': 'in-1', 'text': 'hi'}],
    }
    assert interrupted_stream_author(native, 'in-1') == {}
    settle_stream(native)
    assert 'agentId' not in native['messages'][-1]
    assert native['messages'][-1]['text'] == '[Interrupted response]\n\npartial native'

    # 2. Direct external chat attributes its sole binding even without a matching user message.
    direct = {
        'id': 'e1', 'streaming': 'partial soren', 'streamingInputId': 'in-2',
        'externalAgent': {'id': 'soren', 'label': 'Soren'},
        'messages': [],
    }
    assert interrupted_stream_author(direct, 'in-2') == {'agentId': 'soren', 'agentLabel': 'Soren'}
    settle_stream(direct)
    assert direct['messages'][-1]['agentId'] == 'soren'
    assert direct['messages'][-1]['agentLabel'] == 'Soren'

    # 3. Shared external room attributes the addressed recipientAgentId and never crashes when missing.
    shared = {
        'id': 'r1',
        'externalAgent': {
            'participation': 'shared',
            'participants': [{'id': 'alpha', 'label': 'Alpha'}, {'id': 'beta', 'label': 'Beta'}],
        },
        'messages': [
            {'id': 'u1', 'role': 'user', 'inputId': 'in-a', 'recipientAgentId': 'beta', 'text': '@beta hi'},
            {'id': 'u2', 'role': 'user', 'inputId': 'in-none', 'text': 'everyone hi'},
        ],
    }
    assert interrupted_stream_author(shared, 'in-a') == {'agentId': 'beta', 'agentLabel': 'Beta'}
    assert interrupted_stream_author(shared, 'in-none') == {}
    assert interrupted_stream_author(shared, 'in-missing') == {}

    # 4. Mixed room with explicit participants[] attributes the addressed participant.
    mixed = {
        'id': 'm1',
        'participants': [
            make_native_participant(execution_session_id='exec-local'),
            make_external_participant('soren', 'Soren', shared=True),
        ],
        'messages': [
            {'id': 'u1', 'role': 'user', 'inputId': 'in-s', 'recipientAgentId': 'soren', 'text': '@soren'},
            {'id': 'u2', 'role': 'user', 'inputId': 'in-l', 'recipientAgentId': LOCAL_PARTICIPANT_ID, 'text': '@local'},
        ],
    }
    assert interrupted_stream_author(mixed, 'in-s') == {'agentId': 'soren', 'agentLabel': 'Soren'}
    assert interrupted_stream_author(mixed, 'in-l') == {'agentId': LOCAL_PARTICIPANT_ID, 'agentLabel': 'Amplifier'}
    assert interrupted_stream_author(None, 'in-s') == {}


def test_read_time_participants_projections_in_browser_state_detail_and_inspect(tmp_path):
    from amplifier_web import browser_detail, browser_state, session_health

    ws = tmp_path / 'ws'
    ws.mkdir()

    # Native legacy row: summary & detail project canonical participants without mutating source row.
    native = {'id': 'conv-n1', 'workspace': str(ws), 'title': 'Native', 'status': 'idle', 'messages': [], 'workers': [], 'approvals': []}
    sum_n = browser_state.summary(native)
    assert 'participants' not in native
    assert len(sum_n['participants']) == 1
    assert sum_n['participants'][0]['kind'] == NATIVE_PARTICIPANT_KIND
    assert sum_n['participants'][0]['executionSessionId'] == 'conv-n1'

    det_n = browser_detail.project(native)
    assert det_n['participants'] == sum_n['participants']
    assert 'participants' not in native

    # ColdRecord detail projection does not hydrate retired fields.
    class FailDb:
        def execute(self, *_args, **_kwargs):
            raise AssertionError('project() must not hydrate cold messages for participants')

    cold_native = ColdRecord({
        'id': 'conv-cold', 'workspace': str(ws), 'title': 'Cold', 'status': 'idle',
        MARKER: {'messages': {'$resource': 'b' * 64}},
    }, FailDb())
    det_cold = browser_detail.project(cold_native, message_overlay={'messages': []}, work_overlay={})
    assert det_cold['participants'][0]['id'] == LOCAL_PARTICIPANT_ID

    # External direct row in browser_state.snapshot (both summary & selected/full session_id paths).
    ext = {
        'id': 'conv-e1', 'workspace': str(ws), 'title': 'Soren Chat', 'status': 'idle',
        'messages': [], 'workers': [], 'approvals': [], 'sessionKind': 'root',
        'externalAgent': {'id': 'soren', 'label': 'Soren', 'status': 'idle', 'sessionId': 'rem-42'},
    }
    state = {
        'sessions': [native, ext],
        'workspaces': [{'id': 'w1', 'path': str(ws), 'name': 'ws', 'available': True}],
        'selectedSessionId': 'conv-e1',
        'selectedWorkspaceId': 'w1',
        'settings': {'bundle': 'work', 'workspace': str(ws)},
        'view': {},
    }
    snap = browser_state.snapshot(state, derived={})
    by_id = {row['id']: row for row in snap['sessions']}
    assert by_id['conv-e1']['participants'][0]['id'] == 'soren'
    assert by_id['conv-e1']['participants'][0]['executionSessionId'] == 'rem-42'
    assert by_id['conv-e1']['externalAgent']['sessionId'] == 'rem-42'
    assert 'participants' not in ext

    # Explicit session_id full-session path also includes participants without mutating source.
    snap_full = browser_state.snapshot(state, derived={}, session_id='conv-e1')
    full_ext = next(row for row in snap_full['sessions'] if row['id'] == 'conv-e1')
    assert full_ext['participants'][0]['id'] == 'soren'
    assert 'participants' not in ext

    # ProjectionCache.detail() emits live participants on both cache miss and cache hit.
    from amplifier_web.state_projections import StateProjections
    cache = StateProjections()
    first_detail = cache.detail(ext)
    assert first_detail['participants'][0]['status'] == 'idle'
    ext['externalAgent']['status'] = 'working'
    second_detail = cache.detail(ext)
    assert second_detail['participants'][0]['status'] == 'working'
    assert 'participants' not in ext

    # inspect_session includes canonical participants and resolves decoupled explicit native executionSessionId.
    mixed = {
        'id': 'conv-m1', 'workspace': str(ws), 'title': 'Mixed', 'status': 'idle',
        'participants': [
            make_native_participant(execution_session_id='exec-native-77'),
            make_external_participant('soren', 'Soren', execution_session_id='exec-soren-88', shared=True),
        ],
    }
    report = session_health.inspect_session(tmp_path, mixed)
    assert report['sessionId'] == 'conv-m1'
    assert report['runtimeSessionId'] == 'exec-native-77'
    assert [p['id'] for p in report['participants']] == [LOCAL_PARTICIPANT_ID, 'soren']


def test_chat_agents_recognizes_explicit_participants_and_observation_fact():
    from amplifier_web import chat_agents

    # Single explicit external participant -> primary external entry, participantsKnown=True.
    single_ext = {
        'id': 'e1',
        'participants': [make_external_participant('soren', 'Soren', execution_session_id='rem-1')],
    }
    summary_single, terms_single = chat_agents.build(single_ext)
    assert summary_single['primary'] == {'id': 'external:soren', 'label': 'Soren'}
    assert summary_single['participants'] == []
    assert summary_single['participantsKnown'] is True
    assert 'Soren' in terms_single

    # Mixed native + external room -> native primary + ran external participant in agentSummary.participants.
    mixed = {
        'id': 'm1',
        'bundle': 'work',
        'participants': [
            make_native_participant(execution_session_id='exec-1'),
            make_external_participant('soren', 'Soren', execution_session_id='rem-1', shared=True),
            make_external_participant('idle-agent', 'Idle Agent', execution_session_id=None, shared=True),
        ],
    }
    summary_mixed, _ = chat_agents.build(mixed)
    assert summary_mixed['primary'] == {'id': 'work', 'label': 'Amplifier'}
    assert summary_mixed['participants'] == [{'id': 'external:soren', 'label': 'Soren', 'count': 1}]
    assert summary_mixed['participantsKnown'] is True

    # observation_fact changes when an explicit external participant binds/runs.
    before = chat_agents.observation_fact(mixed)
    mixed_after = {
        **mixed,
        'participants': [
            make_native_participant(execution_session_id='exec-1'),
            make_external_participant('soren', 'Soren', execution_session_id='rem-1', shared=True),
            make_external_participant('idle-agent', 'Idle Agent', execution_session_id='rem-2', shared=True),
        ],
    }
    assert chat_agents.observation_fact(mixed_after) != before

    # Precedence: explicit participants[] wins over a stale legacy externalAgent dict,
    # matching participants_for() and capabilities_for().
    dual_mixed = {
        **mixed,
        'externalAgent': {'id': 'legacy-only', 'label': 'Legacy Only', 'sessionId': 'rem-legacy'},
    }
    dual_summary, _ = chat_agents.build(dual_mixed)
    assert dual_summary['primary'] == {'id': 'work', 'label': 'Amplifier'}
    assert dual_summary['participants'] == [{'id': 'external:soren', 'label': 'Soren', 'count': 1}]
    assert chat_agents.observation_fact(dual_mixed)[0][0] == 'participants'


def test_history_directory_summary_preserves_explicit_participants_for_dormant_rows():
    from amplifier_web import browser_state, history_directory

    ext_only = {'id': 'conv-ext', 'participants': [make_external_participant('alpha', 'Alpha', execution_session_id='rem-a')]}
    mixed = {
        'id': 'conv-mix',
        'participants': [
            make_native_participant(execution_session_id='exec-n'),
            make_external_participant('soren', 'Soren', execution_session_id='rem-s', shared=True),
        ],
    }
    decoupled_native = {'id': 'conv-dec', 'participants': [make_native_participant(execution_session_id='exec-dec')]}

    ext_proj = browser_state.summary(history_directory.summary(ext_only))['participants']
    assert len(ext_proj) == 1 and ext_proj[0]['kind'] == EXTERNAL_PARTICIPANT_KIND and ext_proj[0]['id'] == 'alpha'

    mix_proj = browser_state.summary(history_directory.summary(mixed))['participants']
    assert [p['id'] for p in mix_proj] == [LOCAL_PARTICIPANT_ID, 'soren']

    dec_proj = browser_state.summary(history_directory.summary(decoupled_native))['participants']
    assert dec_proj[0]['executionSessionId'] == 'exec-dec'


def test_settle_stream_hydrates_cold_messages_and_preserves_shared_and_direct_edges():
    import hashlib
    import sqlite3
    from amplifier_web.conversation_participants import interrupted_stream_author
    from amplifier_web.service import settle_stream

    # 1. ColdRecord with retired messages still resolves recipientAgentId during settle_stream().
    db = sqlite3.connect(':memory:')
    try:
        db.execute('CREATE TABLE state_resources (id TEXT PRIMARY KEY, value TEXT)')
        encoded = json.dumps(
            [{'id': 'u1', 'role': 'user', 'inputId': 'in-cold', 'recipientAgentId': 'beta', 'text': '@beta hi'}],
            ensure_ascii=False, sort_keys=True, separators=(',', ':'),
        )
        digest = hashlib.sha256(encoded.encode()).hexdigest()
        db.execute('INSERT INTO state_resources VALUES (?, ?)', (digest, encoded))
        cold_shared = ColdRecord({
            'id': 'r-cold',
            'streaming': 'partial beta',
            'streamingInputId': 'in-cold',
            'externalAgent': {
                'participation': 'shared',
                'participants': [{'id': 'alpha', 'label': 'Alpha'}, {'id': 'beta', 'label': 'Beta'}],
            },
            MARKER: {'messages': {'$resource': digest}},
        }, db)
        settle_stream(cold_shared)
        assert cold_shared['messages'][-1]['agentId'] == 'beta'
        assert cold_shared['messages'][-1]['agentLabel'] == 'Beta'
    finally:
        db.close()

    # 2. Single-member shared room with no matching user message omits attribution (parity with legacy).
    single_shared = {
        'id': 'r-solo',
        'streaming': 'orphan stream',
        'streamingInputId': 'missing-input',
        'externalAgent': {'participation': 'shared', 'participants': [{'id': 'solo', 'label': 'Solo'}]},
        'messages': [],
    }
    assert interrupted_stream_author(single_shared, 'missing-input') == {}
    settle_stream(single_shared)
    assert 'agentId' not in single_shared['messages'][-1]

    # 3. Direct external chat with mismatched recipientAgentId omits attribution cleanly.
    direct_mismatch = {
        'id': 'e-mismatch',
        'externalAgent': {'id': 'soren', 'label': 'Soren'},
        'messages': [{'id': 'u1', 'role': 'user', 'inputId': 'in-x', 'recipientAgentId': 'other', 'text': 'hi'}],
    }
    assert interrupted_stream_author(direct_mismatch, 'in-x') == {}


def test_dict_get_bypasses_overridden_get_in_capabilities_and_participants():
    from amplifier_web.participant_capabilities import capabilities_for

    class GuardedDict(dict):
        def get(self, *_args, **_kwargs):
            raise AssertionError('Must use dict.get, not .get(), to avoid ColdRecord hydration')

    row = GuardedDict({
        'id': 'g1',
        'participants': [make_native_participant(execution_session_id='exec-g1')],
    })
    assert capabilities_for(row) is NATIVE_CAPABILITIES
    assert participants_for(row)[0]['executionSessionId'] == 'exec-g1'
    assert native_execution_id(row) == 'exec-g1'


async def test_live_service_transports_and_mixed_and_explicit_external_guards(tmp_path, monkeypatch):
    from amplifier_web.errors import AppError
    from amplifier_web.service import AppService

    ws = tmp_path / 'ws'
    ws.mkdir()
    data_dir = tmp_path / 'data'
    monkeypatch.setenv('AMPLIFIER_UNIFIED_HOME', str(data_dir))
    app = AppService(data_dir, workspace=str(ws))
    try:
        created = await app.dispatch('session.create', {'workspace': str(ws), 'title': 'Live check'})
        sid = created['result']['sessionId']

        # All three public transport projections expose identical participants without mutating stored state.
        stored = app._session(sid, hydrate=False)
        assert 'participants' not in stored
        from_browser = next(row for row in app.browser_state()['sessions'] if row['id'] == sid)['participants']
        from_browser_full = next(row for row in app.browser_state(sid)['sessions'] if row['id'] == sid)['participants']
        from_session_state = app.session_state(sid)['sessions'][0]['participants']
        assert from_browser == from_browser_full == from_session_state
        assert from_session_state[0]['kind'] == NATIVE_PARTICIPANT_KIND
        assert from_session_state[0]['executionSessionId'] == sid
        assert 'participants' not in stored

        # Mixed room with explicit participants[] enforces MIXED_SHARED_CAPABILITIES at dispatch().
        mixed_row = app._session(sid)
        mixed_row['participants'] = [
            make_native_participant(execution_session_id=sid),
            make_external_participant('soren', 'Soren', shared=True),
        ]
        with pytest.raises(AppError, match='shared multi-participant conversations'):
            await app.dispatch('call.start', {'sessionId': sid})
        with pytest.raises(AppError, match='shared multi-participant conversations'):
            await app.dispatch('conversation.retry', {'sessionId': sid, 'inputId': 'in-1'})

        # Explicit external-only row without legacy externalAgent fails closed (never KeyError).
        mixed_row['participants'] = [make_external_participant('soren', 'Soren')]
        with pytest.raises(AppError, match='external ACP participant'):
            await app.dispatch('call.start', {'sessionId': sid})
        with pytest.raises(AppError, match='no configured ACP binding'):
            await app.dispatch('conversation.send', {'sessionId': sid, 'text': 'hello'})

        # Explicit external-only row with empty or malformed externalAgent bindings fails closed (never KeyError/TypeError).
        for bad_binding in ({}, {'participants': []}, {'participants': [{}]}, {'id': 'foo', 'participants': 'bad'}):
            mixed_row['externalAgent'] = bad_binding
            with pytest.raises(AppError, match='no configured ACP binding'):
                await app.dispatch('conversation.send', {'sessionId': sid, 'text': 'hello'})

        # Explicit shared external roster overrides stale legacy direct externalAgent for retry guard.
        mixed_row['externalAgent'] = {'id': 'foo', 'label': 'Foo'}
        mixed_row['participants'] = [
            make_external_participant('foo', 'Foo', shared=True),
            make_external_participant('bar', 'Bar', shared=True),
        ]
        with pytest.raises(AppError, match='shared external conversations'):
            await app.dispatch('conversation.retry', {'sessionId': sid, 'inputId': 'in-1'})

        # detail_facts() and chat_agents.summaries() both observe explicit participants[].
        from amplifier_web import chat_agents
        from amplifier_web.state_projections import detail_facts

        facts_two = detail_facts(mixed_row)
        mixed_row['participants'] = [make_external_participant('soren', 'Soren', execution_session_id='rem-1')]
        assert detail_facts(mixed_row) != facts_two
        mixed_row.pop('externalAgent', None)
        summaries = chat_agents.summaries(app.state, [mixed_row])
        assert summaries[sid][0]['primary'] == {'id': 'external:soren', 'label': 'Soren'}
    finally:
        await app.close()


def test_native_participant_status_canonical_helper():
    from amplifier_web.cold_display import ColdRecord
    from amplifier_web.conversation_participants import (
        make_external_participant,
        make_native_participant,
        native_participant_status,
    )

    assert native_participant_status(None) == 'idle'
    assert native_participant_status({'id': 'n1'}) == 'idle'
    assert native_participant_status({'id': 'n1', 'status': None}) == 'idle'
    assert native_participant_status({'id': 'n1', 'status': '   '}) == 'idle'
    assert native_participant_status({'id': 'n1', 'status': 123}) == 'idle'
    assert native_participant_status({'id': 'n1', 'status': 'working'}) == 'working'
    assert native_participant_status({'id': 'n1', 'status': 'paused'}) == 'paused'
    assert native_participant_status({
        'id': 'ext1', 'status': 'working', 'externalAgent': {'id': 'soren', 'label': 'Soren'},
    }) == 'working'
    mixed = {
        'id': 'm1',
        'status': 'working',
        'participants': [
            make_native_participant(execution_session_id='exec-1', status='paused'),
            make_external_participant('soren', 'Soren', status='working', shared=True),
        ],
    }
    assert native_participant_status(mixed) == 'paused'
    class FailDb:
        def execute(self, *_args, **_kwargs):
            raise AssertionError('ColdRecord must not hydrate')

    cold = ColdRecord({**mixed, MARKER: {'messages': {'$resource': 'a' * 64}}}, FailDb())
    assert native_participant_status(cold) == 'paused'
