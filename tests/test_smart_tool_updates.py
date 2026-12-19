"""Managed updates must keep the old executable usable until replacement is ready."""
import asyncio
import copy
import json
from pathlib import Path
import sys
import shlex
from types import SimpleNamespace
import pytest
from test_smart_tools import Service, FIXTURE
from amplifier_web.smart_tools import SmartToolsManager
from amplifier_web.smart_tool_updates import retarget

@pytest.fixture
async def managed(tmp_path):
    manager = SmartToolsManager(Service(tmp_path))
    for identity in ('old', 'new'):
        base = tmp_path / identity
        (base / 'bin').mkdir(parents=True)
        executable = base / 'bin/python'
        executable.write_text('#!/bin/sh\nexec ' + shlex.quote(sys.executable) + ' \"$@\"\n')
        executable.chmod(0o700)
        (base / 'source').mkdir()
        manager.state['installations'].append({'id': identity, 'name': 'Example', 'repository': 'https://example.invalid/tool',
            'ref': 'main', 'commit': ('a' if identity == 'old' else 'b') * 40,
            'binDir': str(base / 'bin'), 'sourceDir': str(base / 'source'),
            **({'stagedFrom': 'old'} if identity == 'new' else {})})
    await manager.configure({'id': 'board', 'name': 'My board', 'command': str(tmp_path / 'old/bin/python'),
        'args': [str(FIXTURE), str(tmp_path / 'data')], 'env': {}, 'installationId': 'old'})
    yield manager
    await manager.close()

async def test_activation_preserves_settings_and_never_calls_tools(managed, tmp_path, monkeypatch):
    from amplifier_module_tool_mcp.connection import Connection as SharedConnection
    listeners = []
    listen = SharedConnection._listen
    async def observed_listener(connection):
        listeners.append(connection)
        await listen(connection)
    monkeypatch.setattr(SharedConnection, "_listen", observed_listener)
    await managed.connect('board')
    before = copy.deepcopy(managed._server('board'))
    old = managed.connections['board']
    count = len(managed.service.published)
    await managed.activate_update('old', 'new')
    assert managed.connections['board'] in listeners
    current = managed._server('board')
    assert current['installationId'] == 'new'
    assert old.task.done()
    assert current['args'] == before['args'] and current['env'] == before['env']
    assert current['name'] == 'My board' and current['catalogState'] == 'current'
    assert not (tmp_path / 'data').exists()  # No board_set or other tool execution.
    snapshots = managed.service.published[count:]
    assert len(snapshots) == 1
    snapshot = snapshots[0]['smartTools']
    assert snapshot['servers'][0]['installationId'] == 'new'
    assert snapshot['installations'][0]['supersededBy'] == 'new'
    assert 'previousInstallationId' not in snapshot['installations'][1]
    assert [r['installationId'] for r in managed.update_sources()] == ['new']

async def test_failed_discovery_keeps_old_connection_and_saved_settings(managed, monkeypatch):
    await managed.connect('board')
    old = managed.connections['board']
    before = copy.deepcopy(managed.state)
    async def fail(connection): raise ValueError('invalid tool catalog')
    monkeypatch.setattr(managed, '_discover_catalog', fail)
    with pytest.raises(ValueError, match='connection check'):
        await managed.activate_update('old', 'new')
    assert managed.state == before and managed.connections['board'] is old
    assert not old.task.done()
    assert (await managed.call_tool('board', 'view_only', {}, origin='app'))['structuredContent']['view'] == 'compact'

async def test_concurrent_configuration_change_aborts_before_switch(managed, monkeypatch):
    original = managed._discover_catalog
    async def change(connection):
        result = await original(connection)
        managed._server('board')['args'].append('--changed')
        return result
    monkeypatch.setattr(managed, '_discover_catalog', change)
    with pytest.raises(ValueError, match='connection changed'):
        await managed.activate_update('old', 'new')
    assert managed._server('board')['installationId'] == 'old'
    assert managed._server('board')['args'][-1] == '--changed'

async def test_missing_binary_does_not_replace_registration(managed, tmp_path):
    (tmp_path / 'new/bin/python').unlink()
    with pytest.raises(ValueError, match='no longer provides'):
        await managed.activate_update('old', 'new')
    assert managed._server('board')['installationId'] == 'old'

async def test_update_keeps_disconnected_tools_disconnected(managed):
    await managed.activate_update('old', 'new')
    assert managed._server('board')['installationId'] == 'new'
    assert managed._server('board')['status'] == 'disconnected'
    assert 'board' not in managed.connections and 'board' not in managed.schemas
    await managed.connect('board')
    assert managed._server('board')['status'] == 'connected'

async def test_inventory_preserves_pins_and_external_servers(managed):
    managed.state['installations'][0]['ref'] = 'a' * 40
    managed.state['servers'].append({'id': 'remote', 'name': 'External', 'transport': 'streamable-http', 'url': 'https://example.invalid/mcp'})
    items = managed.update_sources()
    assert len(items) == 2
    assert not any(row['eligible'] for row in items)
    assert items[0]['status'] == 'pinned'
    assert items[1]['usageEvidence'] == ['External MCP connection']

async def test_stage_preserves_tracking_policy_and_extras(managed, monkeypatch):
    managed.state['installations'][0]['extras'] = ['mcp']
    async def install(args):
        assert args['ref'] == 'b' * 40 and args['extras'] == ['mcp']
        assert args['_update_from'] == 'old'
        return managed.state['installations'][1]
    monkeypatch.setattr(managed, 'install', install)
    await managed.stage_update({'installationId': 'old', 'latest': 'b' * 40})
    assert managed.state['installations'][1]['ref'] == 'main'
    assert managed._server('board')['installationId'] == 'old'


async def test_stage_rejects_broken_mcp_startup_without_replacing_active_connection(managed, monkeypatch, tmp_path):
    from amplifier_web.smart_tool_updates import ToolQualificationError
    await managed.connect('board')
    old_connection = managed.connections['board']
    before = copy.deepcopy(managed._server('board'))
    (tmp_path / 'new/bin/python').write_text('#!/bin/sh\necho private-startup-secret >&2\nexit 12\n')
    async def install(args): return managed.state['installations'][1]
    monkeypatch.setattr(managed, 'install', install)
    with pytest.raises(ToolQualificationError) as caught:
        await managed.stage_update({'installationId': 'old', 'latest': 'b' * 40})
    assert caught.value.diagnostic_facts == {'reason': 'smart-tool-startup-failed'}
    assert 'private-startup-secret' not in str(caught.value)
    assert managed.connections['board'] is old_connection and not old_connection.task.done()
    assert managed._server('board') == before
    assert not (tmp_path / 'data').exists()

def test_retarget_only_owned_paths():
    previous = {'binDir': '/old/bin', 'sourceDir': '/old/src'}
    target = {'id': 'new', 'binDir': str(Path(sys.executable).parent), 'sourceDir': '/new/src'}
    row = {'command': '/old/bin/' + Path(sys.executable).name, 'args': ['/old/src/file', '/old/src-not-mine', '--literal'], 'cwd': '/old/src', 'env': {'KEY':'SAVED_KEY'}}
    updated = retarget(row, previous, target)
    assert updated['args'] == ['/new/src/file', '/old/src-not-mine', '--literal']
    assert updated['cwd'] == '/new/src' and updated['env'] == row['env']
    with pytest.raises(ValueError, match='custom executable'):
        retarget({**row, 'command': 'external'}, previous, target)

async def test_tools_do_not_satisfy_included_bundle_dependencies(managed, tmp_path, monkeypatch):
    from amplifier_web import update_sequence
    monkeypatch.setattr(update_sequence, 'included_sources', lambda: (set(), [{'url': 'https://example.invalid/tool', 'ref': 'main'}]))
    rows = update_sequence.classify(tmp_path, managed.update_sources())
    assert rows[0]['kind'] == 'smart tool' and rows[0]['updateTier'] == 'other'
    assert rows[1]['kind'] == 'included source' and rows[1]['missing']


async def test_activation_prunes_older_superseded_copies_and_keeps_one_rollback(tmp_path):
    manager = SmartToolsManager(Service(tmp_path))
    try:
        v1, v2, v3 = 'a' * 24, 'b' * 24, 'c' * 24
        for identity, commit_char, extra in (
            (v1, 'a', {'supersededBy': v2}),
            (v2, 'b', {}),
            (v3, 'c', {'stagedFrom': v2}),
        ):
            folder = manager.root / 'installs' / identity
            (folder / 'venv' / 'bin').mkdir(parents=True)
            executable = folder / 'venv' / 'bin' / 'python'
            executable.write_text('#!/bin/sh\nexec ' + shlex.quote(sys.executable) + ' "$@"\n')
            executable.chmod(0o700)
            (folder / 'source').mkdir()
            manager.state['installations'].append({
                'id': identity, 'name': 'Example', 'repository': 'https://example.invalid/tool',
                'ref': 'main', 'commit': commit_char * 40,
                'binDir': str(folder / 'venv' / 'bin'), 'sourceDir': str(folder / 'source'),
                **extra,
            })
        await manager.configure({
            'id': 'board', 'name': 'My board',
            'command': str(manager.root / 'installs' / v2 / 'venv' / 'bin' / 'python'),
            'args': [str(FIXTURE), str(tmp_path / 'data')], 'env': {}, 'installationId': v2,
        })
        await manager.activate_update(v2, v3)
        remaining = {row['id']: row for row in manager.state['installations']}
        assert set(remaining) == {v2, v3}
        assert remaining[v2]['supersededBy'] == v3
        assert not (manager.root / 'installs' / v1).exists()
        assert (manager.root / 'installs' / v2).exists()
        assert (manager.root / 'installs' / v3).exists()
    finally:
        await manager.close()


async def test_update_sources_skips_legacy_incus_runner_checks_when_backend_not_incus(managed, tmp_path, monkeypatch):
    from amplifier_web import managed_incus_updates, managed_runner_updates, test_environment_setup as setup

    runner_calls = []
    incus_calls = []
    monkeypatch.setattr(managed_runner_updates, 'update_sources', lambda app: (runner_calls.append(app), [{'id': 'managed-runner:dtu', 'runnerKind': 'managed-dtu-core'}])[1])
    monkeypatch.setattr(managed_incus_updates, 'update_sources', lambda app: (incus_calls.append(app), [{'id': 'managed-runner:incus:local', 'runnerKind': 'managed-incus-engine'}])[1])

    # Absent test-environments.json and test-runners.json: neither legacy updater runs.
    rows = managed.update_sources()
    assert runner_calls == [] and incus_calls == []
    assert [r['installationId'] for r in rows] == ['old']

    # Sandbox or disabled config: both legacy runner and incus updaters are skipped.
    for config in (
        {'enabled': True, 'backend': 'sandbox', 'installationId': 'old'},
        {'enabled': False, 'backend': 'incus', 'installationId': 'old'},
        {'enabled': False, 'backend': 'docker', 'installationId': 'old'},
    ):
        setup.write_json(tmp_path / 'test-environments.json', config)
        rows = managed.update_sources()
        assert runner_calls == [] and incus_calls == []
        assert [r['installationId'] for r in rows] == ['old']

    # Enabled Docker backend: managed_runner_updates runs (preserving Docker DTU policy row),
    # while managed_incus_updates stays skipped when test-runners.json is absent.
    setup.write_json(tmp_path / 'test-environments.json', {'enabled': True, 'backend': 'docker', 'installationId': 'old'})
    rows = managed.update_sources()
    assert len(runner_calls) == 1 and incus_calls == []
    runner_calls.clear()

    # Sandbox + remote test-runners.json: runner_updates still skipped, remote incus_updates runs.
    setup.write_json(tmp_path / 'test-environments.json', {'enabled': True, 'backend': 'sandbox'})
    setup.write_json(tmp_path / 'test-runners.json', {'version': 1, 'runners': []})
    rows = managed.update_sources()
    assert runner_calls == [] and len(incus_calls) == 1
    assert any(r.get('runnerKind') == 'managed-incus-engine' for r in rows)
    (tmp_path / 'test-runners.json').unlink()
    incus_calls.clear()

    # Enabled Incus backend: both legacy updaters remain 100% preserved.
    setup.write_json(tmp_path / 'test-environments.json', {'enabled': True, 'backend': 'incus', 'installationId': 'old'})
    rows = managed.update_sources()
    assert len(runner_calls) == 1 and len(incus_calls) == 1
    assert {r.get('runnerKind') for r in rows if r.get('runnerKind')} == {'managed-dtu-core', 'managed-incus-engine'}


async def test_update_sources_preserves_docker_policy_governed_runner_row(tmp_path, monkeypatch):
    from amplifier_web import managed_incus_updates, task_environments as environments, test_environment_setup as setup

    monkeypatch.setattr(environments, 'SUPPORTED_HOST', True)
    monkeypatch.setattr(managed_incus_updates, 'update_sources', lambda app: pytest.fail('Incus updates must not run on Docker-only host'))

    service = Service(tmp_path)
    manager = SmartToolsManager(service)
    service.smart_tools = manager
    try:
        identity = 'a' * 24
        commit = 'b' * 40
        python = tmp_path / 'smart-tools' / 'installs' / identity / 'venv' / 'bin' / 'python'
        python.parent.mkdir(parents=True)
        python.symlink_to(sys.executable)
        manager.state['installations'].append({
            'id': identity, 'name': 'DTU', 'repository': environments.REPOSITORY,
            'ref': 'main', 'commit': commit, 'status': 'installed', 'extras': [], 'path': '.',
            'python': str(python), 'binDir': str(python.parent), 'sourceDir': str(tmp_path / 'src'),
        })
        raw = {'enabled': True, 'backend': 'docker', 'installationId': identity, 'commit': commit,
               'dockerHost': 'unix:///owned.sock'}
        setup.write_json(tmp_path / 'test-environments.json', raw)
        receipt_path = setup.root(service) / ('c' * 32 + '.json')

        # 1. Pinned tag policy stays non-eligible ('pinned') and configured, never overridden by raw smart-tool row.
        setup.write_json(receipt_path, {
            'id': 'c' * 32, 'state': 'completed', 'backend': 'docker', 'priorConfiguration': None,
            'installationId': identity, 'candidateConfiguration': raw,
            'runnerSourcePolicy': {'version': 1, 'repository': environments.REPOSITORY, 'ref': 'v0.8.0'},
            'proof': {'configurationReady': True},
        })
        pinned_rows = manager.update_sources()
        assert len(pinned_rows) == 1
        assert pinned_rows[0]['label'] == 'DTU Smart Tool'
        assert pinned_rows[0]['eligible'] is False
        assert pinned_rows[0]['status'] == 'pinned'
        assert pinned_rows[0]['usage'] == 'configured'
        assert pinned_rows[0]['usageEvidence'] == ['Docker Compose tests']

        # 2. Tracking ref='main' policy stays eligible ('not_checked') and usage='configured'.
        setup.write_json(receipt_path, {
            'id': 'c' * 32, 'state': 'completed', 'backend': 'docker', 'priorConfiguration': None,
            'installationId': identity, 'candidateConfiguration': raw,
            'runnerSourcePolicy': {'version': 1, 'repository': environments.REPOSITORY, 'ref': 'main'},
            'proof': {'configurationReady': True},
        })
        main_rows = manager.update_sources()
        assert len(main_rows) == 1
        assert main_rows[0]['label'] == 'DTU Smart Tool'
        assert main_rows[0]['eligible'] is True
        assert main_rows[0]['status'] == 'not_checked'
        assert main_rows[0]['usage'] == 'configured'
        assert main_rows[0]['ref'] == 'main'
        assert main_rows[0]['usageEvidence'] == ['Docker Compose tests']

        # 3. Owner-managed Docker config without setup receipt stays non-eligible ('local') and usage='configured'.
        receipt_path.unlink()
        local_rows = manager.update_sources()
        assert len(local_rows) == 1
        assert local_rows[0]['label'] == 'DTU Smart Tool'
        assert local_rows[0]['eligible'] is False
        assert local_rows[0]['status'] == 'local'
        assert local_rows[0]['usage'] == 'configured'
    finally:
        await manager.close()


def test_managed_runner_updates_never_classifies_sandbox_as_dtu_core(tmp_path):
    from amplifier_web import managed_runner_updates, test_environment_setup as setup

    app = SimpleNamespace(
        data_dir=tmp_path,
        smart_tools=SimpleNamespace(state={'installations': [{'id': 'a' * 24, 'commit': 'b' * 40, 'repository': 'https://github.com/bkrabach/amplifier-smart-tool-sandbox'}], 'servers': []}),
    )
    setup.write_json(tmp_path / 'test-environments.json', {
        'enabled': True, 'backend': 'sandbox', 'installationId': 'a' * 24, 'commit': 'b' * 40,
    })
    assert managed_runner_updates.update_sources(app) == []
