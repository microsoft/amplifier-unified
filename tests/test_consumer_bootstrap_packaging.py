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
    assert "'|validate|resolve|prepare|discover|plan|confirm|install|result-write|'" in source


def test_inno_native_stage_only_extracts_inventory_without_full_setup_or_caller_cleanup():
    source = (Path(__file__).resolve().parents[1] / 'packaging/consumer/windows/setup.iss').read_text()
    rows = [line for line in source.split('[Files]', 1)[1].split('[Code]', 1)[0].splitlines()
            if line.startswith('Source:')]
    native = [line for line in rows if line.startswith('Source: "native\\*";')]
    assert len(native) == 1 and 'DestDir: "{code:NativeDestination}"' in native[0]
    assert 'uninsneveruninstall' in native[0]  # No caller-stage rollback deletion.
    assert all('Check: FullSetup' in line for line in rows if line not in native)
    initial = source.split('function InitializeSetup:', 1)[1].split('function UpdateReadyMemo', 1)[0]
    assert "(StageParameters <> 1) or (NativeStage = '')" in initial
    assert initial.index('Result := False;') < initial.index("if NativeStage <> '' then begin")
    native_mode = initial.split("if NativeStage <> '' then begin", 1)[1].split('\n#ifdef HostArchiveSHA256', 1)[0]
    assert '#ifdef DesktopManifestSHA256' in native_mode
    assert "ExpandFileName(NativeStage) <> NativeStage" in native_mode
    assert "(not DirExists(NativeStage))" in native_mode
    assert "if (Entry.Name <> '.') and (Entry.Name <> '..') then Exit;" in native_mode
    step = source.split('procedure CurStepChanged', 1)[1]
    assert step.index("if NativeStage <> '' then begin") < step.index('PreparePython;')
    branch = step.split("if NativeStage <> '' then begin", 1)[1].split('end;', 1)[0]
    assert 'Exit;' in branch and 'Exec' not in branch and 'Prepare' not in branch
    cleanup = source.split('procedure DeinitializeSetup;', 1)[1].split('#endif', 1)[0]
    assert 'NativeStage' not in cleanup
    assert source.count('DelTree(') == 1  # Only the original Inno-owned included host.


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
    assert template.count('ExtractArchive(') == 3  # Two online layers, or the included complete ZIP.
    assert "if Channel <> ''" in template
    assert 'windows_bootstrap_native' not in template
    assert '{tmp}\\amplifier-setup-result.json' in template
    assert 'SetupIconFile=amplifier-windows.ico' in template
    assert (output / 'amplifier-windows.ico').read_bytes() == shared.branding('amplifier-windows.ico').read_bytes()
    assert (output / 'notices/Amplifier-branding-LICENSE.txt').read_bytes() == shared.branding('LICENSE').read_bytes()
    # Only Inno's own extracted native source is expanded. The backend reader
    # still receives the exact manifest selection and owns path validation.
    native = template.split('function SetupSourcePath(Relative: String): String;', 1)[1].split('\nend;', 1)[0]
    assert "GetLongPathNameW(ExpandConstant('{tmp}\\') + Relative, Result, Length(Result))" in native
    assert 'SetLength(Result, 32768);' in native
    assert '(Size = 0) or (Size >= Cardinal(Length(Result)))' in native
    assert native.index('RaiseException(') < native.index('SetLength(Result, Size);')
    assert "external 'GetLongPathNameW@kernel32.dll stdcall';" in template
    assert ' --windows-desktop "\' + SetupSourcePath(\'native\') + \'' in template
    assert ' --windows-desktop-sha256 {#DesktopManifestSHA256}' in template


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


@pytest.fixture
def complete_windows(tmp_path, request):
    from scripts.package_consumer_archive import seal
    from tests.test_windows_packaged_host import payload
    target = getattr(request, 'param', 'windows-x86_64')
    _, _, original, _ = native_originals(tmp_path, target)
    client = tmp_path / 'selected-client'; client.mkdir()
    with zipfile.ZipFile(original / 'client.zip') as package:
        (client / 'Amplifier.exe').write_bytes(package.read('Amplifier.exe'))
    prerequisite_manifest = original / 'webview2-manifest.json'
    prerequisite = json.loads(prerequisite_manifest.read_bytes())
    prerequisite.update(product='microsoft-edge-webview2-standalone', target=target,
                        url=inno.WEBVIEW_OFFLINE_URLS[target])
    prerequisite_manifest.write_text(json.dumps(prerequisite))
    archive = tmp_path / 'complete-bootstrap.pyz'
    bootstrap = shared.build(archive, version='2.0.0', source='c' * 40)
    host = tmp_path / 'selected-host'
    delivery = payload(host, '2.0.0', 'd' * 40, target=target)
    selected = seal(host, tmp_path / 'host-original', expected_sha256=delivery['manifestSha256'], target=target)
    return dict(archive=archive, archive_sha256=bootstrap['sha256'], target=target,
                output=tmp_path / 'inno-complete', client=client,
                client_manifest=original / 'client-manifest.json',
                prerequisite=original / 'MicrosoftEdgeWebview2Setup.exe', prerequisite_manifest=prerequisite_manifest,
                host_archive=Path(selected['archive']), host_archive_sha256=selected['sha256'],
                host_manifest_sha256=selected['manifestSha256'])


@pytest.mark.parametrize('complete_windows', ['windows-x86_64', 'windows-aarch64'], indirect=True)
def test_complete_inno_retains_exact_host_native_and_offline_prerequisite(complete_windows, monkeypatch):
    from amplifier_web import consumer_bundles
    monkeypatch.setattr(consumer_bundles, "_stage_directory",
        lambda *args: pytest.fail("Container verification must not unpack another host"))
    args = complete_windows
    originals = {key: args[key].read_bytes() for key in ('archive', 'host_archive', 'prerequisite')}
    monkeypatch.setattr(inno.subprocess, 'run', lambda *a, **k: pytest.fail('Composition must not execute software'))
    result = inno.compose(**args)
    assert result['kind'] == 'windows-inno-complete-installer'
    assert result['host'] == {'source': 'd' * 40, 'version': '2.0.0', 'target': args['target'],
        'sha256': args['host_archive_sha256'], 'manifestSha256': args['host_manifest_sha256']}
    assert result['desktop']['source'] == 'b' * 40 and result['desktop']['target'] == args['target']
    assert result['webview2']['target'] == args['target']
    assert result['webview2']['product'] == 'microsoft-edge-webview2-standalone'
    assert result['compiled'] is result['signed'] is result['nativeInstallQualified'] is False
    assert 'pythonArchiveSha256' not in result
    for key, name in [('archive', 'bootstrap.pyz'), ('host_archive', 'host.zip'), ('prerequisite', 'MicrosoftEdgeWebview2Setup.exe')]:
        assert args[key].read_bytes() == (args['output'] / name).read_bytes() == originals[key]
    assert not list(args['output'].glob('.verified-host-*'))
    definitions = (args['output'] / 'selection.iss').read_text()
    assert args['host_archive_sha256'] in definitions and args['host_manifest_sha256'] in definitions
    assert all(name not in definitions for name in ('PythonURL', 'PythonSize', 'PythonSHA256'))


@pytest.mark.parametrize('change', ['missing-hash', 'archive', 'manifest', 'target', 'old-reader',
                                  'missing-native', 'online-runtime', 'runtime-target', 'runtime-url',
                                  'runtime-signature', 'runtime-bytes', 'runtime-hardlink'])
def test_complete_inno_rejects_unbound_inputs_before_compilation(complete_windows, monkeypatch, change):
    args = complete_windows
    if change == 'missing-hash': args['host_manifest_sha256'] = None
    elif change == 'archive': args['host_archive'].write_bytes(b'changed')
    elif change == 'manifest': args['host_manifest_sha256'] = '0' * 64
    elif change == 'target': args['target'] = 'windows-aarch64'
    elif change == 'old-reader':
        archive, selected = fixture_bootstrap(args['output'].parent / 'older')
        args.update(archive=archive, archive_sha256=selected['sha256'])
    elif change == 'missing-native': args['client'] = None
    elif change == 'runtime-bytes': args['prerequisite'].write_bytes(b'changed')
    elif change == 'runtime-hardlink': args['prerequisite'].with_name('second.exe').hardlink_to(args['prerequisite'])
    else:
        value = json.loads(args['prerequisite_manifest'].read_bytes())
        if change == 'online-runtime': value.update(product='microsoft-edge-webview2-bootstrapper', url='https://go.microsoft.com/fwlink/p/?LinkId=2124703')
        elif change == 'runtime-target': value['target'] = 'windows-aarch64'
        elif change == 'runtime-url': value['url'] = inno.WEBVIEW_OFFLINE_URLS['windows-aarch64']
        elif change == 'runtime-signature': value['signature'] = 'UnknownError'
        args['prerequisite_manifest'].write_text(json.dumps(value))
    monkeypatch.setattr(inno.subprocess, 'run', lambda *a, **k: pytest.fail('Unbound media must not reach the compiler'))
    with pytest.raises(ValueError):
        inno.compose(**args, compiler='must-not-run.exe')
    assert not list(args['output'].glob('.verified-host-*'))


def native_probe_originals(tmp_path, target='windows-aarch64'):
    selection, _, client, github = native_originals(tmp_path, target)
    manifest = client / 'client-manifest.json'
    value = json.loads(manifest.read_bytes())
    value['version'] = '0.1.0-preview.5'
    manifest.write_text(json.dumps(value))
    tree = tmp_path / 'expected-client'
    with zipfile.ZipFile(client / 'client.zip') as archive:
        archive.extractall(tree)
    expected = tmp_path / 'expected-desktop'; expected.mkdir()
    desktop, _ = inno._desktop(tree, manifest, client / 'MicrosoftEdgeWebview2Setup.exe',
        client / 'webview2-manifest.json', expected, target)
    chosen = {**selection['client'], 'transportSha256': 'f' * 64}
    probe = {'target': target, 'client': chosen, 'desktop': desktop}
    github.metadata[12]['digest'] = 'sha256:' + chosen['transportSha256']
    # A diagnostic has no reason to read, download or validate the bootstrap.
    del github.metadata[11]
    return probe, client, github


@pytest.mark.parametrize('target', ['windows-x86_64', 'windows-aarch64'])
def test_native_path_probe_acquires_only_exact_client_original(tmp_path, target):
    fixture = inno_fixture()
    selection, original, github = native_probe_originals(tmp_path, target)
    manifest_before = (original / 'client-manifest.json').read_bytes()
    actual_target, bootstrap, desktop, arguments, origins = fixture.native_inputs(
        json.dumps(selection), tmp_path / 'acquired', github=github, source_path_only=True)
    assert actual_target == target and bootstrap is None
    assert desktop == selection['desktop']
    assert set(origins) == {'client'}
    assert origins['client']['transportSha256'] == selection['client']['transportSha256']
    assert origins['client']['checkoutSource'] == selection['desktop']['source']
    assert len(github.downloads) == 1
    repository, chosen, workflows, name = github.downloads[0]
    assert repository == 'bkrabach/amplifier-client-windows'
    assert chosen['artifactId'] == 12 and workflows == ['build.yml']
    assert name == 'original-native-client'
    assert arguments['client_manifest'].read_bytes() == manifest_before
    assert (arguments['client'] / 'Amplifier.exe').read_bytes() == b'MZ original native client'
    assert (original / 'client-manifest.json').read_bytes() == manifest_before
    assert not (tmp_path / 'acquired' / 'bootstrap').exists()


@pytest.mark.parametrize('changed', ['missing', 'wrong', 'non-sha256', 'nontext'])
def test_native_path_probe_refuses_unbound_remote_transport_before_download(tmp_path, changed):
    fixture = inno_fixture()
    selection, _, github = native_probe_originals(tmp_path)
    if changed == 'missing':
        github.metadata[12].pop('digest')
    else:
        github.metadata[12]['digest'] = {
            'wrong': 'sha256:' + 'e' * 64,
            'non-sha256': 'sha512:' + 'f' * 64,
            'nontext': {'sha256': 'f' * 64},
        }[changed]
    with pytest.raises(ValueError):
        fixture.native_inputs(json.dumps(selection), tmp_path / 'acquired',
                              github=github, source_path_only=True)
    assert not github.downloads and not (tmp_path / 'acquired').exists()


@pytest.mark.parametrize('changed', ['missing', 'wrong'])
def test_native_path_probe_binds_downloaded_transport_independently(tmp_path, monkeypatch, changed):
    fixture = inno_fixture()
    selection, _, github = native_probe_originals(tmp_path)
    acquire = github.artifact
    def changed_download(*args, **kwargs):
        receipt = acquire(*args, **kwargs)
        if changed == 'missing':
            receipt.pop('transportSha256')
        else:
            receipt['transportSha256'] = 'e' * 64
        return receipt
    monkeypatch.setattr(github, 'artifact', changed_download)
    with pytest.raises(ValueError):
        fixture.native_inputs(json.dumps(selection), tmp_path / 'acquired',
                              github=github, source_path_only=True)
    assert len(github.downloads) == 1
    assert not (tmp_path / 'acquired' / 'native-client').exists()


@pytest.mark.parametrize('changed', [
    'bootstrap', 'extra', 'missing-desktop', 'missing-transport', 'invalid-transport',
    'desktop-extra', 'desktop-missing', 'desktop-target', 'desktop-entrypoint',
    'desktop-source', 'desktop-version', 'desktop-checksum',
])
def test_native_path_probe_requires_closed_selected_input_shape(tmp_path, changed):
    fixture = inno_fixture()
    selection, _, github = native_probe_originals(tmp_path)
    if changed == 'bootstrap':
        selection['bootstrap'] = {'runId': '101', 'attempt': 1, 'source': 'a' * 40, 'artifactId': 11}
    elif changed == 'extra':
        selection['credential'] = 'private-not-an-input'
    elif changed == 'missing-desktop':
        selection.pop('desktop')
    elif changed == 'missing-transport':
        selection['client'].pop('transportSha256')
    elif changed == 'invalid-transport':
        selection['client']['transportSha256'] = 'not-a-digest'
    else:
        desktop = selection['desktop']
        if changed == 'desktop-extra': desktop['file'] = 'private-not-an-input'
        elif changed == 'desktop-missing': desktop.pop('entrypoint')
        elif changed == 'desktop-target': desktop['target'] = 'windows-x86_64'
        elif changed == 'desktop-entrypoint': desktop['entrypoint'] = 'Other.exe'
        elif changed == 'desktop-source': desktop['source'] = 'not-a-source'
        elif changed == 'desktop-version': desktop['version'] = 'not-a-version'
        elif changed == 'desktop-checksum': desktop['manifestSha256'] = 'not-a-digest'
    with pytest.raises(ValueError):
        fixture.native_inputs(json.dumps(selection), tmp_path / 'acquired',
                              github=github, source_path_only=True)
    assert not github.downloads


@pytest.mark.parametrize('value,reasons', [
    (None, ['nontext']),
    ('', ['empty']),
    ('C:\\Users\\Native Person\\client-manifest.json', []),
    ('C:/Users/Native Person/client-manifest.json', []),
    ('C:\\Users\\RUNNER~1\\native', ['alias-marker']),
    ('C:\\stage\\..\\native', ['dot', 'trailing']),
    ('C:\\stage\\file. ', ['trailing']),
    ('C:\\stage\\CON.txt', ['reserved']),
    ('C:\\stage\\file:stream', ['forbidden']),
    ('C:\\stage\\line\nname', ['control']),
    ('C:\\stage\\' + '😀' * 128, ['too-long']),
    ('C:\\stage\\CON~1. \\bad*name\n', ['alias-marker', 'control', 'forbidden', 'trailing']),
])
def test_native_path_probe_reports_closed_spelling_facts_without_path_text(value, reasons):
    assert inno_fixture().path_reasons(value) == reasons


def test_native_path_probe_identity_observes_actual_objects_not_just_spelling(tmp_path):
    fixture = inno_fixture()
    first = tmp_path / 'first'; first.mkdir()
    other = tmp_path / 'other'; other.mkdir()
    assert fixture.directory_identity(first, first) is True
    assert fixture.directory_identity(first, other) is False
    linked = tmp_path / 'linked'; linked.symlink_to(first, target_is_directory=True)
    for path in (linked, linked / 'child'):
        if path.name == 'child': (first / 'child').mkdir()
        with pytest.raises(ValueError):
            fixture.directory_identity(path, first)
    ordinary_file = first / 'file'; ordinary_file.write_bytes(b'not a directory')
    with pytest.raises(ValueError):
        fixture.directory_identity(ordinary_file, first)
    assert linked.is_symlink() and ordinary_file.read_bytes() == b'not a directory'


@pytest.mark.parametrize('returned', ['valid', 0, 32768, 32769])
def test_long_path_winapi_refuses_failed_or_truncated_results(tmp_path, monkeypatch, returned):
    fixture = inno_fixture()
    calls = []
    selected = tmp_path / 'long-native-name'
    def get_long(value, buffer, capacity):
        calls.append((value, capacity))
        buffer.value = str(selected)
        return len(buffer.value) if returned == 'valid' else returned
    monkeypatch.setattr(fixture.ctypes, 'WinDLL', lambda *a, **k: SimpleNamespace(
        GetLongPathNameW=get_long), raising=False)
    monkeypatch.setattr(fixture.ctypes, 'get_last_error', lambda: 3, raising=False)
    monkeypatch.setattr(fixture.ctypes, 'WinError', lambda code: OSError(code, 'path unavailable'), raising=False)
    short = tmp_path / 'NATIVE~1'
    if returned == 'valid':
        assert fixture.win32_path('GetLongPathNameW', short) == selected
    else:
        with pytest.raises(OSError if returned == 0 else ValueError):
            fixture.win32_path('GetLongPathNameW', short)
    assert calls == [(str(short), 32768)]


def test_native_path_case_keeps_refusal_location_but_never_private_exception_text(tmp_path):
    fixture = inno_fixture()
    from amplifier_web.windows_files import _component
    private = Path(r'C:\Users\private-person\RUNNER~1')
    calls = []
    def source_info(path, checksum, target):
        calls.append((path, checksum, target))
        try:
            raise OSError(errno.EACCES, 'secret-value and private account', str(private))
        except OSError:
            _component('RUNNER~1')
    result = fixture.source_case('system-short-path', private, 'f' * 64,
                                 'windows-aarch64', source_info)
    assert calls == [(private, 'f' * 64, 'windows-aarch64')]
    assert result['role'] == 'system-short-path' and result['status'] == 'refused'
    assert result['pathRole'] == 'native-source' and result['lexicalReasons'] == ['alias-marker']
    assert result['error']['errorType'] == 'ValueError'
    assert result['error']['failureLocation'].startswith('amplifier_web.windows_files:_component:')
    assert result['error']['osError'] == 'EACCES'
    encoded = json.dumps(result)
    for forbidden in (str(tmp_path), 'private-person', 'RUNNER~1', 'secret-value', 'private account'):
        assert forbidden not in encoded
    with pytest.raises(ValueError):
        fixture.source_case(str(private), private, 'f' * 64, 'windows-aarch64', source_info)
    assert len(calls) == 1


def source_path_probe_environment(tmp_path, monkeypatch, fixture):
    # Only the hosting/Win32 boundaries are substituted. Artifact validation,
    # canonical _desktop/source_info, file identities and cleanup remain real.
    account_temp = tmp_path / 'account-temp'; account_temp.mkdir()
    runner_temp = tmp_path / 'runner-temp'; runner_temp.mkdir()
    monkeypatch.setattr(fixture, 'sys', SimpleNamespace(platform='win32'))
    monkeypatch.setenv('GITHUB_ACTIONS', 'true')
    monkeypatch.setenv('RUNNER_ENVIRONMENT', 'github-hosted')
    monkeypatch.setenv('TEMP', str(account_temp))
    monkeypatch.setenv('RUNNER_TEMP', str(runner_temp))
    monkeypatch.delenv('CONSUMER_QUALIFICATION_OPENAI_API_KEY', raising=False)
    monkeypatch.setattr(fixture.subprocess, 'check_output', lambda *a, **k: 'c' * 40)
    def no_execution(*args, **kwargs):
        pytest.fail('A source-path observation must not compile, install or run a native app')
    monkeypatch.setattr(fixture, 'build', no_execution)
    monkeypatch.setattr(fixture, 'compose', no_execution)
    monkeypatch.setattr(fixture.subprocess, 'run', no_execution)
    def observed_path(name, value=None):
        if name == 'GetTempPathW': return account_temp
        assert name == 'GetShortPathNameW' and value is not None
        # No alias is available in this portable case; never manufacture one.
        return value
    monkeypatch.setattr(fixture, 'win32_path', observed_path)
    return account_temp, runner_temp


@pytest.mark.parametrize('changed', [None, 'descriptor', 'transport'])
def test_native_path_probe_cleans_and_keeps_unavailable_alias_unqualified(tmp_path, monkeypatch, changed):
    fixture = inno_fixture()
    selection, original, github = native_probe_originals(tmp_path)
    account_temp, runner_temp = source_path_probe_environment(tmp_path, monkeypatch, fixture)
    if changed == 'descriptor':
        selection['desktop']['manifestSha256'] = 'e' * 64
    elif changed == 'transport':
        github.metadata[12]['digest'] = 'sha256:' + 'e' * 64
    original_bytes = {path.name: path.read_bytes() for path in original.iterdir()}
    monkeypatch.setenv('GH_TOKEN', 'private-artifact-token')
    monkeypatch.setenv('GITHUB_TOKEN', 'private-github-token')
    from amplifier_web import windows_consumer_desktop
    reader = windows_consumer_desktop.source_info
    observed = []
    def source_info(*args, **kwargs):
        assert 'GH_TOKEN' not in fixture.os.environ and 'GITHUB_TOKEN' not in fixture.os.environ
        observed.append(args[0])
        return reader(*args, **kwargs)
    monkeypatch.setattr(windows_consumer_desktop, 'source_info', source_info)
    receipt = tmp_path / 'result.json'
    result = fixture.run_source_path_probe(receipt, json.dumps(selection), github=github)
    assert json.loads(receipt.read_bytes()) == result
    assert result['ok'] is False
    assert result['setupExecuted'] is False and result['nativeExecuted'] is False
    assert result['nativeInstallQualified'] is False and result['modelCredentialUsed'] is False
    assert result['innoTemporaryPathObserved'] is False
    assert result['cleanup'] == {'artifactWorkspaceRemoved': True, 'nativeWorkspaceRemoved': True}
    assert not list(account_temp.iterdir()) and not list(runner_temp.iterdir())
    assert 'GH_TOKEN' not in fixture.os.environ and 'GITHUB_TOKEN' not in fixture.os.environ
    assert {path.name: path.read_bytes() for path in original.iterdir()} == original_bytes
    if changed is None:
        assert result['outcome'] == 'alias-unavailable'
        assert result['inventoryUnchanged'] is True and result['selection'] == selection['desktop']
        assert [row['role'] for row in result['cases']] == [
            'canonical-long', 'inherited-temp', 'win32-temp', 'canonical-recheck']
        assert all(row['status'] == 'accepted' for row in result['cases'])
        assert len(observed) == 5
    else:
        assert result['error']['errorType'] == 'ValueError'
        assert not result['cases'] and len(observed) == (1 if changed == 'descriptor' else 0)
    encoded = receipt.read_text()
    for forbidden in (str(tmp_path), 'private-artifact-token', 'private-github-token'):
        assert forbidden not in encoded


@pytest.mark.parametrize('changed', [None, 'identity', 'inventory', 'api-error'])
def test_native_path_probe_requires_long_expansion_identity_and_inventory(tmp_path, monkeypatch, changed):
    fixture = inno_fixture()
    selection, _, github = native_probe_originals(tmp_path)
    account_temp, runner_temp = source_path_probe_environment(tmp_path, monkeypatch, fixture)
    from amplifier_web import windows_consumer_desktop, windows_files
    reader, identity = windows_consumer_desktop.source_info, fixture.directory_identity
    state = {}
    # Portable orchestration only: Windows must supply the genuine alias and
    # actual file IDs in the hosted probe. Real inventory reads remain active.
    def observed_path(name, value=None):
        if name == 'GetTempPathW': return account_temp
        if name == 'GetShortPathNameW':
            state.update(folder=value, alias=value.parent / 'NATIVE~1')
            return state['alias']
        assert name == 'GetLongPathNameW'
        state['expanded'] = value
        if value == state['alias'] and changed == 'api-error':
            raise OSError(errno.EACCES, 'private fixture message')
        assert value in (state['alias'], state['folder'])
        return state['folder']
    def same_directory(first, second):
        if first == state.get('alias'): return True  # Only the Win32 alias boundary is substituted.
        if state.get('expanded') is not None and state['expanded'] == state['alias'] and changed == 'identity': return False
        return identity(first, second)
    def source_info(path, *args):
        if path == state.get('alias'): windows_files._component('NATIVE~1')
        if state.get('expanded') is not None and state['expanded'] == state['alias'] and changed == 'inventory':
            (path / 'Amplifier.exe').write_bytes(b'changed after expansion')
        return reader(path, *args)
    monkeypatch.setattr(fixture, 'win32_path', observed_path)
    monkeypatch.setattr(fixture, 'directory_identity', same_directory)
    monkeypatch.setattr(windows_consumer_desktop, 'source_info', source_info)
    receipt = tmp_path / 'result.json'
    result = fixture.run_source_path_probe(receipt, json.dumps(selection), github=github)
    assert result['deliberateRefusalReproduced'] is True
    assert result['ok'] is (changed is None)
    assert result['cleanup'] == {'artifactWorkspaceRemoved': True, 'nativeWorkspaceRemoved': True}
    assert not list(account_temp.iterdir()) and not list(runner_temp.iterdir())
    assert result['setupExecuted'] is False and result['nativeExecuted'] is False
    expanded = [row for row in result['cases'] if row['role'].startswith('expanded-')]
    if changed is None:
        assert result['longPathExpansionQualified'] is True and result['inventoryUnchanged'] is True
        assert [row['role'] for row in expanded] == ['expanded-canonical', 'expanded-short']
        assert all(row['identityEqual'] and row['reparseAbsent'] and row['status'] == 'accepted'
                   and row['selection'] == selection['desktop'] for row in expanded)
    else:
        assert result.get('longPathExpansionQualified') is not True and 'error' in result
    assert str(tmp_path) not in receipt.read_text() and 'private fixture message' not in receipt.read_text()


@pytest.mark.parametrize('model_key', ['', 'synthetic-private-key'])
def test_native_path_probe_refuses_model_credential_before_acquisition(tmp_path, monkeypatch, model_key):
    fixture = inno_fixture()
    selection, _, github = native_probe_originals(tmp_path)
    source_path_probe_environment(tmp_path, monkeypatch, fixture)
    monkeypatch.setenv('CONSUMER_QUALIFICATION_OPENAI_API_KEY', model_key)
    monkeypatch.setattr(fixture.subprocess, 'check_output',
                        lambda *a, **k: pytest.fail('No subprocess before credential refusal'))
    receipt = tmp_path / 'result.json'
    with pytest.raises(ValueError, match='model credential'):
        fixture.run_source_path_probe(receipt, json.dumps(selection), github=github)
    assert not github.downloads and not receipt.exists()


@pytest.mark.parametrize('boundary', ['platform', 'actions', 'hosted'])
def test_native_path_probe_refuses_nonhosted_execution_before_subprocess(tmp_path, monkeypatch, boundary):
    fixture = inno_fixture()
    source_path_probe_environment(tmp_path, monkeypatch, fixture)
    if boundary == 'platform': monkeypatch.setattr(fixture, 'sys', SimpleNamespace(platform='linux'))
    elif boundary == 'actions': monkeypatch.delenv('GITHUB_ACTIONS')
    else: monkeypatch.setenv('RUNNER_ENVIRONMENT', 'self-hosted')
    monkeypatch.setattr(fixture.subprocess, 'check_output',
                        lambda *a, **k: pytest.fail('No subprocess outside disposable hosted Windows'))
    receipt = tmp_path / 'result.json'
    with pytest.raises(ValueError, match='disposable hosted Windows'):
        fixture.run_source_path_probe(receipt, '{}')
    assert not receipt.exists()


@pytest.mark.parametrize('arguments', [
    ['--native-inputs', '{}', '--compiler', 'must-not-run.exe'],
    ['--native-inputs', '{}', '--output', 'must-not-be-created'],
    [],
])
def test_native_path_probe_cli_cannot_mix_observation_with_composition(tmp_path, arguments):
    fixture = Path(__file__).with_name('fixtures') / 'consumer_inno_compile.py'
    receipt = tmp_path / 'result.json'
    result = subprocess.run([sys.executable, '-I', '-S', '-B', str(fixture),
        '--native-path-probe', '--receipt', str(receipt), *arguments],
        cwd=tmp_path, capture_output=True, text=True, timeout=20)
    assert result.returncode == 2
    assert 'Source-path mode requires only --native-inputs and --receipt.' in result.stderr
    assert not list(tmp_path.iterdir())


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


def test_native_path_workflow_keeps_manual_probe_out_of_build_install_and_secret_lanes():
    path = shared.ROOT / '.github/workflows/windows-private-shell.yml'
    text = path.read_text()
    workflow = yaml.load(text, Loader=yaml.BaseLoader)
    selected = workflow['on']['workflow_dispatch']['inputs']['native_path_probe']
    assert selected['type'] == 'boolean' and selected['default'] == 'false'
    job = workflow['jobs']['online-bootstrap']
    execution = [step for step in job['steps'] if 'GH_TOKEN' in step.get('env', {})]
    assert len(execution) == 1
    step = execution[0]
    assert step['env']['INNO_NATIVE_PATH_PROBE'] == '${{ inputs.native_path_probe }}'
    probe, compiler = step['run'].split('$compiler =', 1)
    assert "if ($env:INNO_NATIVE_PATH_PROBE -eq 'true')" in probe
    assert 'python -I -S -B tests/fixtures/consumer_inno_compile.py --native-path-probe' in probe
    assert '--native-inputs "$env:INNO_NATIVE_INPUTS"' in probe
    assert '--receipt "$env:RUNNER_TEMP/native-source-path-probe.json"' in probe
    assert 'exit 0' in probe and '$LASTEXITCODE -ne 0' in probe
    assert all(option not in probe for option in ('--compiler', '--output', 'ISCC.exe', 'Setup.exe'))
    assert 'ISCC.exe' in compiler  # Ordinary composition remains a separate branch.
    assert '${{ inputs.native_inputs }}' not in step['run']
    assert 'CONSUMER_QUALIFICATION_OPENAI_API_KEY' not in text
    uploads = [step for step in job['steps'] if 'actions/upload-artifact@' in step.get('uses', '')]
    finite = [step for step in uploads if step['with']['name'] == 'native-source-path-probe']
    assert len(finite) == 1
    assert finite[0]['if'] == 'always() && inputs.native_path_probe'
    assert finite[0]['with']['path'] == '${{ runner.temp }}/native-source-path-probe.json'
    assert all('!inputs.native_path_probe' in step['if'] for step in uploads if step not in finite)
    for name, other in workflow['jobs'].items():
        if name != 'online-bootstrap':
            assert '!inputs.native_path_probe' in other['if']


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
