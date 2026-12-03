"""Read-only Repair guidance is bound to the serving installation, not the viewer."""
import json
import os
import shlex
from types import SimpleNamespace

import pytest

from amplifier_web import consumer_setup_operations as operations
from amplifier_web import consumer_setup_discovery as discovery
from test_consumer_repair import current, delivery  # noqa: F401
from test_management import app  # noqa: F401

pytestmark = pytest.mark.skipif(os.name == 'nt', reason='POSIX identity fixtures; native Setup owns Windows repair')


def forbid(*args, **kwargs):
    pytest.fail('Read-only Repair assessment reached an execution or mutation owner')


async def test_repair_info_uses_actual_private_installation_without_effects(current, monkeypatch):
    root, home, state, before, calls = current
    monkeypatch.setattr(operations, '_repair_command', lambda path: 'verified CLI' if path == home else forbid())
    for name in ('observe', 'activate', 'prepare', 'start'):
        monkeypatch.setattr(operations, name, forbid)
    result = operations.repair_info(home)
    assert result['status'] == 'available'
    assert result['installation'] == {'root': str(root), 'home': str(home), 'kind': 'consumer'}
    assert result['command'] == 'verified CLI' and result['channel'] == 'recommended'
    assert 'canRepair' not in result and 'selection' not in result
    assert not calls and state['starts'] == state['stops'] == 0
    assert all(path.read_bytes() == raw for path, raw in before.items())


async def test_unfinished_setup_is_read_without_old_launcher_or_repair(current, monkeypatch):
    root, home, state, before, calls = current
    saved = {'schemaVersion': 1, 'id': 'a' * 32, 'root': str(root), 'home': str(home),
             'kind': 'consumer', 'phase': 'activating', 'privateDiagnostic': 'SECRET'}
    operations._save(root, saved)
    monkeypatch.setattr(operations, 'observe', forbid)
    monkeypatch.setattr(operations, '_repair_command', forbid)
    result = operations.repair_info(home)
    assert result['status'] == 'unfinished' and 'command' not in result
    assert result['operation'] == {'id': 'a' * 32, 'status': 'unfinished'}
    assert 'SECRET' not in json.dumps(result)
    assert operations.read(root / operations.RECORD) == saved
    assert not calls and state['starts'] == state['stops'] == 0
    assert all(path.read_bytes() == raw for path, raw in before.items())


@pytest.mark.parametrize('change', ['home', 'selection', 'channel', 'operation'])
async def test_changed_or_foreign_identity_never_produces_repair_command(current, monkeypatch, change):
    root, home, _, before, _ = current
    read = discovery.discover
    count = 0
    def changed(path):
        nonlocal count
        count += 1
        value = read(path)
        if change == 'home':
            value['home'] = str(home.parent / 'somebody-else')
        elif count == 2:
            if change == 'selection':
                value['selection'] = {'identity': 'c' * 64}
            elif change == 'operation':
                operations._save(root, {'schemaVersion': 1, 'id': 'b' * 32,
                    'root': str(root), 'kind': 'consumer', 'phase': 'starting'})
        return value
    monkeypatch.setattr(discovery, 'discover', changed)
    if change == 'channel':
        values = iter([{'channel': 'recommended', 'operation': None}, {'channel': 'preview', 'operation': None}])
        monkeypatch.setattr(operations, 'online_confirmation', lambda found: next(values))
    monkeypatch.setattr(operations, '_repair_command', lambda _: 'not returned')
    result = operations.repair_info(home)
    assert result['status'] == 'unverified' and 'command' not in result
    assert 'installation' not in result and all(path.read_bytes() == raw for path, raw in before.items())


async def test_malformed_record_or_alias_is_not_an_alternate_installation(current):
    root, home, _, _, _ = current
    alias = home.parent / 'alias'
    alias.symlink_to(home, target_is_directory=True)
    assert operations.repair_info(alias)['status'] == 'unverified'
    operations._save(root, {'schemaVersion': 1, 'id': 'bad', 'root': str(root), 'phase': 'ready'})
    assert operations.repair_info(home)['status'] == 'unverified'


def test_source_checkout_does_not_offer_its_python_as_installed_repair(tmp_path):
    assert operations._repair_command(tmp_path) is None


def test_exact_installed_cli_is_shell_quoted_and_has_no_implicit_consent(tmp_path, monkeypatch):
    import importlib.metadata
    prefix = tmp_path / 'installed Python'
    module = prefix / 'lib/amplifier_web'
    module.mkdir(parents=True)
    source = module / 'consumer_setup_operations.py'
    source.write_text('')
    monkeypatch.setattr(operations, '__file__', str(source))
    monkeypatch.setattr(operations.sys, 'prefix', str(prefix))
    executable = prefix / 'bin/python3.13'
    monkeypatch.setattr(operations.sys, 'executable', str(executable))
    monkeypatch.setattr(importlib.metadata, 'distribution', lambda _: SimpleNamespace(locate_file=lambda _: module))
    monkeypatch.setattr(discovery, '_bootstrap', lambda command: (prefix, {}) if command == [str(executable)] else forbid())
    home = tmp_path / "data $(must-not-run) ' kept"
    command = operations._repair_command(home)
    assert shlex.split(command) == [str(executable), '-B', '-I', '-m', 'amplifier_web.cli', '--data-dir', str(home), 'repair']
    assert '--yes' not in command and '--make-shared-private' not in command


async def test_authenticated_management_read_is_bound_and_preserves_other_maintenance(app, monkeypatch):
    seen = []
    def inspect(home):
        seen.append(home)
        return {'schemaVersion': 1, 'status': 'unverified', 'hostInstanceId': 'not trusted'}
    monkeypatch.setattr(operations, 'repair_info', inspect)
    app.state['maintenance'] = {'backup': 'retained private backup', 'resetOperationId': 'retained reset'}
    app.state.setdefault('workspaceDefaults', {})['hostLabel'] = 'Office computer'
    await app.management.perform('maintenance.repairInfo', {}, command_id='this-read')
    result = app.state['maintenance']['repairInfo']
    assert seen == [app.data_dir]
    assert result['hostInstanceId'] == app.instance_id and result['commandId'] == 'this-read'
    assert result['hostLabel'] == 'Office computer'
    assert app.state['maintenance']['backup'] == 'retained private backup'
    assert app.state['maintenance']['resetOperationId'] == 'retained reset'
