"""Tests for Amplifier design language docs, developerMode preference, and coordination.list(agent=...) parity."""
from __future__ import annotations

import builtins
import json
from pathlib import Path
import uuid

import pytest

from amplifier_web import appearance_preferences, cold_display, shell_modules
from amplifier_web.service import ACTION_DEFINITIONS, AppError, AppService
from test_automatic_history import app_factory, native_session, refresh_kind  # noqa: F401

REPO_ROOT = Path(__file__).resolve().parent.parent


# ---------------------------------------------------------------------------
# 1. Design Language Docs & CX8 Product Naming Rules
# ---------------------------------------------------------------------------


def test_design_language_doc_and_cx8_references():
    design_doc = REPO_ROOT / 'docs' / 'shell' / 'design-language.md'
    assert design_doc.is_file()
    text = design_doc.read_text(encoding='utf-8')
    for heading in (
        '# Amplifier Design Language',
        '## 1. Product Naming (CX8)',
        '## 2. Flat Hairline-Divided Sections vs. Bordered Cards',
        '## 3. Chrome & Canvas Header',
        '## 4. Settings Forms & Sub-Options',
        '## 5. Universal Session Links & Copy/Open Affordances',
    ):
        assert heading in text
    assert 'Never use in user-facing copy' in text
    assert '`amplifier-unified`' in text
    assert 'amplifier://sessions/<machine>/<id>' in text

    agents_md = (REPO_ROOT / 'AGENTS.md').read_text(encoding='utf-8')
    assert 'docs/shell/design-language.md' in agents_md
    assert 'Product naming (CX8)' in agents_md
    assert 'Amplifier' in agents_md
    assert '"Unified"' in agents_md

    shell_readme = (REPO_ROOT / 'docs' / 'shell' / 'README.md').read_text(encoding='utf-8')
    assert 'design-language.md' in shell_readme
    assert 'CX8' in shell_readme
    assert '"Unified"' in shell_readme


# ---------------------------------------------------------------------------
# 2. developerMode: bool = False in Presentation Preferences
# ---------------------------------------------------------------------------


def test_developer_mode_schema_and_default():
    presentation_props = shell_modules.COMPOSITION['properties']['presentation']['properties']
    assert presentation_props['developerMode'] == {'type': 'boolean'}
    assert appearance_preferences.DEFAULTS['developerMode'] is False
    assert 'developerMode' in appearance_preferences._LEGACY_OPTIONAL_DEFAULTS


async def test_developer_mode_persists_and_rejects_non_boolean(tmp_path):
    service = AppService(tmp_path / 'data', workspace=tmp_path)
    try:
        service.clients.attach('browser-1')
        initial = service.appearance.read('browser-1')
        assert initial['shared']['values']['developerMode'] is False
        assert initial['effective']['developerMode'] is False

        with service.clients.bind('browser-1'):
            receipt = await service.dispatch(
                'appearance.preferences.update',
                {
                    'scope': 'shared',
                    'expectedRevision': initial['shared']['revision'],
                    'patch': {'developerMode': True},
                },
                include_state=False,
            )
            assert receipt['accepted'] is True
            assert service.appearance.read('browser-1')['effective']['developerMode'] is True

            with pytest.raises(AppError):
                await service.dispatch(
                    'appearance.preferences.update',
                    {
                        'scope': 'shared',
                        'expectedRevision': service.appearance.read('browser-1')['shared']['revision'],
                        'patch': {'developerMode': 'yes'},
                    },
                    include_state=False,
                )
    finally:
        await service.close()

    reopened = AppService(tmp_path / 'data', workspace=tmp_path)
    try:
        assert reopened.appearance.error is None
        assert reopened.appearance.shared()['values']['developerMode'] is True
    finally:
        await reopened.close()


async def test_legacy_v2_profiles_without_developer_mode_upgrade_cleanly(tmp_path):
    data_dir = tmp_path / 'data'
    service = AppService(data_dir, workspace=tmp_path)
    try:
        owner = service.appearance.owner
        legacy_values = {
            k: v for k, v in appearance_preferences.DEFAULTS.items() if k != 'developerMode'
        }
        assert 'developerMode' not in legacy_values
        service.shell.db.execute(
            'INSERT OR REPLACE INTO shell_records VALUES (?,?,?)',
            (
                'preferences',
                appearance_preferences.PREFERENCES_KEY,
                json.dumps({'owner': owner, 'revision': 3, 'values': legacy_values}),
            ),
        )
        service.shell.db.commit()
    finally:
        await service.close()

    upgraded = AppService(data_dir, workspace=tmp_path)
    try:
        assert upgraded.appearance.error is None
        shared = upgraded.appearance.shared()
        assert shared['revision'] == 3
        assert shared['values']['developerMode'] is False

        upgraded.clients.attach('legacy-browser')
        current = upgraded.appearance.read('legacy-browser')
        with upgraded.clients.bind('legacy-browser'):
            receipt = await upgraded.dispatch(
                'appearance.client.report',
                {
                    'generation': current['generation'],
                    'revision': 1,
                    'storageVersion': uuid.uuid4().hex,
                    'activeScope': 'client',
                    'values': legacy_values,
                    'status': 'ready',
                },
                origin='ui',
                include_state=False,
            )
            assert receipt['accepted'] is True
        after = upgraded.appearance.read('legacy-browser')
        assert after['activeScope'] == 'client'
        assert after['local']['values']['developerMode'] is False
        assert after['effective']['developerMode'] is False
    finally:
        await upgraded.close()


# ---------------------------------------------------------------------------
# 3. coordination.list(agent=...) Parity & Coverage Honesty
# ---------------------------------------------------------------------------


def _seed_agent_sessions(service):
    primary_foundation = service._new_session({'title': 'Foundation Root'})
    primary_foundation.update(bundle='foundation', agentRoster=[])

    with_explorer = service._new_session({'title': 'Delegated Explorer'})
    with_explorer.update(bundle='work', agentRoster=[['run-exp-1', 'foundation:explorer']])

    with_child = service._new_session({'title': 'Indexed Child Parent'})
    with_child.update(bundle='work', agentRoster=[])
    child_session = service._new_session({'title': 'Child Run'})
    child_session.update(
        sessionKind='worker',
        parentId=with_child['id'],
        nativeParentId=with_child['id'],
        agentName='zen-architect',
    )

    legacy_unknown = service._new_session({'title': 'Legacy Chat'})
    legacy_unknown.pop('agentRoster', None)
    legacy_unknown['bundle'] = 'work'

    service.state['sessions'] = [
        primary_foundation,
        with_explorer,
        with_child,
        child_session,
        legacy_unknown,
    ]
    service.state['selectedSessionId'] = primary_foundation['id']
    service._publish()
    return primary_foundation, with_explorer, with_child, legacy_unknown


def test_coordination_list_schema_accepts_agent():
    _, schema = ACTION_DEFINITIONS['coordination.list']
    assert schema['properties']['agent'] == {'type': 'string', 'maxLength': 200}


async def test_coordination_list_filters_primary_and_participating_agents(tmp_path):
    service = AppService(tmp_path / 'data', workspace=tmp_path)
    try:
        primary_foundation, with_explorer, with_child, legacy_unknown = _seed_agent_sessions(service)

        unfiltered = service.coordination.list({'scope': 'workspace'}, caller=primary_foundation['id'])
        assert 'agentCoverage' not in unfiltered
        by_id = {row['target']['sessionId']: row for row in unfiltered['items']}
        assert set(by_id) == {
            primary_foundation['id'],
            with_explorer['id'],
            with_child['id'],
            legacy_unknown['id'],
        }
        assert by_id[primary_foundation['id']]['agentSummary']['primary'] == {
            'id': 'foundation',
            'label': 'Foundation',
        }
        assert by_id[with_explorer['id']]['agentSummary']['participants'] == [
            {'id': 'foundation:explorer', 'label': 'Explorer', 'count': 1},
        ]
        assert by_id[with_child['id']]['agentSummary']['participants'] == [
            {'id': 'zen-architect', 'label': 'Zen Architect', 'count': 1},
        ]
        assert by_id[legacy_unknown['id']]['agentSummary']['participantsKnown'] is False

        by_primary = service.coordination.list(
            {'scope': 'workspace', 'agent': 'Foundation'},
            caller=primary_foundation['id'],
        )
        assert [row['target']['sessionId'] for row in by_primary['items']] == [primary_foundation['id']]
        assert by_primary['agentCoverage'] == {
            'complete': False,
            'totalSessions': 4,
            'knownParticipantsSessions': 3,
            'unknownParticipantsSessions': 1,
            'notice': (
                '1 of 4 conversations does not have complete participant history '
                '(participantsKnown=false), so some agent matches may be missing.'
            ),
        }

        for query_agent in ('foundation:explorer', 'Explorer'):
            by_roster = service.coordination.list(
                {'scope': 'workspace', 'agent': query_agent},
                caller=primary_foundation['id'],
            )
            assert [row['target']['sessionId'] for row in by_roster['items']] == [with_explorer['id']]
            assert by_roster['items'][0]['agentSummary']['participantsKnown'] is True

        by_child = service.coordination.list(
            {'scope': 'workspace', 'agent': 'zen-architect'},
            caller=primary_foundation['id'],
        )
        assert [row['target']['sessionId'] for row in by_child['items']] == [with_child['id']]
    finally:
        await service.close()


async def test_coordination_list_single_session_agent_filter_and_coverage(tmp_path):
    service = AppService(tmp_path / 'data', workspace=tmp_path)
    try:
        primary_foundation, with_explorer, _, legacy_unknown = _seed_agent_sessions(service)

        single_hit = service.coordination.list(
            {'sessionId': with_explorer['id'], 'agent': 'Explorer'},
            caller=primary_foundation['id'],
        )
        assert [row['target']['sessionId'] for row in single_hit['items']] == [with_explorer['id']]
        assert single_hit['agentCoverage'] == {
            'complete': True,
            'totalSessions': 1,
            'knownParticipantsSessions': 1,
            'unknownParticipantsSessions': 0,
            'notice': None,
        }

        single_miss = service.coordination.list(
            {'sessionId': legacy_unknown['id'], 'agent': 'Explorer'},
            caller=primary_foundation['id'],
        )
        assert single_miss['items'] == []
        assert single_miss['agentCoverage'] == {
            'complete': False,
            'totalSessions': 1,
            'knownParticipantsSessions': 0,
            'unknownParticipantsSessions': 1,
            'notice': (
                '1 of 1 conversation does not have complete participant history '
                '(participantsKnown=false), so some agent matches may be missing.'
            ),
        }
    finally:
        await service.close()


async def test_coordination_list_binds_agent_into_directory_revision(tmp_path):
    service = AppService(tmp_path / 'data', workspace=tmp_path)
    try:
        s1 = service._new_session({'title': 'One'})
        s1.update(bundle='foundation', agentRoster=[])
        s2 = service._new_session({'title': 'Two'})
        s2.update(bundle='foundation', agentRoster=[])
        service.state['sessions'] = [s1, s2]
        service.state['selectedSessionId'] = s1['id']
        service._publish()

        page1 = service.coordination.list({'agent': 'foundation', 'limit': 1}, caller=s1['id'])
        assert len(page1['items']) == 1
        assert page1['nextOffset'] == 1
        token = page1['directoryRevision']

        page2 = service.coordination.list(
            {'agent': 'foundation', 'limit': 1, 'offset': 1, 'directoryRevision': token},
            caller=s1['id'],
        )
        assert len(page2['items']) == 1
        assert page2['items'][0]['target']['sessionId'] != page1['items'][0]['target']['sessionId']

        with pytest.raises(ValueError, match='directory or lookup filters changed'):
            service.coordination.list(
                {'agent': 'work', 'limit': 1, 'offset': 1, 'directoryRevision': token},
                caller=s1['id'],
            )
        with pytest.raises(ValueError, match='directory or lookup filters changed'):
            service.coordination.list(
                {'limit': 1, 'offset': 1, 'directoryRevision': token},
                caller=s1['id'],
            )
    finally:
        await service.close()


def _arm_zero_scan_guards(monkeypatch):
    real_open = builtins.open
    real_path_open = Path.open
    opened_transcripts: list[str] = []
    cold_loads: list[str] = []

    def wrap_open(real):
        def guarded(file, *args, **kwargs):
            if isinstance(file, (str, Path)) and Path(file).name in {
                'transcript.jsonl', 'transcript.jsonl.backup', 'events.jsonl',
            }:
                opened_transcripts.append(str(file))
            return real(file, *args, **kwargs)
        return guarded

    def wrap_cold(name, orig):
        def guarded(*args, **kwargs):
            cold_loads.append(name)
            return orig(*args, **kwargs)
        return guarded

    monkeypatch.setattr(builtins, 'open', wrap_open(real_open))
    monkeypatch.setattr(Path, 'open', wrap_open(real_path_open))
    monkeypatch.setattr(cold_display, 'load', wrap_cold('load', cold_display.load))
    monkeypatch.setattr(cold_display, '_load_workers', wrap_cold('_load_workers', cold_display._load_workers))
    monkeypatch.setattr(cold_display, '_load_messages', wrap_cold('_load_messages', cold_display._load_messages))
    return opened_transcripts, cold_loads


async def test_coordination_list_zero_scan_native_and_dormant_workers(app_factory, tmp_path, monkeypatch):
    workspace = tmp_path / 'cli-project'
    native_session(
        workspace, 'native-legacy-root',
        metadata={'name': 'Native Legacy', 'bundle': 'bundle:foundation'},
    )
    native_session(
        workspace, 'native-parent-root',
        metadata={'name': 'Native With Child', 'bundle': 'bundle:work'},
    )
    native_session(
        workspace, 'native-worker-child',
        metadata={'name': 'Native Child', 'parent_id': 'native-parent-root', 'agent_name': 'security-guardian'},
    )

    service = app_factory()
    for identity, kind in (
        ('native-legacy-root', 'root'),
        ('native-parent-root', 'root'),
        ('native-worker-child', 'worker'),
    ):
        await refresh_kind(service, identity, kind)
    service.state['sharedHistory']['loading'] = False

    # Dormant local session with a saved worker + messages, evicted from residents.
    dormant = service._new_session({'title': 'Dormant Local'})
    dormant.update(
        bundle='work',
        agentRoster=[['w-1', 'reviewer']],
        workers=[{
            'id': 'w-1',
            'sessionId': dormant['id'],
            'kind': 'session',
            'name': 'reviewer',
            'status': 'completed',
        }],
    )
    dormant['messages'] = [{'id': 'm1', 'role': 'user', 'text': 'hello'}]
    service.state['sessions'] = [dormant]
    service.state['selectedSessionId'] = dormant['id']
    service._publish()

    other = service._new_session({'title': 'Active Root'})
    other.update(bundle='work', agentRoster=[])
    service.state['sessions'] = [other]
    service.state['selectedSessionId'] = other['id']
    service._publish()

    opened_transcripts, cold_loads = _arm_zero_scan_guards(monkeypatch)

    # Agent-filtered call with caller=None defaults includeWorkers=False (no dormant worker rows).
    by_reviewer = service.coordination.list({'agent': 'reviewer'})
    assert [row['target'] for row in by_reviewer['items']] == [{'sessionId': dormant['id']}]
    assert all('workerId' not in row['target'] for row in by_reviewer['items'])
    # 4 scoped roots: other (known), dormant (known), native-parent-root (known via child),
    # native-legacy-root (unknown participantsKnown=False).
    assert by_reviewer['agentCoverage'] == {
        'complete': False,
        'totalSessions': 4,
        'knownParticipantsSessions': 3,
        'unknownParticipantsSessions': 1,
        'notice': (
            '1 of 4 conversations does not have complete participant history '
            '(participantsKnown=false), so some agent matches may be missing.'
        ),
    }

    # Unadmitted native root matches via visible native child without opening transcripts or admitting.
    by_guardian = service.coordination.list({'agent': 'security-guardian'})
    assert [row['target'] for row in by_guardian['items']] == [{'sessionId': 'native-parent-root'}]
    assert by_guardian['items'][0]['agentSummary']['participantsKnown'] is True
    assert by_guardian['items'][0]['agentSummary']['participants'] == [
        {'id': 'security-guardian', 'label': 'Security Guardian', 'count': 1},
    ]

    # Unadmitted native legacy root matches recordedBundle and reports participantsKnown=False.
    by_foundation = service.coordination.list({'agent': 'foundation'})
    assert [row['target'] for row in by_foundation['items']] == [{'sessionId': 'native-legacy-root'}]
    assert by_foundation['items'][0]['agentSummary']['participantsKnown'] is False

    # Single-session lookup on unadmitted native chat works with zero transcript reads.
    single_native = service.coordination.list({'sessionId': 'native-parent-root', 'agent': 'Security Guardian'})
    assert [row['target']['sessionId'] for row in single_native['items']] == ['native-parent-root']
    assert single_native['agentCoverage']['complete'] is True

    # Zero transcripts opened, zero cold records loaded, dormant/native chats never admitted.
    assert opened_transcripts == []
    assert cold_loads == []
    assert [s['id'] for s in service.state['sessions']] == [other['id']]

    # Non-agent-filtered call with caller=None preserves base dormant-worker behavior (includeWorkers=True).
    plain = service.coordination.list({})
    assert 'agentCoverage' not in plain
    assert {'sessionId': dormant['id'], 'workerId': 'w-1'} in [row['target'] for row in plain['items']]

    # Explicit includeWorkers=True works alongside agent filter when requested.
    explicit_workers = service.coordination.list({'agent': 'reviewer', 'includeWorkers': True})
    assert {'sessionId': dormant['id'], 'workerId': 'w-1'} in [
        row['target'] for row in explicit_workers['items']
    ]


async def test_coordination_list_duplicate_humanized_native_agent_labels_agree(app_factory, tmp_path, monkeypatch):
    """Multi-session and single-session agent filters agree when duplicate humanized labels disambiguate."""
    workspace = tmp_path / 'dup-label-project'
    native_session(
        workspace, 'native-dup-root',
        metadata={'name': 'Native Ambiguous Explorer', 'bundle': 'bundle:work'},
    )
    native_session(
        workspace, 'native-dup-child-a',
        metadata={'name': 'Child A', 'parent_id': 'native-dup-root', 'agent_name': 'a:explorer'},
    )
    native_session(
        workspace, 'native-dup-child-b',
        metadata={'name': 'Child B', 'parent_id': 'native-dup-root', 'agent_name': 'b:explorer'},
    )

    service = app_factory()
    for identity, kind in (
        ('native-dup-root', 'root'),
        ('native-dup-child-a', 'worker'),
        ('native-dup-child-b', 'worker'),
    ):
        await refresh_kind(service, identity, kind)
    service.state['sharedHistory']['loading'] = False

    opened_transcripts, cold_loads = _arm_zero_scan_guards(monkeypatch)

    # Display labels disambiguate to qualified IDs ('a:explorer', 'b:explorer'), not 'Explorer'.
    single_ambiguous = service.coordination.list({'sessionId': 'native-dup-root', 'agent': 'Explorer'})
    multi_ambiguous = service.coordination.list({'agent': 'Explorer'})
    assert single_ambiguous['items'] == []
    assert multi_ambiguous['items'] == []

    single_qualified = service.coordination.list({'sessionId': 'native-dup-root', 'agent': 'a:explorer'})
    multi_qualified = service.coordination.list({'agent': 'a:explorer'})
    assert [row['target']['sessionId'] for row in single_qualified['items']] == ['native-dup-root']
    assert [row['target']['sessionId'] for row in multi_qualified['items']] == ['native-dup-root']
    expected_participants = [
        {'id': 'a:explorer', 'label': 'a:explorer', 'count': 1},
        {'id': 'b:explorer', 'label': 'b:explorer', 'count': 1},
    ]
    assert single_qualified['items'][0]['agentSummary']['participants'] == expected_participants
    assert multi_qualified['items'][0]['agentSummary']['participants'] == expected_participants
    assert multi_qualified['agentCoverage']['knownParticipantsSessions'] == 1
    assert multi_qualified['agentCoverage']['unknownParticipantsSessions'] == 0
    assert opened_transcripts == []
    assert cold_loads == []


async def test_chats_search_agent_only_without_query(tmp_path, monkeypatch):
    service = AppService(tmp_path / 'data', workspace=tmp_path)
    try:
        s1 = service._new_session({'title': 'Plain Chat'})
        s1.update(bundle='work', agentRoster=[])
        s2 = service._new_session({'title': 'Explorer Chat'})
        s2.update(bundle='work', agentRoster=[['r1', 'explorer']])
        service.state['sessions'] = [s1, s2]
        service.state['selectedSessionId'] = s1['id']
        service._publish()

        opened_transcripts, _ = _arm_zero_scan_guards(monkeypatch)

        receipt = await service.dispatch(
            'chats.search',
            {'agent': 'Explorer', 'scope': 'all'},
            origin='ui',
            include_state=False,
        )
        assert receipt['accepted'] is True
        result = receipt['result']
        assert result['query'] == ''
        assert result['agent'] == 'Explorer'
        assert [item['sessionId'] for item in result['items']] == [s2['id']]
        assert result['items'][0]['matchKind'] == 'agent'
        assert result['items'][0]['agentSummary']['participants'] == [
            {'id': 'explorer', 'label': 'Explorer', 'count': 1},
        ]
        assert opened_transcripts == []
    finally:
        await service.close()
