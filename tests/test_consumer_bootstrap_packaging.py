"""Packaging only: no installer executes against the test machine's account."""
import importlib.util
import errno
import json
from pathlib import Path
import shutil
import subprocess
import sys
import zipfile
from types import SimpleNamespace

import pytest
import yaml

from scripts import package_consumer_bootstrap as shared
from scripts import package_consumer_inno as inno
from scripts import package_consumer_ubuntu as ubuntu
from tests.test_online_installer_script import fixture_bootstrap


@pytest.mark.parametrize('change', ['original', 'new', 'missing', 'extra', 'duplicate'])
def test_bootstrap_accepts_only_complete_original_or_current_inventory(tmp_path, change):
    archive, _ = fixture_bootstrap(tmp_path)
    with zipfile.ZipFile(archive) as package:
        entries = {name: package.read(name) for name in package.namelist()}
    if change == 'original':
        entries.pop('amplifier_web/update_diagnostics.py')
    elif change == 'missing':
        entries.pop('amplifier_web/consumer_bundles.py')
    elif change == 'extra':
        entries['private.txt'] = b'not an input'
    selected = tmp_path / 'selected.pyz'
    with zipfile.ZipFile(selected, 'x') as package:
        for name, value in entries.items():
            package.writestr(name, value)
        if change == 'duplicate':
            with pytest.warns(UserWarning, match='Duplicate name'):
                package.writestr('bootstrap.json', entries['bootstrap.json'])
    if change in {'original', 'new'}:
        assert shared.bootstrap(selected, shared.digest(selected))['version'] == '1.2.3'
        # Retained original composition is still supported without rebuilding it.
        result = inno.compose(archive=selected, archive_sha256=shared.digest(selected),
                              target='windows-x86_64', output=tmp_path / 'inno')
        assert result['bootstrapSha256'] == shared.digest(selected)
    else:
        with pytest.raises(ValueError, match='inventory'):
            shared.bootstrap(selected, shared.digest(selected))


def test_real_bootstrap_reports_failure_with_only_stdlib_available(tmp_path):
    archive = tmp_path / 'real.pyz'
    shared.build(archive, version='1.2.3', source='a' * 40)
    result_file = tmp_path / 'result.json'
    result = subprocess.run([sys.executable, '-I', '-S', '-B', str(archive),
        '--yes', '--json', '--destination', 'relative', '--result-file', str(result_file)],
        cwd=tmp_path, capture_output=True, text=True, timeout=20)
    assert result.returncode == 1
    value = json.loads(result.stdout)
    assert value == json.loads(result_file.read_bytes())
    assert value['failurePhase'] == 'validate' and value['errorType'] == 'ValueError'
    assert result.stderr.startswith('AmplifierSetupFailure|validate|ValueError|-|amplifier_web.consumer_online:')
    assert result.stderr.count('\n') == 1


def test_inno_keeps_failure_exit_and_logs_only_validated_closed_facts(tmp_path):
    from amplifier_web.update_diagnostics import ERROR_TYPES
    archive, selected = fixture_bootstrap(tmp_path)
    output = tmp_path / 'inno'
    inno.compose(archive=archive, archive_sha256=selected['sha256'], target='windows-x86_64', output=output)
    definitions = (output / 'selection.iss').read_text()
    assert inno.define('FailureErrorTypes', '|' + '|'.join(['-', *sorted(ERROR_TYPES)]) + '|') in definitions
    assert inno.define('FailureOSCodes', '|' + '|'.join(['-', *sorted(set(errno.errorcode.values()))]) + '|') in definitions
    source = (output / 'setup.iss').read_text()
    assert 'function GetCustomSetupExitCode: Integer;' in source
    assert 'if SetupFailed then Result := 1;' in source
    step = source[source.index('procedure CurStepChanged'):]
    assert step.index('SetupFailed := True;') < step.index('PreparePython;')
    assert step.index("RaiseException('Amplifier setup did not complete.');") < step.index('SetupFailed := False;')
    assert step.count('SetupFailed := False;') == 1
    assert "finally\n    Log('AmplifierSetupWrapper|'" in step
    assert 'if FailureLine(Output.StdErr[Index]) then begin\n            Log(Output.StdErr[Index]);\n            Break;' in step
    assert step.count('Log(') == 2 and 'Output.StdOut' not in step
    assert "SuppressibleMsgBox('Amplifier setup did not finish. For help, share the Setup log.'" in step
    assert "if Length(Line) > 384 then Exit;" in source
    assert "if Length(Value) > 240 then Exit;" in source
    assert "(Length(Value) > 7)" in source
    assert "'{#FailureErrorTypes}'" in source and "'{#FailureOSCodes}'" in source


def test_bootstrap_is_reproducible_runnable_and_hash_bound(tmp_path):
    archive, selected = fixture_bootstrap(tmp_path)
    another = tmp_path / 'second.pyz'
    second = shared.build(another, version='1.2.3', source='a' * 40, root=tmp_path / 'source')
    assert selected['sha256'] == second['sha256']
    assert shared.bootstrap(archive, selected['sha256'])['pythonMinimum'] == '3.13'
    with pytest.raises(ValueError, match='checksum'):
        shared.bootstrap(archive, '0' * 64)
    with zipfile.ZipFile(archive, 'a') as output:
        output.writestr('surprise.py', b'')
    with pytest.raises(ValueError, match='inventory'):
        shared.bootstrap(archive, shared.digest(archive))


def test_bootstrap_bytes_match_between_utf8_lf_and_crlf_checkouts(tmp_path):
    archives = []
    for label, ending in [('lf', b'\n'), ('crlf', b'\r\n')]:
        root = tmp_path / label
        (root / 'amplifier_web').mkdir(parents=True)
        source = '# Amplifier — same source\nvalue = "café"\n'.encode('utf-8')
        files = {f'amplifier_web/{name}.py': source for name in shared.MODULES}
        files['LICENSE'] = 'License — unchanged\nSecond line\n'.encode('utf-8')
        for name, raw in files.items():
            (root / name).write_bytes(raw.replace(b'\n', ending))
        before = {name: (root / name).read_bytes() for name in files}
        archive = tmp_path / (label + '.pyz')
        shared.build(archive, version='1.2.3', source='a' * 40, root=root)
        assert {name: (root / name).read_bytes() for name in files} == before
        with zipfile.ZipFile(archive) as package:
            assert {name: package.read(name) for name in files} == files
        archives.append(archive.read_bytes())
    assert archives[0] == archives[1]


@pytest.mark.parametrize('url', [
    'http://github.com/microsoft/amplifier-unified/releases/download/v1.2.3/bootstrap.pyz',
    'https://token@github.com/microsoft/amplifier-unified/releases/download/v1.2.3/bootstrap.pyz',
    'https://github.com/microsoft/amplifier-unified/releases/download/latest/bootstrap.pyz',
    'https://github.com/microsoft/amplifier-unified/releases/download/v1.2.3/../bootstrap.pyz',
    'https://github.com/microsoft/amplifier-unified/releases/download/v1.2.3/bootstrap.pyz?token=x',
    'https://github.com/microsoft/amplifier-unified/releases/latest/download/bootstrap.pyz',
])
def test_bootstrap_url_is_immutable_public_and_credential_free(url):
    with pytest.raises(ValueError, match='immutable public'):
        shared.public_url(url)


@pytest.mark.parametrize('target,architecture', [('windows-x86_64', 'x64compatible'), ('windows-aarch64', 'arm64')])
def test_inno_source_wraps_same_bootstrap_and_native_download(tmp_path, target, architecture):
    archive, selected = fixture_bootstrap(tmp_path)
    output = tmp_path / 'inno'
    result = inno.compose(archive=archive, archive_sha256=selected['sha256'], target=target, output=output)
    assert result['compiled'] is False and result['nativeInstallQualified'] is False
    assert shared.digest(output / 'bootstrap.pyz') == selected['sha256']
    definitions = (output / 'selection.iss').read_text()
    asset = shared.python_asset(target)
    assert asset['url'] in definitions and asset['sha256'] in definitions
    assert f'AllowedArchitecture "{architecture}"' in definitions
    template = (output / 'setup.iss').read_text()
    assert 'PrivilegesRequired=lowest' in template and 'external download ignoreversion' in template
    assert 'CreateAppDir=no' in template and 'Uninstallable=no' in template
    assert template.count('ExtractArchive(') == 2
    assert "if Channel <> ''" in template
    assert 'windows_bootstrap_native' not in template
    assert '{tmp}\\amplifier-setup-result.json' in template
    assert 'SetupIconFile=amplifier-windows.ico' in template
    assert (output / 'amplifier-windows.ico').read_bytes() == shared.branding('amplifier-windows.ico').read_bytes()
    assert (output / 'notices/Amplifier-branding-LICENSE.txt').read_bytes() == shared.branding('LICENSE').read_bytes()


def inno_fixture():
    path = Path(__file__).with_name('fixtures') / 'consumer_inno_compile.py'
    spec = importlib.util.spec_from_file_location('inno_compile_fixture', path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def native_originals(tmp_path, target):
    archive, bootstrap = fixture_bootstrap(tmp_path)
    bootstrap_folder = tmp_path / 'original-bootstrap' / 'online-bootstrap'
    bootstrap_folder.mkdir(parents=True)
    shutil.copyfile(archive, bootstrap_folder / 'amplifier-unified-bootstrap.pyz')
    (bootstrap_folder / 'bootstrap-receipt.json').write_text(json.dumps(bootstrap))
    client = tmp_path / 'original-client'; client.mkdir()
    manifest = {'schema_version': 1, 'product': 'amplifier-client-windows', 'version': '0.1.0',
                'source': 'b' * 40, 'targets': [target], 'entrypoint': 'Amplifier.exe'}
    (client / 'client-manifest.json').write_text(json.dumps(manifest))
    with zipfile.ZipFile(client / 'client.zip', 'w') as zipped:
        zipped.writestr('Amplifier.exe', b'MZ original native client')
    runtime = client / 'MicrosoftEdgeWebview2Setup.exe'
    runtime.write_bytes(b'MZ retained prerequisite')
    (client / 'webview2-manifest.json').write_text(json.dumps({
        'schema_version': 1, 'product': 'microsoft-edge-webview2-bootstrapper', 'signature': 'Valid',
        'publisher': 'CN=Microsoft Corporation, O=Microsoft Corporation, C=US',
        'url': 'https://go.microsoft.com/fwlink/p/?LinkId=2124703',
        'bytes': runtime.stat().st_size, 'sha256': shared.digest(runtime)}))
    selection = {'target': target,
        'bootstrap': {'runId': '101', 'attempt': 1, 'source': bootstrap['source'], 'artifactId': 11},
        'client': {'runId': '102', 'attempt': 1, 'source': 'b' * 40, 'artifactId': 12}}
    folders = {11: bootstrap_folder.parent, 12: client}
    class Github:
        def __init__(self):
            self.downloads = []
            self.endpoints = {}
            self.metadata = {row['artifactId']: {'id': row['artifactId'], 'expired': False,
                'workflow_run': {'id': int(row['runId']), 'head_sha': row['source']},
                'name': 'online-bootstrap' if key == 'bootstrap' else 'original-native-client'}
                for key, row in selection.items() if isinstance(row, dict)}
        def json(self, endpoint):
            if '/actions/artifacts/' in endpoint:
                return self.metadata[int(endpoint.rsplit('/', 1)[1])]
            return self.endpoints.get(endpoint, {})
        def artifact(self, repository, chosen, *, workflows, name, destination):
            self.downloads.append((repository, chosen, workflows, name))
            shutil.copytree(folders[chosen['artifactId']], destination)
            return {'repository': repository, **chosen, 'artifact': name, 'transportSha256': 'f' * 64}
    return selection, bootstrap, client, Github()


@pytest.mark.parametrize('target', ['windows-x86_64', 'windows-aarch64'])
def test_native_inno_job_reuses_exact_bootstrap_and_native_artifacts(tmp_path, monkeypatch, target):
    fixture = inno_fixture()
    # Hosted Windows can expose the account's default TEMP as RUNNER~1.
    # Native package readers deliberately reject that short-name component.
    aliased_temp = tmp_path / 'RUNNER~1'
    aliased_temp.mkdir()
    monkeypatch.setattr(fixture.tempfile, 'tempdir', str(aliased_temp))
    runner_temp = tmp_path / 'runner-temp'
    runner_temp.mkdir()
    monkeypatch.setenv('RUNNER_TEMP', str(runner_temp))
    selection, bootstrap, _, github = native_originals(tmp_path, target)
    acquire = fixture.native_inputs
    monkeypatch.setattr(fixture, 'native_inputs', lambda text, work: acquire(text, work, github=github))
    monkeypatch.setattr(fixture, 'build', lambda *a, **k: pytest.fail('Never rebuild the selected bootstrap'))
    monkeypatch.setattr(fixture, 'sys', SimpleNamespace(platform='win32'))
    monkeypatch.setenv('GITHUB_ACTIONS', 'true')
    monkeypatch.setenv('RUNNER_ENVIRONMENT', 'github-hosted')
    monkeypatch.setattr(fixture.subprocess, 'check_output', lambda *a, **k: 'c' * 40)
    compiler = tmp_path / 'iscc.exe'; compiler.write_bytes(b'MZ compiler')
    calls = []
    def compile(**kwargs):
        calls.append(kwargs)
        from amplifier_web.windows_files import _component
        for component in Path(kwargs['output']).relative_to(tmp_path).parts:
            _component(component)
        # Exercise the real native inventory and prerequisite checks; replace
        # only execution of the Windows compiler in this portable test.
        result = inno.compose(**{**kwargs, 'compiler': None})
        executable = Path(kwargs['output']) / f"AmplifierSetup-{result['version']}-{target}.exe"
        executable.write_bytes(b'MZ original compiled installer')
        return {**result, 'compiled': True, 'file': str(executable), 'sha256': shared.digest(executable)}
    monkeypatch.setattr(fixture, 'compose', compile)
    receipt, output = tmp_path / 'result.json', tmp_path / 'retained'
    result = fixture.run(compiler, receipt, output, native=json.dumps(selection))
    assert result['ok'] and result['source'] == 'c' * 40
    assert result['bootstrapSource'] == bootstrap['source'] and result['version'] == bootstrap['version']
    assert len(github.downloads) == 2 and len(calls) == 1 and calls[0]['target'] == target
    assert set(calls[0]) >= {'client', 'client_manifest', 'prerequisite', 'prerequisite_manifest'}
    compiled = json.loads((output / (target + '-receipt.json')).read_bytes())
    assert compiled['desktop']['source'] == selection['client']['source']
    assert compiled['desktop']['target'] == target and compiled['nativeInstallQualified'] is False
    assert shared.digest(output / 'amplifier-unified-bootstrap.pyz') == bootstrap['sha256']
    assert result['setupExecuted'] is False and result['nativeInstallQualified'] is False
    assert not calls[0]['client'].exists()  # The downloaded compiler inputs are temporary.
    assert not list(aliased_temp.iterdir()) and not list(runner_temp.iterdir())
    workflow = (shared.ROOT / '.github/workflows/windows-private-shell.yml').read_text()
    assert 'INNO_NATIVE_INPUTS: ${{ inputs.native_inputs }}' in workflow
    assert "@('--native-inputs', $env:INNO_NATIVE_INPUTS)" in workflow
    assert "inputs.native_inputs != ''" in workflow


def test_native_inno_workflow_limits_cross_repository_token_to_explicit_manual_composition():
    workflow = yaml.load((shared.ROOT / '.github/workflows/windows-private-shell.yml').read_text(),
                         Loader=yaml.BaseLoader)
    job = workflow['jobs']['online-bootstrap']
    assert job['permissions'] == {'contents': 'read', 'actions': 'read'}
    steps = [step for step in job['steps'] if 'GH_TOKEN' in step.get('env', {})]
    assert len(steps) == 1
    assert steps[0]['env']['GH_TOKEN'] == (
        "${{ github.event_name == 'workflow_dispatch' && inputs.native_inputs != '' "
        "&& secrets.CONSUMER_ARTIFACTS_READ_TOKEN || github.token }}")
    assert 'GH_TOKEN' not in job.get('env', {}) and 'GH_TOKEN' not in workflow.get('env', {})
    assert steps[0]['env']['INNO_NATIVE_INPUTS'] == '${{ inputs.native_inputs }}'
    assert '${{ inputs.native_inputs }}' not in steps[0]['run']


@pytest.mark.parametrize('changed', [None, 'tree', 'parent', 'reversed-parents', 'single-parent',
                                    'event', 'failed-run', 'checkout-id', 'head-id'])
def test_native_inno_binds_original_pr_checkout_without_rewriting_manifest(tmp_path, changed):
    fixture = inno_fixture()
    selection, _, client, github = native_originals(tmp_path, 'windows-x86_64')
    path = client / 'client-manifest.json'
    manifest = json.loads(path.read_bytes()); manifest['source'] = 'c' * 40
    path.write_text(json.dumps(manifest)); original = path.read_bytes()
    repository = 'bkrabach/amplifier-client-windows'
    run = {'id': 102, 'head_sha': 'b' * 40, 'run_attempt': 1,
           'repository': {'full_name': repository}, 'head_repository': {'full_name': repository},
           'path': '.github/workflows/build.yml', 'status': 'completed',
           'conclusion': 'success', 'event': 'pull_request'}
    checkout = {'sha': 'c' * 40, 'tree': {'sha': 'd' * 40},
                'parents': [{'sha': 'a' * 40}, {'sha': 'b' * 40}]}
    head = {'sha': 'b' * 40, 'tree': {'sha': 'd' * 40}}
    if changed == 'tree': head['tree']['sha'] = 'e' * 40
    elif changed == 'parent': checkout['parents'][1]['sha'] = 'e' * 40
    elif changed == 'reversed-parents': checkout['parents'].reverse()
    elif changed == 'single-parent': checkout['parents'].pop(0)
    elif changed == 'event': run['event'] = 'workflow_dispatch'
    elif changed == 'failed-run': run['conclusion'] = 'failure'
    elif changed == 'checkout-id': checkout['sha'] = 'e' * 40
    elif changed == 'head-id': head['sha'] = 'e' * 40
    github.endpoints = {
        f'repos/{repository}/actions/runs/102': run,
        f'repos/{repository}/git/commits/' + 'c' * 40: checkout,
        f'repos/{repository}/git/commits/' + 'b' * 40: head}
    if changed:
        with pytest.raises(ValueError):
            fixture.native_inputs(json.dumps(selection), tmp_path / 'acquired', github=github)
    else:
        _, _, _, arguments, origins = fixture.native_inputs(
            json.dumps(selection), tmp_path / 'acquired', github=github)
        assert arguments['client_manifest'].read_bytes() == original
        assert origins['client']['source'] == 'b' * 40
        assert origins['client']['checkoutSource'] == 'c' * 40
        assert origins['client']['checkoutTree'] == 'd' * 40
    assert path.read_bytes() == original


@pytest.mark.parametrize('changed', ['artifact-run', 'artifact-source', 'expired', 'bootstrap-source', 'client-source', 'archive-path'])
def test_native_inno_inputs_refuse_changed_originals_before_composition(tmp_path, changed):
    fixture = inno_fixture()
    selection, _, client, github = native_originals(tmp_path, 'windows-x86_64')
    if changed == 'artifact-run':
        github.metadata[11]['workflow_run']['id'] = 900
    elif changed == 'artifact-source':
        github.metadata[11]['workflow_run']['head_sha'] = 'f' * 40
    elif changed == 'expired':
        github.metadata[11]['expired'] = True
    elif changed == 'bootstrap-source':
        path = tmp_path / 'original-bootstrap' / 'online-bootstrap' / 'bootstrap-receipt.json'
        receipt = json.loads(path.read_bytes()); receipt['source'] = 'f' * 40
        path.write_text(json.dumps(receipt))
    elif changed == 'client-source':
        path = client / 'client-manifest.json'
        manifest = json.loads(path.read_bytes()); manifest['source'] = 'f' * 40
        path.write_text(json.dumps(manifest))
    else:
        with zipfile.ZipFile(client / 'client.zip', 'w') as zipped:
            zipped.writestr('../outside.exe', b'not allowed')
    with pytest.raises(ValueError):
        fixture.native_inputs(json.dumps(selection), tmp_path / 'acquired', github=github)
    if changed in {'artifact-run', 'artifact-source', 'expired'}:
        assert not github.downloads


@pytest.mark.parametrize('changed', [None, 'arm', 'source', 'bootstrap-bytes', 'installer-bytes', 'existing'])
def test_inno_retention_preserves_original_bytes_and_typed_receipts(tmp_path, changed):
    fixture = inno_fixture()
    archive = tmp_path / 'amplifier-unified-bootstrap.pyz'
    bootstrap = shared.build(archive, version='1.2.3', source='a' * 40)
    executable = tmp_path / 'AmplifierSetup-1.2.3-windows-x86_64.exe'
    executable.write_bytes(b'MZ original compiled fixture')
    compiled = {'schemaVersion': 1, 'kind': 'windows-inno-online-bootstrap', 'target': 'windows-x86_64',
                'version': bootstrap['version'], 'source': bootstrap['source'], 'compiled': True,
                'signed': False, 'nativeInstallQualified': False, 'file': str(executable),
                'sha256': shared.digest(executable), 'bootstrapSha256': bootstrap['sha256'],
                'pythonArchiveSha256': shared.python_asset('windows-x86_64')['sha256']}
    output = tmp_path / 'retained'
    if changed == 'arm':
        compiled['target'] = 'windows-aarch64'
    elif changed == 'source':
        compiled['source'] = 'b' * 40
    elif changed == 'bootstrap-bytes':
        archive.write_bytes(b'changed')
    elif changed == 'installer-bytes':
        executable.write_bytes(b'changed')
    elif changed == 'existing':
        output.mkdir(); (output / 'keep').write_text('original')
    if changed is not None:
        with pytest.raises(FileExistsError if changed == 'existing' else ValueError):
            fixture.retain_originals(output, archive, bootstrap, compiled)
        if changed == 'existing':
            assert (output / 'keep').read_text() == 'original'
        else:
            assert not output.exists()
        return
    result = fixture.retain_originals(output, archive, bootstrap, compiled)
    assert {path.name for path in output.iterdir()} == {
        archive.name, executable.name, 'bootstrap-receipt.json', 'windows-x86_64-receipt.json'}
    assert json.loads((output / 'bootstrap-receipt.json').read_bytes()) == bootstrap
    assert json.loads((output / 'windows-x86_64-receipt.json').read_bytes()) == compiled
    assert [(row['file'], row['sha256']) for row in result] == [
        (archive.name, bootstrap['sha256']), (executable.name, compiled['sha256'])]
    for path in (archive, executable):
        assert (output / path.name).read_bytes() == path.read_bytes()


@pytest.mark.parametrize('location', ['missing', 'relative', 'absent-folder', 'file'])
def test_inno_job_refuses_unusable_runner_temp_without_default_fallback(tmp_path, monkeypatch, location):
    fixture = inno_fixture()
    monkeypatch.setattr(fixture, 'sys', SimpleNamespace(platform='win32'))
    monkeypatch.setenv('GITHUB_ACTIONS', 'true')
    monkeypatch.setenv('RUNNER_ENVIRONMENT', 'github-hosted')
    monkeypatch.setattr(fixture.subprocess, 'check_output', lambda *a, **k: 'a' * 40)
    monkeypatch.setattr(fixture, 'build', lambda *a, **k: pytest.fail('No bootstrap build before staging'))
    compiler = tmp_path / 'iscc.exe'; compiler.write_bytes(b'MZ compiler')
    if location == 'missing':
        monkeypatch.delenv('RUNNER_TEMP', raising=False)
    elif location == 'relative':
        monkeypatch.setenv('RUNNER_TEMP', 'relative-folder')
    else:
        folder = tmp_path / 'runner-temp'
        if location == 'file':
            folder.write_text('not a folder')
        monkeypatch.setenv('RUNNER_TEMP', str(folder))
    receipt, output = tmp_path / 'result.json', tmp_path / 'retained'
    with pytest.raises((ValueError, FileNotFoundError, NotADirectoryError)):
        fixture.run(compiler, receipt, output)
    result = json.loads(receipt.read_bytes())
    assert result['ok'] is False and result['compiled'] == []
    assert result['setupExecuted'] is False and not output.exists()


def test_inno_job_keeps_x64_original_when_later_arm_compilation_fails(tmp_path, monkeypatch):
    fixture = inno_fixture()
    monkeypatch.setattr(fixture, 'sys', SimpleNamespace(platform='win32'))
    monkeypatch.setenv('GITHUB_ACTIONS', 'true')
    monkeypatch.setenv('RUNNER_ENVIRONMENT', 'github-hosted')
    monkeypatch.setenv('RUNNER_TEMP', str(tmp_path))
    monkeypatch.setattr(fixture.subprocess, 'check_output', lambda *args, **kwargs: 'a' * 40)
    compiler = tmp_path / 'iscc.exe'; compiler.write_bytes(b'MZ compiler fixture')
    original = {}
    def compose(**kwargs):
        if kwargs['target'] == 'windows-aarch64':
            raise RuntimeError('ARM compilation failed')
        # The maintained composer still supplies the typed build inputs. Only
        # native compiler execution is replaced in this portable retention test.
        result = inno.compose(**{**kwargs, 'compiler': None})
        executable = Path(kwargs['output']) / f"AmplifierSetup-{result['version']}-windows-x86_64.exe"
        executable.write_bytes(b'MZ original compiled fixture')
        result.update(compiled=True, file=str(executable), sha256=shared.digest(executable))
        original.update(result)
        return result
    monkeypatch.setattr(fixture, 'compose', compose)
    receipt, output = tmp_path / 'result.json', tmp_path / 'retained'
    with pytest.raises(RuntimeError, match='ARM compilation failed'):
        fixture.run(compiler, receipt, output)
    result = json.loads(receipt.read_bytes())
    assert result['ok'] is False and result['setupExecuted'] is False
    assert result['nativeInstallQualified'] is False
    assert result['compiled'][0]['scope'] == 'retained-original'
    assert json.loads((output / 'windows-x86_64-receipt.json').read_bytes()) == original
    assert shared.digest(output / Path(original['file']).name) == original['sha256']
    assert not Path(original['file']).exists()  # Temporary compiler tree cleaned.
    workflow = (shared.ROOT / '.github/workflows/windows-private-shell.yml').read_text()
    assert '--output "$env:RUNNER_TEMP/online-bootstrap"' in workflow
    assert '${{ runner.temp }}/online-bootstrap/' in workflow


@pytest.mark.skipif(shutil.which('dpkg-deb') is None, reason='Native Debian package inspection needs dpkg-deb')
@pytest.mark.parametrize('target,architecture', [('linux-x86_64', 'amd64'), ('linux-aarch64', 'arm64')])
def test_deb_owns_only_bootstrap_and_never_personal_setup(tmp_path, monkeypatch, target, architecture):
    archive, selected = fixture_bootstrap(tmp_path)
    class Python:
        def prepare(self, mapped, cache, destination):
            assert mapped == shared.TARGETS[target]
            (destination / 'bin').mkdir(parents=True)
            entry = destination / 'bin/python3.13'
            entry.write_text('#!/bin/sh\nexit 0\n'); entry.chmod(0o755)
            return {'target': mapped, 'fixture': True}
    monkeypatch.setattr(ubuntu, 'python_support', Python)
    package = tmp_path / 'setup.deb'
    result = ubuntu.compose(archive=archive, archive_sha256=selected['sha256'], target=target,
                            cache=tmp_path / 'cache', output=package)
    assert result['installsApplication'] is False and result['changesUserData'] is False
    metadata = subprocess.check_output(['dpkg-deb', '--field', str(package)], text=True)
    assert f'Architecture: {architecture}' in metadata
    control = tmp_path / 'control'; payload = tmp_path / 'payload'
    subprocess.run(['dpkg-deb', '--control', str(package), str(control)], check=True)
    subprocess.run(['dpkg-deb', '--extract', str(package), str(payload)], check=True)
    assert {p.name for p in control.iterdir()} == {'control'}
    assert {p.name for p in payload.iterdir()} == {'usr'}
    launcher = (payload / 'usr/bin/amplifier-setup').read_text()
    assert 'without sudo' in launcher and '-I -B' in launcher
    assert '--channel' not in launcher and '--repair' not in launcher
    assert shared.digest(payload / 'usr/lib/amplifier-setup/bootstrap.pyz') == selected['sha256']
    assert 'Icon=amplifier\n' in (payload / 'usr/share/applications/amplifier-setup.desktop').read_text()
    assert (payload / 'usr/share/icons/hicolor/256x256/apps/amplifier.png').read_bytes() == shared.branding('amplifier-icon-256.png').read_bytes()
    assert (payload / 'usr/share/doc/amplifier-setup/branding-LICENSE').read_bytes() == shared.branding('LICENSE').read_bytes()
    assert not list(tmp_path.glob('.ubuntu-bootstrap-*'))
