"""End-to-end tests for Bash command safety (tool-bash) discovery, persistence, and session flow (#3317)."""
from __future__ import annotations

from dataclasses import dataclass
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from amplifier_web import settings_navigation as nav
from amplifier_web.host.config import load_config
from amplifier_web.host.session import _apply_host_policy, _apply_settings
from amplifier_web.management import Management
from amplifier_web.registry import RegistryManager
from amplifier_web.service import AppError, AppService
from amplifier_web.tool_approval_scope import _bash as bash_approval_binding
from test_coordination_generation import agent, source_plan, until


class _StubRuntime:
    def __init__(self):
        self.calls = []

    async def start(self, session, emit):
        self.calls.append(('start', session['id']))

    async def control(self, sid, operation, args):
        self.calls.append((operation, sid, args))
        return {}

    async def stop(self, sid, *, reason='stopped'):
        self.calls.append(('stop', sid))

    async def close(self):
        pass


@pytest.fixture
async def managed_app(tmp_path, monkeypatch):
    monkeypatch.setenv('AMPLIFIER_HOME', str(tmp_path / 'native'))
    monkeypatch.setattr(Management, 'warm_providers', AsyncMock())
    service = AppService(tmp_path / 'app', _StubRuntime(), workspace=tmp_path)
    source = service._new_session({'title': 'Owner'})
    service.state['sessions'] = [source]
    service.state['selectedSessionId'] = source['id']
    source['collaborationGeneration'] = {'id': 'generation-1', 'inputIds': ['user-input'], 'terminal': False}
    source_plan(service, source)
    service._publish()
    service.management = Management(service)
    try:
        yield service
    finally:
        await service.close()


def _caller(app):
    session = app.state['sessions'][0]
    return {'sessionId': session['id'], 'workspace': session['workspace']}


async def _wait_result(app, command_id):
    await until(lambda: command_id in app.state.get('managementResults', {}))
    return app.state['managementResults'][command_id]


def _make_bundle(workspace):
    return SimpleNamespace(
        providers=[],
        tools=[
            {
                'module': 'tool-filesystem',
                'source': 'git+https://github.com/microsoft/amplifier-module-tool-filesystem@main',
                'config': {'allowed_write_paths': [str(workspace)]},
            },
            {
                'module': 'tool-bash',
                'source': 'git+https://github.com/microsoft/amplifier-module-tool-bash@main',
                'config': {'timeout': 30},
            },
        ],
        hooks=[],
        session={},
        agents={},
        context={},
        _pending_context={},
    )


@pytest.mark.parametrize(
    'query',
    ['sudo', 'bash', 'safety', 'safety_profile', 'denied_commands', 'command', 'privilege', 'full access'],
)
async def test_settings_catalog_exposes_actionable_bash_safety_entry(managed_app, query):
    """Searching /settings/catalog for bash/sudo/safety terms returns the real tool-bash config path."""
    nav._load_catalog.cache_clear()
    result = await managed_app.app_bridge(
        'get_state', {'path': '/settings/catalog', 'query': query}, _caller(managed_app)
    )
    entry = next((row for row in result['entries'] if row['id'] == 'registries.bash-command-safety'), None)
    assert entry is not None, f'Expected bash safety entry for query={query!r}'
    assert entry['readActions'] == ['modules.list']
    assert entry['writeActions'] == ['modules.save', 'modules.remove']
    cfg = entry['moduleConfig']
    assert cfg['section'] == 'tools'
    assert cfg['module'] == 'tool-bash'
    assert cfg['scopes'] == ['global', 'project', 'local']
    assert set(cfg['keys']) >= {'safety_profile', 'allowed_commands', 'denied_commands', 'safety_overrides'}
    assert 'Full access' in cfg['guidance']
    assert 'strict' in cfg['guidance']
    assert 'permissive' in cfg['guidance']
    assert 'keep strict defaults for all other commands' not in cfg['guidance']
    assert 'entire command string before block rules' in cfg['guidance']
    assert 'sudo true; rm -rf /' in cfg['guidance']
    assert 'narrow' in cfg['guidance']
    assert 'entire command string before block rules' in cfg['keys']['allowed_commands']
    assert 'entire command string before block rules' in cfg['keys']['safety_overrides']
    for relaxed in ('rm -rf /', 'rm -fr /', 'fork bombs', 'sudo, su,', 'rm -rf ~', 'dd,', 'mkfs', 'device writes', 'passwd', 'chmod 777 /', 'chown -R /'):
        assert relaxed in cfg['guidance']
    assert 'denied_commands' in cfg['guidance']
    assert 'safety_overrides.block' in cfg['guidance']


def test_settings_catalog_fallback_also_exposes_bash_safety_entry(tmp_path, monkeypatch):
    """Fallback catalog stays aligned when client settings-catalog.json is absent."""
    monkeypatch.setattr(nav, 'CATALOG_PATH', tmp_path / 'missing-settings-catalog.json')
    nav._load_catalog.cache_clear()
    try:
        catalog = nav.settings_catalog('sudo')
        assert catalog['source'] == 'fallback'
        entry = next((row for row in catalog['entries'] if row['id'] == 'registries.bash-command-safety'), None)
        assert entry is not None
        assert entry['readActions'] == ['modules.list']
        assert entry['writeActions'] == ['modules.save', 'modules.remove']
        assert entry['moduleConfig']['module'] == 'tool-bash'
    finally:
        nav._load_catalog.cache_clear()


async def test_modules_save_persists_tool_bash_config_and_flows_into_session_composition(tmp_path, monkeypatch):
    """Saving tool-bash config via modules.save persists, lists in modules.list, and merges into mounted config."""
    home = tmp_path / 'app-home'
    shared_home = tmp_path / 'shared-home'
    workspace = tmp_path / 'workspace'
    workspace.mkdir()
    monkeypatch.setenv('AMPLIFIER_HOME', str(shared_home))
    mgr = RegistryManager(home)

    saved_global = await mgr.perform(
        'modules.save',
        {
            'workspace': str(workspace),
            'scope': 'global',
            'section': 'tools',
            'module': 'tool-bash',
            'config': {
                'safety_profile': 'permissive',
                'denied_commands': ['curl * | bash'],
            },
        },
    )
    assert saved_global['takesEffect'] == 'new_sessions'
    listed_global = await mgr.perform('modules.list', {'workspace': str(workspace), 'scope': 'global'})
    bash_row = next(row for row in listed_global['modules'] if row['module'] == 'tool-bash')
    assert bash_row['section'] == 'tools'
    assert bash_row['config'] == {
        'safety_profile': 'permissive',
        'denied_commands': ['curl * | bash'],
    }

    config = load_config(workspace, home=home, legacy_home=shared_home)
    bundle = _apply_host_policy(_apply_settings(_make_bundle(workspace), config), config)
    mounted_bash = next(row for row in bundle.tools if row['module'] == 'tool-bash')
    assert mounted_bash['source'] == 'git+https://github.com/microsoft/amplifier-module-tool-bash@main'
    assert mounted_bash['config']['timeout'] == 30
    assert mounted_bash['config']['safety_profile'] == 'permissive'
    assert mounted_bash['config']['denied_commands'] == ['curl * | bash']

    # Workspace-local override refines global setting cleanly.
    await mgr.perform(
        'modules.save',
        {
            'workspace': str(workspace),
            'scope': 'local',
            'section': 'tools',
            'module': 'tool-bash',
            'config': {
                'safety_profile': 'standard',
                'safety_overrides': {'allow': ['sudo apt *'], 'block': ['curl * | sh']},
            },
        },
    )
    config_local = load_config(workspace, home=home, legacy_home=shared_home)
    bundle_local = _apply_host_policy(_apply_settings(_make_bundle(workspace), config_local), config_local)
    mounted_local = next(row for row in bundle_local.tools if row['module'] == 'tool-bash')
    assert mounted_local['config']['safety_profile'] == 'standard'
    assert mounted_local['config']['safety_overrides'] == {
        'allow': ['sudo apt *'],
        'block': ['curl * | sh'],
    }


async def test_authorized_session_can_update_own_tool_bash_config_while_ask_mode_requires_grant(managed_app):
    """Sessions in Ask mode require a modules grant; Full access or granted sessions can save tool-bash config."""
    source = managed_app.state['sessions'][0]
    save_args = {
        'scope': 'local',
        'section': 'tools',
        'module': 'tool-bash',
        'config': {
            'safety_profile': 'permissive',
            'denied_commands': ['curl * | bash'],
        },
    }

    # Ask mode without grant must refuse self-modification.
    with pytest.raises(AppError, match='Configuration authority is required'):
        await agent(managed_app, source, 'modules.save', save_args, 'bash-save-denied')

    # User enables Full access on the session -> agent can save tool-bash config directly.
    current = (await managed_app.dispatch('access.get', {'sessionId': source['id']}))['result']
    await managed_app.dispatch(
        'access.set',
        {'sessionId': source['id'], 'scope': 'session', 'mode': 'full', 'expectedRevision': current['revision']},
        command_id='enable-full-access',
    )
    await agent(managed_app, source, 'modules.save', save_args, 'bash-save-full')
    assert (await _wait_result(managed_app, 'bash-save-full'))['phase'] == 'ready'

    # Persisted config is visible via modules.list and flows into new session composition.
    await agent(managed_app, source, 'modules.list', {'scope': 'local'}, 'bash-list-local')
    assert (await _wait_result(managed_app, 'bash-list-local'))['phase'] == 'ready'
    registry_modules = managed_app.state['registry']['modules']
    saved = next(row for row in registry_modules if row['module'] == 'tool-bash')
    assert saved['config'] == save_args['config']

    cfg = load_config(source['workspace'], home=managed_app.data_dir)
    bundle = _apply_host_policy(_apply_settings(_make_bundle(source['workspace']), cfg), cfg)
    mounted_bash = next(row for row in bundle.tools if row['module'] == 'tool-bash')
    assert mounted_bash['config']['safety_profile'] == 'permissive'
    assert mounted_bash['config']['denied_commands'] == ['curl * | bash']

    # Returning to Ask mode with an explicit user-granted 'modules' capability also allows updates.
    after_full = (await managed_app.dispatch('access.get', {'sessionId': source['id']}))['result']
    await managed_app.dispatch(
        'access.set',
        {'sessionId': source['id'], 'scope': 'session', 'mode': 'ask', 'expectedRevision': after_full['revision']},
        command_id='restore-ask-mode',
    )
    await managed_app.dispatch(
        'capability.grant',
        {
            'sessionId': source['id'],
            'effects': ['modules'],
            'scopes': ['local'],
            'reason': 'Allow user-requested tool-bash safety update',
        },
        command_id='grant-modules-local',
    )
    narrow_args = {
        'scope': 'local',
        'section': 'tools',
        'module': 'tool-bash',
        'config': {
            'safety_profile': 'standard',
            'safety_overrides': {'allow': ['sudo systemctl *']},
        },
    }
    await agent(managed_app, source, 'modules.save', narrow_args, 'bash-save-granted')
    assert (await _wait_result(managed_app, 'bash-save-granted'))['phase'] == 'ready'
    cfg2 = load_config(source['workspace'], home=managed_app.data_dir)
    bundle2 = _apply_host_policy(_apply_settings(_make_bundle(source['workspace']), cfg2), cfg2)
    mounted_bash2 = next(row for row in bundle2.tools if row['module'] == 'tool-bash')
    assert mounted_bash2['config']['safety_profile'] == 'standard'
    assert mounted_bash2['config']['safety_overrides'] == {'allow': ['sudo systemctl *']}


def test_full_access_without_tool_bash_override_preserves_strict_defaults(tmp_path, monkeypatch):
    """Full access must never silently weaken tool-bash's strict command safety defaults."""
    home = tmp_path / 'app-home'
    shared_home = tmp_path / 'shared-home'
    workspace = tmp_path / 'workspace'
    workspace.mkdir()
    monkeypatch.setenv('AMPLIFIER_HOME', str(shared_home))

    config = load_config(workspace, home=home, legacy_home=shared_home)
    config.access_mode = 'full'
    bundle = _apply_host_policy(_apply_settings(_make_bundle(workspace), config), config)

    # Full access widens tool-filesystem, but leaves tool-bash strictly untouched.
    fs_row = next(row for row in bundle.tools if row['module'] == 'tool-filesystem')
    assert '_unified_access_base' in fs_row['config']

    bash_row = next(row for row in bundle.tools if row['module'] == 'tool-bash')
    assert bash_row['config'] == {'timeout': 30}
    assert 'safety_profile' not in bash_row['config']
    assert 'allowed_commands' not in bash_row['config']
    assert 'safety_overrides' not in bash_row['config']


def test_tool_approval_scope_bash_binding_captures_all_safety_fields(monkeypatch):
    """tool_approval_scope._bash captures profile, allowed/denied commands, and safety_overrides."""
    @dataclass
    class _Profile:
        name: str
        allow_overrides: bool

    @dataclass
    class _Config:
        profile: str
        allowed_commands: list[str]
        denied_commands: list[str]
        safety_overrides: dict | None

    class _Validator:
        def __init__(self, profile, allowed, denied, override_allows, override_blocks):
            self.profile = _Profile(profile, profile != 'strict')
            self.config = _Config(
                profile,
                allowed,
                denied,
                {'allow': override_allows, 'block': override_blocks},
            )
            self.allowed_commands = allowed
            self.denied_commands = denied
            self._override_allows = override_allows
            self._override_blocks = override_blocks

        def validate(self, command):
            return True

    def _make_tool(profile='strict', allowed=None, denied=None, o_allow=None, o_block=None):
        return SimpleNamespace(
            _windows_bash_resolved=None,
            _safety_validator=_Validator(
                profile,
                list(allowed or []),
                list(denied or []),
                list(o_allow or []),
                list(o_block or []),
            ),
            timeout=30,
            max_output_bytes=100000,
            max_concurrent=4,
        )

    monkeypatch.setattr(
        'amplifier_web.tool_approval_scope._implementation',
        lambda obj, proof, method='execute': {'mock': method},
    )
    baseline = bash_approval_binding(_make_tool(), {'command': 'sudo whoami'}, None)
    permissive = bash_approval_binding(_make_tool(profile='permissive'), {'command': 'sudo whoami'}, None)
    with_override = bash_approval_binding(
        _make_tool(profile='standard', o_allow=['sudo *'], denied=['curl * | bash']),
        {'command': 'sudo whoami'},
        None,
    )
    assert baseline['safety']['profile']['name'] == 'strict'
    assert permissive['safety']['profile']['name'] == 'permissive'
    assert with_override['safety']['overrideAllows'] == ['sudo *']
    assert with_override['safety']['denied'] == ['curl * | bash']
    assert baseline != permissive
    assert baseline != with_override
    assert permissive != with_override
