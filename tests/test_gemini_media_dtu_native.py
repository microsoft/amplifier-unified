"""Manual Gemini qualification on a distinct GitHub-hosted Docker daemon.

Uses the same installed AppService runner and checkout-only cleanup fixture as
prepared-runtime-native. Never imports, repairs or adopts a live installation.
"""
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import tarfile

import pytest

from amplifier_web import task_environments as owner, test_dependency_layers
from amplifier_web.service import AppService
from amplifier_web.smart_tools import SmartToolsManager
from native_cleanup_fixture import checkout_cleanup, require_absent
from test_prepared_preset_native import NoModelRuntime, command, save

pytestmark = pytest.mark.skipif(os.environ.get('CHECK_SUITE') != 'gemini-media-native',
                               reason='Manual gemini-media-native suite owns this hosted guest')


async def test_gemini_media_in_independent_prepared_guest(monkeypatch):
    await run_in_independent_prepared_guest(monkeypatch, name='gemini',
        probe='python tests/fixtures/gemini_media_dtu_probe.py')


async def run_in_independent_prepared_guest(monkeypatch, *, name, probe, portable_handoff=False):
    """One fixed caller-selected probe; lifecycle and uncertain-effect rules shared."""
    assert os.environ.get('GITHUB_ACTIONS') == 'true'
    assert os.environ.get('RUNNER_ENVIRONMENT') == 'github-hosted'
    root = Path(os.environ['CLEANUP_NATIVE_ROOT']).resolve()
    output = Path(os.environ['CLEANUP_NATIVE_OUTPUT']).resolve()
    source = Path(os.environ['NATIVE_SOURCE_ROOT']).resolve()
    engine = command('docker', '--host', 'unix:///var/run/docker.sock', 'info', '--format', '{{.ID}}')
    assert engine and engine != 'ea270c64-da9b-4e45-b998-c097d9914fca'
    report = {'profile': 'python-project', 'engineId': engine, 'passed': False,
              'cleanupComplete': False, 'calls': []}
    result_path = output / (name + '-guest.json')
    assert not result_path.exists(), 'Inspect the original attempt instead of replaying it'
    save(result_path, report)
    monkeypatch.setenv('AMPLIFIER_HOME', str(root / (name + '-home')))
    app = AppService(root / 'app', NoModelRuntime(), workspace=source)
    app.smart_tools = SmartToolsManager(app)
    await app.dispatch('workspace.add', {'path': str(source)})
    session = app._new_session({'title': 'Offline ' + name + ' qualification'})
    app.state['sessions'] = [session]
    app.state['selectedSessionId'] = session['id']
    app._publish()
    tool_id = hashlib.sha256(owner.DTU_COMMIT.encode()).hexdigest()[:24]
    app.smart_tools.state['installations'].append({'id': tool_id, 'status': 'installed',
        'commit': owner.DTU_COMMIT, 'repository': owner.REPOSITORY, 'extras': [],
        'python': os.environ['UNIFIED_DTU_PYTHON']})
    config_path = app.data_dir / 'test-environments.json'
    save(config_path, {'enabled': True, 'installationId': tool_id, 'commit': owner.DTU_COMMIT,
        'backend': 'docker', 'dockerHost': 'unix:///var/run/docker.sock', 'image': owner.APPROVED_IMAGE,
        'maxRunning': 1, 'maxInstances': 1, 'minFreeBytes': 1024**3})
    config_path.chmod(0o600)
    config, availability, reason = owner.configuration(app)
    assert availability == 'ready', reason
    workspace = next(w for w in app.state['workspaces'] if w['path'] == str(source))
    row = None
    checkout_cleanup(monkeypatch)

    async def act(action, **values):
        nonlocal row
        args = {'workspaceId': workspace['id'], 'sessionId': session['id'],
                'requestId': name + '-' + action, **values}
        if row:
            args.update(id=row['id'], expectedRevision=row['revision'])
        report['calls'].append({'action': action, 'phase': 'before-effect'})
        save(result_path, report)
        try:
            result = (await app.dispatch('workspace.environments.' + action, args,
                                        command_id='native-' + args['requestId']))['result']
            report['calls'][-1] = {'action': action, 'result': result}
            if result.get('resource'):
                row = owner.get(app.data_dir, session['id'], result['resource']['id'])
            request = result['request']
            # A known nonzero command is terminal, unlike a transport failure
            # or uncertain effect. The portable caller may inspect its retained
            # build outcome after cleanup; it still cannot call failures passed.
            terminal_failure = (
                portable_handoff and action == 'execute' and request['state'] == 'failed'
                and request.get('result', {}).get('ok') is True
                and type(request['result'].get('result', {}).get('exit_code')) is int
                and request['result']['result']['exit_code'] != 0
            )
            assert request['state'] == 'completed' or terminal_failure, result
            return result
        finally:
            if row:
                row = owner.get(app.data_dir, session['id'], row['id'])
            else:
                original = app.operations.requests.read(session['id'], args['requestId'])
                report['originalRequest'] = original
                if original and original.get('resourceId'):
                    row = owner.get(app.data_dir, session['id'], original['resourceId'])
            save(result_path, report)

    try:
        started = await act('start', profileId='python-project', preserveSource=False)
        row = owner.get(app.data_dir, session['id'], started['resource']['id'])
        report['owner'] = row
        report['executionContract'] = started['resource']['executionContract']
        checked = await act('execute', command=probe, timeoutSeconds=1800)
        execution = checked['request']['result']['result']
        report['execution'] = execution
        if not portable_handoff:
            assert execution['exit_code'] == 0, execution
        report['passed'] = execution['exit_code'] == 0
    finally:
        try:
            if row:
                row = owner.get(app.data_dir, session['id'], row['id'])
                assert not row.get('pendingRequest'), 'Unsettled operation; no cleanup/replay under a new identity'
                if row.get('environmentState') == 'running':
                    await act('stop')
                assert row.get('environmentState') in {'stopped', 'not-started'}, row
                removed = await act('remove')
                result = removed['request']['result']
                assert result['retention']['verified'] is True
                archives = result.get('archives') or result.get('guestRemoval', {}).get('archives')
                assert archives
                for archive in archives:
                    path = Path(archive['destination'])
                    assert hashlib.sha256(path.read_bytes()).hexdigest() == archive['sha256']
                    shutil.copyfile(path, output / (name + '-' + path.name))
                    if portable_handoff and archive['source'] == '/artifacts':
                        report['portableArchive'] = {'path': str(output / (name + '-' + path.name)),
                            'sha256': archive['sha256'], 'size': path.stat().st_size}
                    if archive['source'] == '/artifacts' and report['passed']:
                        with tarfile.open(path) as stream:
                            matches = [m for m in stream.getmembers() if m.isfile() and m.name.endswith('/comparison.json')]
                            assert len(matches) == 1
                            assert json.loads(stream.extractfile(matches[0]).read())['passed'] is True
                observed = owner.invoke(config, app.data_dir, row, 'reconcile', {'requestId': name + '-absence'})
                report['absence'] = observed
                assert observed['observation']['absenceConfirmed'] is True
                inspected = test_dependency_layers.inspect(app.data_dir)
                assert inspected['complete'] and not inspected['protectedIds'], inspected
                retired = []
                test_dependency_layers.retire(app.data_dir, {x['id']: x for x in inspected['candidates']},
                                             lambda state, item: retired.append({'state': state, **item}))
                report['dependencyRetirement'] = retired
                report['dependencyAfter'] = test_dependency_layers.inspect(app.data_dir)
                require_absent(report['dependencyAfter'])
                report['cleanupComplete'] = True
        finally:
            if row:
                report['finalOwner'] = owner.get(app.data_dir, session['id'], row['id'])
                # Source snapshot is immutable and recoverable by Git; retain the
                # bounded operation/preparation receipts, not its duplicate tar.
                directory = owner.storage.directory(app.data_dir, row)
                receipts = output / (name + '-owner')
                receipts.mkdir(exist_ok=True)
                for path in directory.rglob('*.json'):
                    if path.is_file() and not path.is_symlink() and path.stat().st_size < 1024 * 1024:
                        destination = receipts / path.relative_to(directory)
                        destination.parent.mkdir(parents=True, exist_ok=True)
                        shutil.copyfile(path, destination)
            save(result_path, report)
            await app.close()
    # This is evidence transfer after normal stop/remove/independent absence and
    # dependency retirement. It grants no lifecycle shortcut to either caller.
    return report
