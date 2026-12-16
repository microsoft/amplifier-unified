"""Phase 2B OOTB workspace defaults, scratch provisioning, and prefix stability."""
import os
from pathlib import Path

import pytest
from amplifier_core.message_models import ChatRequest, Message, ToolSpec

from amplifier_web.coordination_delivery import CoordinationDelivery
from amplifier_web.host.session import provision_scratch_dir
from amplifier_web.new_chat import defaults as new_chat_defaults
from amplifier_web.workspace_selection import initialize as init_workspaces


def test_fresh_launch_from_home_or_root_defaults_to_managed_chats(tmp_path):
    """Launching from $HOME or filesystem root must not auto-register it as a workspace."""
    for ambient in (str(Path.home()), Path(tmp_path.anchor).as_posix()):
        state = {
            'sessions': [],
            'selectedSessionId': None,
            'settings': {'workspace': ambient},
            'view': {'workSurface': 'chat'},
        }
        init_workspaces(state)
        assert state['workspaces'] == []
        assert state['selectedWorkspaceId'] is None
        draft = new_chat_defaults(state)
        assert draft['workspace'] == ''
        assert draft['location'] == {'kind': 'managed'}


def test_explicit_project_workspace_still_registers_and_selects(tmp_path):
    project = tmp_path / 'my-project'
    project.mkdir()
    state = {
        'sessions': [],
        'selectedSessionId': None,
        'settings': {'workspace': str(project)},
        'view': {'workSurface': 'chat'},
    }
    init_workspaces(state)
    assert len(state['workspaces']) == 1
    assert state['workspaces'][0]['path'] == str(project.resolve())
    assert state['selectedWorkspaceId'] == state['workspaces'][0]['id']
    draft = new_chat_defaults(state)
    assert draft['workspace'] == str(project.resolve())
    assert draft['location'] == {'kind': 'workspace'}


def test_new_chat_defaults_ignores_archived_or_unavailable_workspaces(tmp_path):
    ws = tmp_path / 'archived-ws'
    ws.mkdir()
    for flags in ({'archived': True, 'available': True}, {'archived': False, 'available': False}):
        state = {
            'workspaces': [{'id': 'ws-1', 'name': 'Old', 'path': str(ws), **flags}],
            'selectedWorkspaceId': 'ws-1',
            'view': {'workSurface': 'chat'},
        }
        draft = new_chat_defaults(state)
        assert draft['workspace'] == ''
        assert draft['location'] == {'kind': 'managed'}


def test_initialize_reconciles_persisted_archived_selected_workspace(tmp_path):
    ws_old = tmp_path / 'old'
    ws_active = tmp_path / 'active'
    ws_old.mkdir()
    ws_active.mkdir()

    # With another active workspace available, archived selection falls over to it.
    state_with_active = {
        'sessions': [],
        'selectedSessionId': None,
        'workspaces': [
            {'id': 'ws-old', 'name': 'Old', 'path': str(ws_old), 'archived': True, 'available': True},
            {'id': 'ws-active', 'name': 'Active', 'path': str(ws_active), 'available': True},
        ],
        'selectedWorkspaceId': 'ws-old',
        'settings': {'workspace': str(ws_old)},
    }
    init_workspaces(state_with_active)
    assert state_with_active['selectedWorkspaceId'] == 'ws-active'

    # With no active workspaces remaining, archived selection falls back to None (managed).
    state_none_active = {
        'sessions': [],
        'selectedSessionId': None,
        'workspaces': [
            {'id': 'ws-old', 'name': 'Old', 'path': str(ws_old), 'archived': True, 'available': True},
        ],
        'selectedWorkspaceId': 'ws-old',
        'settings': {'workspace': str(ws_old)},
    }
    init_workspaces(state_none_active)
    assert state_none_active['selectedWorkspaceId'] is None


def test_provision_scratch_dir_creates_session_owned_folder_without_touching_tmpdir(tmp_path):
    before_tmpdir = os.environ.get('TMPDIR')
    scratch = provision_scratch_dir(tmp_path, 'sess-123')
    assert scratch == tmp_path.resolve() / 'sessions' / 'sess-123' / 'scratch'
    assert scratch.is_dir()
    assert os.environ.get('TMPDIR') == before_tmpdir

    # Path traversal and multi-segment session IDs must fail closed.
    for bad_id in ('', '.', '..', '../escape', 'a/b', 'a\\b', '/abs/path', 'bad\x00id'):
        with pytest.raises(ValueError, match='Invalid session_id'):
            provision_scratch_dir(tmp_path, bad_id)

    # Symlink substitution must fail closed.
    evil_target = tmp_path / 'outside'
    evil_target.mkdir()
    evil_session = tmp_path / 'sessions' / 'sess-symlink'
    evil_session.mkdir(parents=True)
    (evil_session / 'scratch').symlink_to(evil_target)
    with pytest.raises(ValueError, match='symbolic link'):
        provision_scratch_dir(tmp_path, 'sess-symlink')


def test_provision_scratch_dir_uses_windows_private_directory_on_nt(tmp_path, monkeypatch):
    """On Windows (os.name == 'nt'), provision_scratch_dir must create
    sessions/<id>/scratch via windows_files.directory(create=True) so
    private_acl_validate passes for subsequent runtime private writes."""
    from contextlib import contextmanager
    import amplifier_web.host.session as host_session
    import amplifier_web.windows_files as windows_files

    calls = []

    @contextmanager
    def fake_directory(path, *, owned_root, create=False, allow_missing=False):
        calls.append((Path(path), Path(owned_root), create))
        Path(path).mkdir(parents=True, exist_ok=True)
        yield None

    monkeypatch.setattr(host_session, '_WINDOWS', True)
    monkeypatch.setattr(windows_files, 'address', lambda p: Path(p).resolve())
    monkeypatch.setattr(windows_files, 'directory', fake_directory)

    scratch = provision_scratch_dir(tmp_path, 'sess-win')
    assert scratch == tmp_path.resolve() / 'sessions' / 'sess-win' / 'scratch'
    assert calls == [(scratch, tmp_path.resolve(), True)]


async def test_coordination_delivery_routes_turn_scoped_system_only_for_supporting_providers():
    class Previous:
        async def prepare(self, request, provider, *, commit=False):
            return request

        def commit(self, request):
            return None

    class SupportingOpenAIProvider:
        name = 'openai'

        def _partition_system_messages(self, system_msgs, model_name):
            return None, None

    class OtherProviderWithSameMethod:
        name = 'other'

        def _partition_system_messages(self, system_msgs, model_name):
            return None, None

    class MultiProviderRouter:
        providers = [SupportingOpenAIProvider()]
        provider = SupportingOpenAIProvider()

    class ForwardingMultiProviderRouter:
        name = 'openai'
        providers = [SupportingOpenAIProvider()]
        provider = SupportingOpenAIProvider()

        def _partition_system_messages(self, system_msgs, model_name):
            return None, None

    class LegacyProvider:
        pass

    async def bridge(operation, args):
        return {'revision': 'r1'}

    req = ChatRequest(
        messages=[Message(role='user', content='Hello')],
        tools=[ToolSpec(name='app_control', parameters={'type': 'object'})],
    )
    delivery = CoordinationDelivery(Previous(), bridge)

    prepared_supported = await delivery.prepare(req, SupportingOpenAIProvider())
    obs_supported = next(
        m for m in prepared_supported.messages if (m.metadata or {}).get('coordinationObservation')
    )
    assert obs_supported.role == 'system'
    assert (obs_supported.metadata or {}).get('turn_scoped') is True

    for non_target in (
        OtherProviderWithSameMethod(),
        MultiProviderRouter(),
        ForwardingMultiProviderRouter(),
        LegacyProvider(),
    ):
        prepared_legacy = await delivery.prepare(req, non_target)
        obs_legacy = next(
            m for m in prepared_legacy.messages if (m.metadata or {}).get('coordinationObservation')
        )
        assert obs_legacy.role == 'user'
        assert 'turn_scoped' not in (obs_legacy.metadata or {})
