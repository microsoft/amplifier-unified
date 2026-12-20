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


@pytest.mark.parametrize('change', [
    'original', 'diagnostics-only', 'new', 'windows-without-diagnostics', 'missing', 'extra', 'duplicate',
])
def test_bootstrap_accepts_only_complete_original_or_current_inventory(tmp_path, change):
    archive, _ = fixture_bootstrap(tmp_path)
    with zipfile.ZipFile(archive) as package:
        entries = {name: package.read(name) for name in package.namelist()}
    if change == 'original':
        entries.pop('amplifier_web/update_diagnostics.py')
        entries.pop('amplifier_web/windows_files.py')
    elif change == 'diagnostics-only':
        entries.pop('amplifier_web/windows_files.py')
    elif change == 'windows-without-diagnostics':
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
    if change in {'original', 'diagnostics-only', 'new'}:
        assert shared.bootstrap(selected, shared.digest(selected))['version'] == '1.2.3'
        # Retained historical compositions are still supported without rebuilding.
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


def test_real_bootstrap_pyz_is_self_contained_for_all_modules_and_windows_staging(tmp_path):
    archive = tmp_path / 'real.pyz'
    shared.build(archive, version='1.2.3', source='a' * 40)
    stage_target = tmp_path / 'staged-dir'
    probe = (
        "import importlib, json, sys\n"
        "from pathlib import Path\n"
        "from types import SimpleNamespace\n"
        "archive = Path(sys.argv[1]).resolve()\n"
        "stage_target = Path(sys.argv[2])\n"
        "modules = sys.argv[3:]\n"
        "sys.path.insert(0, str(archive))\n"
        "loaded = {}\n"
        "for name in modules:\n"
        "    mod = importlib.import_module(f'amplifier_web.{name}')\n"
        "    mod_path = Path(mod.__file__).resolve()\n"
        "    assert mod_path.is_relative_to(archive), (name, mod.__file__, str(archive))\n"
        "    loaded[name] = str(mod_path)\n"
        "bundles = importlib.import_module('amplifier_web.consumer_bundles')\n"
        "if sys.platform != 'win32':\n"
        "    bundles.sys = SimpleNamespace(platform='win32')\n"
        "bundles._create_stage_dir(stage_target)\n"
        "assert stage_target.is_dir(), f'Expected stage dir: {stage_target}'\n"
        "win_files = sys.modules['amplifier_web.windows_files']\n"
        "assert Path(win_files.__file__).resolve().is_relative_to(archive)\n"
        "print(json.dumps({'modules': sorted(loaded), 'staged': stage_target.is_dir()}))\n"
    )
    result = subprocess.run(
        [sys.executable, '-I', '-S', '-B', '-c', probe, str(archive), str(stage_target), *shared.MODULES],
        cwd=tmp_path, capture_output=True, text=True, timeout=20,
    )
    assert result.returncode == 0, result.stderr
    payload = json.loads(result.stdout)
    assert payload == {'modules': sorted(shared.MODULES), 'staged': True}


def test_bootstrap_modules_import_closure_is_self_contained():
    import ast
    # Exact (module, enclosing_scope) -> {sibling_modules} exemptions for lazy
    # imports inside non-bootstrap code paths that bootstrap.pyz never calls.
    unreached_lazy_siblings = {
        ('consumer_composition', 'compose_runtime'): {'consumer_runtime'},
        ('update_diagnostics', 'sanitized_application_extras'): {'app_updates'},
        ('update_diagnostics', 'probe_failure'): {'reset'},
        ('update_diagnostics', 'UpdateDiagnostics.__init__'): {'update_health'},
        ('update_diagnostics', 'UpdateDiagnostics.retain_selected_activation'): {'updates'},
        ('update_diagnostics', 'UpdateDiagnostics.begin'): {'update_health'},
        ('update_diagnostics', 'UpdateDiagnostics.run'): {'update_command_details'},
        ('windows_files', 'PinnedDirectory.open_payload'): {'windows_read_files'},
    }
    packaged = set(shared.MODULES)
    allowed_external = sys.stdlib_module_names | {'msvcrt', 'winreg', 'certifi'}
    used_exemptions = set()

    def walk(module_name, node, scope):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            scope = (*scope, node.name)
        elif isinstance(node, ast.Import):
            for alias in node.names:
                top = alias.name.split('.', 1)[0]
                assert top in allowed_external, f'{module_name}.py:{node.lineno} imports non-stdlib module {alias.name!r}'
        elif isinstance(node, ast.ImportFrom):
            if node.level > 0:
                targets = [node.module.split('.', 1)[0]] if node.module else [a.name for a in node.names]
                scope_name = '.'.join(scope)
                exempt = unreached_lazy_siblings.get((module_name, scope_name), set())
                for target in targets:
                    if target in packaged:
                        continue
                    if target in exempt:
                        used_exemptions.add((module_name, scope_name, target))
                        continue
                    raise AssertionError(
                        f'{module_name}.py:{node.lineno} ({scope_name or "<module>"}) imports unpackaged sibling '
                        f'amplifier_web.{target!r}; add it to package_consumer_bootstrap.MODULES if reachable from bootstrap.pyz'
                    )
            else:
                top = (node.module or '').split('.', 1)[0]
                assert top in allowed_external, f'{module_name}.py:{node.lineno} imports non-stdlib module {node.module!r}'
        for child in ast.iter_child_nodes(node):
            walk(module_name, child, scope)

    for name in shared.MODULES:
        source = (shared.ROOT / f'amplifier_web/{name}.py').read_text(encoding='utf-8')
        tree = ast.parse(source, filename=f'amplifier_web/{name}.py')
        walk(name, tree, ())

    expected_exemptions = {
        (mod, scope, target)
        for (mod, scope), targets in unreached_lazy_siblings.items()
        for target in targets
    }
    assert used_exemptions == expected_exemptions, (
        f'Stale unreached_lazy_siblings entries: {sorted(expected_exemptions - used_exemptions)}'
    )


@pytest.mark.parametrize('with_result_file', [True, False])
def test_real_bootstrap_emits_failure_line_for_unexpected_import_error(tmp_path, monkeypatch, capsys, with_result_file):
    from amplifier_web import consumer_online
    sentinel = 'secret_sentinel_missing_module_xyz'

    def boom(args):
        args._phase = 'prepare'
        raise ModuleNotFoundError(f"No module named '{sentinel}'")

    monkeypatch.setattr(consumer_online, 'install', boom)
    argv = ['--yes', '--json']
    result_file = tmp_path / 'result.json'
    if with_result_file:
        argv += ['--result-file', str(result_file)]
    assert consumer_online.main(argv) == 1
    captured = capsys.readouterr()
    assert captured.err.startswith('AmplifierSetupFailure|prepare|ModuleNotFoundError|-|')
    assert captured.err.count('\n') == 1
    assert sentinel not in captured.err
    assert sentinel not in captured.out
    payload = json.loads(captured.out)
    assert payload['ok'] is False and payload['failurePhase'] == 'prepare'
    assert payload['errorType'] == 'ModuleNotFoundError'
    assert 'unexpected error' in payload['message'].lower()
    if with_result_file:
        assert json.loads(result_file.read_bytes()) == payload
        assert sentinel not in result_file.read_text(encoding='utf-8')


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
    assert ('if FailureLine(Output.StdErr[Index]) then begin\n'
            '            Failure := Output.StdErr[Index];\n'
            '            Log(Failure);\n'
            '            Break;') in step
    assert step.count('Log(') == 2 and 'Output.StdOut' not in step
    assert 'SuppressibleMsgBox(FailureMessage(Failure), mbError, MB_OK, IDOK);' in step
    message_fn = source.split('function FailureMessage(Line: String): String;', 1)[1].split('function GetCustomSetupExitCode', 1)[0]
    assert "Result := 'Amplifier setup did not finish. For help, share the Setup log.';" in message_fn
    assert "if (Line = '') or (not FailureLine(Line)) then Exit;" in message_fn
    assert "if ErrorType = 'Refused' then" in message_fn
    assert "(ErrorType = 'PermissionError') or (OSCode = 'EACCES') or (OSCode = 'EPERM')" in message_fn
    assert "else if ErrorType = 'TimeoutError' then" in message_fn
    assert "(Phase = 'resolve') or (ErrorType = 'URLError') or (ErrorType = 'ConnectionError')" in message_fn
    # FailureMessage must only emit fixed static strings, never interpolate Line or stderr.
    assert 'Output.StdErr' not in message_fn and '+ Line' not in message_fn and '+ ErrorType' not in message_fn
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
    ['--native-inputs', '{}', '--complete-host', 'must-not-be-read.json'],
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


def complete_native_originals(tmp_path, target='windows-x86_64'):
    selection, _, client, github = native_originals(tmp_path, target)
    selection.pop('bootstrap')
    selection['client']['transportSha256'] = 'f' * 64
    github.metadata[12]['digest'] = 'sha256:' + 'f' * 64
    runtime = client / 'MicrosoftEdgeWebview2Setup.exe'
    architecture = 'X64' if target == 'windows-x86_64' else 'ARM64'
    selection['webview2'] = {
        'downloadUrl': 'https://msedge.sf.dl.delivery.mp.microsoft.com/filestreamingservice/files/'
                       f'c9f98371-ad68-4ab8-b2d1-35c992a924bd/MicrosoftEdgeWebView2RuntimeInstaller{architecture}.exe',
        'sha256': shared.digest(runtime), 'bytes': runtime.stat().st_size}
    return selection, runtime.read_bytes(), github


def offline_webview_boundaries(monkeypatch, fixture, selected, raw, *, signature='Valid',
                               publisher='CN=Microsoft Corporation, O=Microsoft Corporation, C=US', redirect=False):
    from io import BytesIO
    calls = []
    monkeypatch.setenv('WINDIR', str(Path('/inbox-windows')))
    monkeypatch.setenv('PsModulePath', 'inherited-powershell-seven-modules')
    def download(url, *, timeout):
        assert url == selected['downloadUrl'] and timeout == 60
        calls.append('download')
        response = BytesIO(raw)
        response.geturl = lambda: url + '?changed' if redirect else url
        return response
    def verify(command, **kwargs):
        assert command[:4] == [str(Path('/inbox-windows/System32/WindowsPowerShell/v1.0/powershell.exe')),
                               '-NoProfile', '-NonInteractive', '-Command']
        assert 'Get-AuthenticodeSignature -LiteralPath $env:AMPLIFIER_WEBVIEW_INPUT' in command[4]
        assert kwargs['timeout'] == 60
        assert not {'GH_TOKEN', 'GITHUB_TOKEN', 'PSMODULEPATH'} & {key.upper() for key in kwargs['env']}
        assert Path(kwargs['env']['AMPLIFIER_WEBVIEW_INPUT']).read_bytes() == raw
        calls.append('signature')
        return SimpleNamespace(returncode=0, stderr='', stdout=json.dumps({'signature': signature, 'publisher': publisher}))
    monkeypatch.setattr(fixture, 'urlopen', download)
    monkeypatch.setattr(fixture.subprocess, 'run', verify)
    return calls


@pytest.mark.parametrize('target', ['windows-x86_64', 'windows-aarch64'])
def test_complete_native_acquisition_uses_one_original_and_verified_standalone_runtime(tmp_path, monkeypatch, target):
    fixture = inno_fixture()
    selection, raw, github = complete_native_originals(tmp_path, target)
    monkeypatch.setenv('GH_TOKEN', 'private-original-read-token')
    calls = offline_webview_boundaries(monkeypatch, fixture, selection['webview2'], raw)
    actual, archive, bootstrap, arguments, origins = fixture.native_inputs(
        json.dumps(selection), tmp_path / 'acquired', github=github, complete=True)
    assert (actual, archive, bootstrap) == (target, None, None)
    assert len(github.downloads) == 1
    assert github.downloads[0][0] == 'bkrabach/amplifier-client-windows'
    assert calls == ['download', 'signature']
    assert origins['client']['transportSha256'] == selection['client']['transportSha256']
    runtime = json.loads(arguments['prerequisite_manifest'].read_bytes())
    assert runtime['product'] == 'microsoft-edge-webview2-standalone'
    assert runtime['target'] == target and runtime['url'] == inno.WEBVIEW_OFFLINE_URLS[target]
    assert runtime['sha256'] == selection['webview2']['sha256']
    assert origins['webview2'] == {**runtime, 'downloadUrl': selection['webview2']['downloadUrl']}
    assert arguments['prerequisite'].read_bytes() == raw


@pytest.mark.parametrize('failure', ['command', 'timeout', 'invalid-output', 'private-error'])
def test_webview_signature_retains_only_finite_facts_without_private_output(tmp_path, monkeypatch, failure):
    fixture = inno_fixture()
    monkeypatch.setenv('WINDIR', str(tmp_path / 'Windows'))
    def execute(command, **kwargs):
        if failure == 'timeout':
            raise subprocess.TimeoutExpired(command, 60, output='private output', stderr='private error')
        detail = {'errorId': 'ModuleNotFound,Microsoft.PowerShell.Commands.GetAuthenticodeSignatureCommand',
                  'category': 'ObjectNotFound', 'exceptionType': 'System.Management.Automation.CommandNotFoundException',
                  'hresult': -2146233087, 'message': 'private output'}
        if failure == 'private-error':
            detail.update(errorId='private output /some/path', category='private output',
                          exceptionType='private output', hresult='private output')
        return SimpleNamespace(returncode=1, stderr='private error',
            stdout='private output' if failure == 'invalid-output' else json.dumps(detail))
    monkeypatch.setattr(fixture.subprocess, 'run', execute)
    with pytest.raises(fixture.WebviewSignatureError) as raised:
        fixture.webview_signature(tmp_path / 'selected.exe')
    facts = raised.value.facts
    assert facts['stage'] == 'webview2-signature' and facts['timeoutSeconds'] == 60
    assert facts['outcome'] == {'timeout': 'timeout', 'invalid-output': 'invalid-output'}.get(failure, 'command-failed')
    if failure == 'command':
        assert facts['returnCode'] == 1 and facts['category'] == 'ObjectNotFound'
        assert facts['hresult'] == -2146233087 and facts['stderrBytes'] == len('private error')
    elif failure == 'private-error':
        assert not {'errorId', 'category', 'exceptionType', 'hresult'} & facts.keys()
    assert 'private output' not in json.dumps(facts) and 'private error' not in json.dumps(facts)
    assert 'private' not in str(raised.value)


def test_complete_signature_failure_survives_temporary_cleanup_in_result(tmp_path, monkeypatch):
    fixture = inno_fixture()
    monkeypatch.setattr(fixture, 'sys', SimpleNamespace(platform='win32'))
    monkeypatch.setenv('GITHUB_ACTIONS', 'true')
    monkeypatch.setenv('RUNNER_ENVIRONMENT', 'github-hosted')
    monkeypatch.setenv('RUNNER_TEMP', str(tmp_path))
    monkeypatch.setattr(fixture.subprocess, 'check_output', lambda *a, **k: 'c' * 40)
    compiler = tmp_path / 'iscc.exe'; compiler.write_bytes(b'MZ compiler')
    host = {'source': 'd' * 40, 'version': '2.0.0', 'target': 'windows-x86_64',
            'sha256': 'e' * 64, 'manifestSha256': 'f' * 64}
    candidate = tmp_path / 'candidate.json'; candidate.write_text(json.dumps(host))
    monkeypatch.setattr(fixture, 'complete_host_inputs', lambda path: ({}, host))
    facts = {'stage': 'webview2-signature', 'outcome': 'command-failed', 'returnCode': 1}
    def fail(*a, **kw):
        raise fixture.WebviewSignatureError(facts)
    monkeypatch.setattr(fixture, 'native_inputs', fail)
    monkeypatch.setattr(fixture, 'compose', lambda **kw: pytest.fail('No compile after signature refusal'))
    receipt, output = tmp_path / 'result.json', tmp_path / 'output'
    with pytest.raises(fixture.WebviewSignatureError):
        fixture.run(compiler, receipt, output, native='selected', complete_host=candidate)
    result = json.loads(receipt.read_bytes())
    assert result['ok'] is False and result['failure'] == facts
    assert result['compiled'] == [] and result['setupExecuted'] is False
    assert result['hostCandidate']['host'] == host
    assert not output.exists() and not list(tmp_path.glob('amplifier-inno-*'))


@pytest.mark.parametrize('changed', ['missing-transport', 'metadata-transport', 'download-transport',
                                    'webview-url', 'webview-target', 'webview-size'])
def test_complete_native_acquisition_refuses_unbound_inputs(tmp_path, monkeypatch, changed):
    fixture = inno_fixture()
    selection, _, github = complete_native_originals(tmp_path)
    if changed == 'missing-transport': selection['client'].pop('transportSha256')
    elif changed == 'metadata-transport': github.metadata[12]['digest'] = 'sha256:' + 'e' * 64
    elif changed == 'download-transport':
        selection['client']['transportSha256'] = 'e' * 64
        github.metadata[12]['digest'] = 'sha256:' + 'e' * 64
    elif changed == 'webview-url': selection['webview2']['downloadUrl'] = 'https://example.com/untrusted.exe'
    elif changed == 'webview-target':
        selection['webview2']['downloadUrl'] = selection['webview2']['downloadUrl'].replace('X64', 'ARM64')
    else: selection['webview2']['bytes'] = True
    monkeypatch.setattr(fixture, 'offline_webview', lambda *a: pytest.fail('No prerequisite after original refusal'))
    with pytest.raises(ValueError):
        fixture.native_inputs(json.dumps(selection), tmp_path / 'acquired', github=github, complete=True)
    assert len(github.downloads) == (1 if changed == 'download-transport' else 0)


@pytest.mark.parametrize('changed', ['hash', 'short', 'oversize', 'redirect', 'signature', 'publisher'])
def test_complete_webview_refuses_bytes_or_signer_before_composition(tmp_path, monkeypatch, changed):
    fixture = inno_fixture()
    selection, raw, _ = complete_native_originals(tmp_path)
    if changed == 'hash': selection['webview2']['sha256'] = '0' * 64
    elif changed == 'short': raw = raw[:-1]
    elif changed == 'oversize': raw += b'changed'
    work = tmp_path / 'offline'; work.mkdir()
    calls = offline_webview_boundaries(monkeypatch, fixture, selection['webview2'], raw,
        signature='UnknownError' if changed == 'signature' else 'Valid',
        publisher='O=Other Corporation' if changed == 'publisher' else 'O=Microsoft Corporation',
        redirect=changed == 'redirect')
    with pytest.raises(ValueError):
        fixture.offline_webview(selection['webview2'], work, selection['target'])
    assert calls == (['download', 'signature'] if changed in {'signature', 'publisher'} else ['download'])
    assert not (work / 'webview2-standalone.json').exists()


@pytest.mark.parametrize('changed', [None, 'host-bytes', 'host-manifest', 'host-target'])
def test_complete_inno_job_composes_same_job_host_and_retains_bound_original(complete_windows, tmp_path, monkeypatch, changed):
    fixture = inno_fixture()
    args = complete_windows
    selected, raw, github = complete_native_originals(tmp_path / 'originals')
    calls = offline_webview_boundaries(monkeypatch, fixture, selected['webview2'], raw)
    acquire = fixture.native_inputs
    monkeypatch.setattr(fixture, 'native_inputs', lambda text, work, **kw: acquire(text, work, github=github, **kw))
    monkeypatch.setattr(fixture, 'sys', SimpleNamespace(platform='win32'))
    monkeypatch.setenv('GITHUB_ACTIONS', 'true')
    monkeypatch.setenv('RUNNER_ENVIRONMENT', 'github-hosted')
    monkeypatch.setenv('RUNNER_TEMP', str(tmp_path))
    monkeypatch.setenv('GH_TOKEN', 'original-reader-token')
    monkeypatch.setattr(fixture.subprocess, 'check_output', lambda *a, **k: 'c' * 40)
    compiler = tmp_path / 'iscc.exe'; compiler.write_bytes(b'MZ compiler')
    candidate = {'archive': str(args['host_archive']), 'sha256': args['host_archive_sha256'],
                 'manifestSha256': args['host_manifest_sha256'], 'version': '2.0.0',
                 'source': 'd' * 40, 'target': args['target']}
    if changed == 'host-bytes': args['host_archive'].write_bytes(b'changed original')
    elif changed == 'host-manifest': candidate['manifestSha256'] = '0' * 64
    elif changed == 'host-target': candidate['target'] = 'windows-aarch64'
    host_receipt = tmp_path / 'candidate.json'; host_receipt.write_text(json.dumps(candidate))
    original_bytes = args['host_archive'].read_bytes()
    def compile(**kwargs):
        # The whole archive and native inventory pass the real composer. Only
        # native compiler execution is substituted on this portable host.
        result = inno.compose(**{**kwargs, 'compiler': None})
        assert 'GH_TOKEN' not in fixture.os.environ
        assert kwargs['host_archive'] == args['host_archive']
        calls.append('compiler')
        exe = Path(kwargs['output']) / f"AmplifierSetup-{result['version']}-{result['target']}.exe"
        exe.write_bytes(b'MZ original complete installer')
        return {**result, 'compiled': True, 'file': str(exe), 'sha256': shared.digest(exe)}
    monkeypatch.setattr(fixture, 'compose', compile)
    receipt, output = tmp_path / 'complete-result.json', tmp_path / 'retained-complete'
    if changed:
        with pytest.raises(ValueError):
            fixture.run(compiler, receipt, output, native=json.dumps(selected), complete_host=host_receipt)
        assert 'compiler' not in calls and not output.exists()
        assert json.loads(receipt.read_bytes())['ok'] is False
    else:
        result = fixture.run(compiler, receipt, output, native=json.dumps(selected), complete_host=host_receipt)
        assert result['ok'] and calls == ['download', 'signature', 'compiler']
        assert len(github.downloads) == 1 and len(result['compiled']) == 1
        compiled = json.loads((output / 'windows-x86_64-receipt.json').read_bytes())
        expected_host = {key: value for key, value in candidate.items() if key != 'archive'}
        assert compiled['kind'] == 'windows-inno-complete-installer' and compiled['host'] == expected_host
        assert compiled['includesApplication'] is True and compiled['nativeInstallQualified'] is False
        assert compiled['source'] == result['source'] == 'c' * 40
        assert compiled['desktop']['source'] == selected['client']['source']
        assert compiled['webview2']['product'] == 'microsoft-edge-webview2-standalone'
        assert result['hostCandidate'] == {'sha256': shared.digest(host_receipt), 'host': expected_host}
        bootstrap = json.loads((output / 'bootstrap-receipt.json').read_bytes())
        assert shared.digest(output / 'amplifier-unified-bootstrap.pyz') == bootstrap['sha256']
        assert bootstrap['source'] == compiled['source'] and bootstrap['version'] == compiled['version']
        assert result['setupExecuted'] is result['nativeInstallQualified'] is False
        assert not list(tmp_path.glob('amplifier-inno-*'))
    assert args['host_archive'].read_bytes() == original_bytes


def test_consumer_host_candidates_retired_legacy_complete_inno_build_path():
    workflow = yaml.load((shared.ROOT / '.github/workflows/consumer-host-candidates.yml').read_text(), Loader=yaml.BaseLoader)
    for event in ('workflow_dispatch', 'workflow_call'):
        assert 'windows_native_inputs' not in workflow['on'][event]['inputs']
    steps = workflow['jobs']['native']['steps']
    names = {step.get('name') for step in steps}
    assert 'Compose the complete Inno installer from the qualified local host' not in names
    assert 'Check the complete installer compiler before preparing its host' not in names
    retained = next(step for step in steps if step.get('name') == 'Retain exact candidate assets and finite producer evidence')
    assert 'complete-installer' not in retained['with']['path']


@pytest.mark.parametrize('changed', ['host', 'kind', 'application', 'native-target', 'online-runtime'])
def test_complete_retention_rejects_receipt_that_loses_input_binding(complete_windows, monkeypatch, changed):
    fixture = inno_fixture()
    args = complete_windows
    compiled = inno.compose(**args)
    executable = args['output'] / 'AmplifierSetup-2.0.0-windows-x86_64.exe'
    executable.write_bytes(b'MZ compiled original')
    compiled.update(compiled=True, file=str(executable), sha256=shared.digest(executable))
    host = dict(compiled['host'])
    if changed == 'host': compiled['host']['source'] = 'e' * 40
    elif changed == 'kind': compiled['kind'] = 'windows-inno-online-bootstrap'
    elif changed == 'application': compiled['includesApplication'] = False
    elif changed == 'native-target': compiled['desktop']['target'] = 'windows-aarch64'
    else: compiled['webview2']['product'] = 'microsoft-edge-webview2-bootstrapper'
    bootstrap = {**shared.bootstrap(args['archive'], args['archive_sha256']), 'sha256': args['archive_sha256']}
    archive = args['output'].parent / 'amplifier-unified-bootstrap.pyz'
    shutil.copyfile(args['archive'], archive)
    output = args['output'].parent / 'must-not-retain'
    with pytest.raises(ValueError):
        fixture.retain_originals(output, archive, bootstrap, compiled, host=host)
    assert not output.exists()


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


def retained_host_original(tmp_path, *, version='2.0.0'):
    """A failed composer with a genuinely sealed, independently qualified host."""
    from scripts.package_consumer_archive import seal
    from tests.test_consumer_native_qualification import input_fixture
    from tests.test_windows_packaged_host import payload
    source, target = 'a' * 40, 'windows-x86_64'
    original = tmp_path / 'original'
    host_tree = tmp_path / 'host'
    payload(host_tree, version, source, target=target)
    manifest = json.loads((host_tree / 'bundle.json').read_bytes())
    _, qualification = input_fixture(original, manifest, work=True)
    sidecar = original / 'archive' / f'amplifier-unified-{version}-{target}.manifest.json'
    (host_tree / 'bundle.json').write_bytes(sidecar.read_bytes())
    sealed = seal(host_tree, tmp_path / 'sealed', expected_sha256=shared.digest(sidecar), target=target)
    archive = original / 'archive' / Path(sealed['archive']).name
    shutil.copyfile(sealed['archive'], archive)
    candidate = {'source': source, 'version': version, 'target': target,
        'archive': r'D:\a\_temp\native-consumer\archive' + '\\' + archive.name,
        'sha256': shared.digest(archive), 'manifestSha256': shared.digest(sidecar),
        'qualification': qualification}
    candidate_path = original / 'candidate.json'
    candidate_path.write_text(json.dumps(candidate))
    chosen = {'runId': '101', 'attempt': 1, 'source': source, 'target': target,
        'version': version, 'jobId': 303, 'artifactId': 404,
        'candidateSha256': shared.digest(candidate_path),
        'archiveSha256': candidate['sha256'], 'manifestSha256': candidate['manifestSha256']}
    repository = 'microsoft/amplifier-unified'
    run = {'id': 101, 'run_attempt': 1, 'head_sha': source, 'event': 'workflow_dispatch',
        'repository': {'full_name': repository}, 'head_repository': {'full_name': repository},
        'path': '.github/workflows/consumer-host-candidates.yml',
        'status': 'completed', 'conclusion': 'failure'}
    names = (
        'Materialize native wheels and seal the complete payload',
        'Confirm Windows runtime coverage excludes unsupported platform tools',
        'Record selected Windows acceptance scope',
        'Check the sealed Windows Work worker without installing a service',
        'Compose the complete Inno installer from the qualified local host',
        'Retain exact candidate assets and finite producer evidence',
    )
    steps = [{'name': name, 'number': index + 1, 'status': 'completed',
              'conclusion': 'failure' if index == 4 else 'success'}
             for index, name in enumerate(names)]
    jobs = {'total_count': 3, 'jobs': [
        {'id': index, 'run_id': 101, 'run_attempt': 1, 'head_sha': source,
         'name': name, 'status': 'completed', 'conclusion': 'success', 'steps': []}
        for index, name in ((301, 'prepare-candidate'), (302, 'freeze-windows'))] + [
        {'id': 303, 'run_id': 101, 'run_attempt': 1, 'head_sha': source,
         'name': 'native (windows-x86_64, windows-2025, x64)', 'status': 'completed',
         'conclusion': 'failure', 'steps': steps}]}
    metadata = {'id': 404, 'name': 'consumer-host-windows-x86_64', 'expired': False,
                'workflow_run': {'id': 101, 'head_sha': source}}
    transport = tmp_path / 'original.transport.zip'
    def repack(*, bind_candidate=False):
        if bind_candidate:
            chosen['candidateSha256'] = shared.digest(candidate_path)
        with zipfile.ZipFile(transport, 'w', compression=zipfile.ZIP_DEFLATED) as zipped:
            for path in sorted(original.rglob('*')):
                if path.is_file():
                    zipped.write(path, path.relative_to(original).as_posix())
        chosen.update(bytes=transport.stat().st_size, transportSha256=shared.digest(transport))
        metadata.update(size_in_bytes=chosen['bytes'], digest='sha256:' + chosen['transportSha256'])
    repack()
    class Github:
        def __init__(self):
            self.reads = []
        def json(self, endpoint):
            self.reads.append(endpoint)
            if '/attempts/' in endpoint:
                return jobs
            if '/actions/artifacts/' in endpoint:
                return metadata
            if '/actions/runs/' in endpoint:
                return run
            pytest.fail('Unexpected remote input: ' + endpoint)
    return SimpleNamespace(chosen=chosen, run=run, jobs=jobs, steps=steps, metadata=metadata,
        original=original, archive=archive, sidecar=sidecar, candidate=candidate,
        candidate_path=candidate_path, transport=transport, repack=repack, github=Github())


def retained_host_download(monkeypatch, fixture, original):
    downloads = []
    def download(command, **kwargs):
        assert command == ['gh', 'api',
            'repos/microsoft/amplifier-unified/actions/artifacts/404/zip']
        assert kwargs.get('check') is True
        kwargs['stdout'].write(original.transport.read_bytes())
        downloads.append(command)
        return SimpleNamespace(returncode=0)
    monkeypatch.setattr(fixture.subprocess, 'run', download)
    return downloads


@pytest.mark.parametrize(('original_conclusion', 'composition'), [('failure', 'failure'),
                                                               ('success', 'success'), ('success', 'skipped')])
@pytest.mark.parametrize('scope', ['success', 'skipped'])
@pytest.mark.parametrize('producer', ['a' * 40, 'b' * 40])
def test_retained_host_reuses_proved_scope_without_reclassifying_original(tmp_path, monkeypatch, original_conclusion, composition, scope, producer):
    fixture = inno_fixture()
    original = retained_host_original(tmp_path)
    original.run['conclusion'] = original.jobs['jobs'][-1]['conclusion'] = original_conclusion
    original.steps[4]['conclusion'] = composition
    original.steps[2]['conclusion'] = scope
    original.chosen['source'] = original.run['head_sha'] = producer
    original.metadata['workflow_run']['head_sha'] = producer
    for job in original.jobs['jobs']:
        job['head_sha'] = producer
    original_candidate = original.candidate_path.read_bytes()
    original_archive = original.archive.read_bytes()
    downloads = retained_host_download(monkeypatch, fixture, original)
    work = tmp_path / 'acquired'; work.mkdir()
    arguments, host, proof = fixture.retained_host_inputs(
        json.dumps(original.chosen), work, github=original.github)
    assert proof['scope'] == 'sealed-host-only'
    assert proof['originalConclusion'] == original.run['conclusion'] == original_conclusion
    assert proof['source'] == producer
    assert host['source'] == 'a' * 40
    assert proof['nativeInstallQualified'] is False
    assert proof['originalNativeSteps'][2]['conclusion'] == scope
    assert ('Record selected Windows acceptance scope' in proof['passedSteps']) == (scope == 'success')
    assert proof['candidateSha256'] == original.chosen['candidateSha256']
    assert proof['componentGraph'] == original.candidate['qualification']['runtime']['componentGraph']
    assert host == {key: original.candidate[key]
                    for key in ('source', 'version', 'target', 'sha256', 'manifestSha256')}
    assert arguments['host_archive_sha256'] == original.chosen['archiveSha256']
    assert arguments['host_manifest_sha256'] == original.chosen['manifestSha256']
    assert Path(arguments['host_archive']).is_relative_to(work)
    assert Path(arguments['host_archive']).read_bytes() == original_archive
    assert original.candidate_path.read_bytes() == original_candidate
    assert original.archive.read_bytes() == original_archive
    assert len(downloads) == 1
    assert any('/runs/101/attempts/1/jobs?per_page=100' in row for row in original.github.reads)


@pytest.mark.parametrize('changed', [
    'run-id', 'source', 'attempt', 'repository', 'head-repository', 'workflow',
    'run-active', 'run-job-disagree', 'run-cancelled', 'success-extra-failure',
    'job-id', 'job-attempt', 'job-source', 'job-target',
    'jobs-incomplete', 'prepare-failed', 'freeze-skipped', 'duplicate-step',
    'materialize-skipped', 'coverage-skipped', 'scope-failed', 'worker-failed', 'worker-skipped',
    'compose-success', 'retention-failed', 'retention-skipped',
    'step-order', 'extra-step-failure', 'extra-job-failure', 'artifact-id',
    'artifact-name', 'artifact-source', 'artifact-run', 'artifact-expired',
    'artifact-digest', 'artifact-size',
])
def test_retained_host_refuses_unproven_original_before_download(tmp_path, monkeypatch, changed):
    fixture = inno_fixture()
    original = retained_host_original(tmp_path)
    run, jobs, steps, item = original.run, original.jobs, original.steps, original.metadata
    job = jobs['jobs'][-1]
    if changed == 'run-id': run['id'] = 102
    elif changed == 'source': run['head_sha'] = 'b' * 40
    elif changed == 'attempt': run['run_attempt'] = 2
    elif changed == 'repository': run['repository']['full_name'] = 'other/project'
    elif changed == 'head-repository': run['head_repository']['full_name'] = 'other/project'
    elif changed == 'workflow': run['path'] = '.github/workflows/release.yml'
    elif changed == 'run-active': run['status'] = 'in_progress'
    elif changed == 'run-job-disagree': run['conclusion'] = 'success'
    elif changed == 'run-cancelled': run['conclusion'] = 'cancelled'
    elif changed == 'success-extra-failure':
        run['conclusion'] = job['conclusion'] = steps[4]['conclusion'] = 'success'
        steps.append({'name': 'Another operation', 'number': 7, 'status': 'completed', 'conclusion': 'failure'})
    elif changed == 'job-id': job['id'] = 304
    elif changed == 'job-attempt': job['run_attempt'] = 2
    elif changed == 'job-source': job['head_sha'] = 'b' * 40
    elif changed == 'job-target': job['name'] = 'native (windows-aarch64, windows-11-arm, arm64)'
    elif changed == 'jobs-incomplete': jobs['total_count'] += 1
    elif changed == 'prepare-failed': jobs['jobs'][0]['conclusion'] = 'failure'
    elif changed == 'freeze-skipped': jobs['jobs'][1]['conclusion'] = 'skipped'
    elif changed == 'duplicate-step': steps.append(dict(steps[0]))
    elif changed == 'materialize-skipped': steps[0]['conclusion'] = 'skipped'
    elif changed == 'coverage-skipped': steps[1]['conclusion'] = 'skipped'
    elif changed == 'scope-failed': steps[2]['conclusion'] = 'failure'
    elif changed == 'worker-failed': steps[3]['conclusion'] = 'failure'
    elif changed == 'worker-skipped': steps[3]['conclusion'] = 'skipped'
    elif changed == 'compose-success': steps[4]['conclusion'] = 'success'
    elif changed == 'retention-failed': steps[5]['conclusion'] = 'failure'
    elif changed == 'retention-skipped': steps[5]['conclusion'] = 'skipped'
    elif changed == 'step-order': steps[0]['number'], steps[3]['number'] = steps[3]['number'], steps[0]['number']
    elif changed == 'extra-step-failure':
        steps.append({'name': 'Another operation', 'number': 7, 'status': 'completed', 'conclusion': 'failure'})
    elif changed == 'extra-job-failure':
        jobs['jobs'].append({'id': 900, 'run_id': 101, 'run_attempt': 1, 'head_sha': run['head_sha'],
            'name': 'other-job', 'status': 'completed', 'conclusion': 'failure', 'steps': []})
        jobs['total_count'] += 1
    elif changed == 'artifact-id': item['id'] = 405
    elif changed == 'artifact-name': item['name'] = 'consumer-host-windows-aarch64'
    elif changed == 'artifact-source': item['workflow_run']['head_sha'] = 'b' * 40
    elif changed == 'artifact-run': item['workflow_run']['id'] = 102
    elif changed == 'artifact-expired': item['expired'] = True
    elif changed == 'artifact-digest': item['digest'] = 'sha256:' + '0' * 64
    elif changed == 'artifact-size': item['size_in_bytes'] += 1
    monkeypatch.setattr(fixture.subprocess, 'run', lambda *a, **k: pytest.fail('No transport for an unproven original'))
    work = tmp_path / 'acquired'; work.mkdir()
    with pytest.raises(ValueError):
        fixture.retained_host_inputs(json.dumps(original.chosen), work, github=original.github)


@pytest.mark.parametrize('changed', [
    'transport', 'candidate-bytes', 'candidate-source', 'archive', 'manifest',
    'probe', 'graph', 'lock', 'forged-archive',
])
def test_retained_host_checks_original_bytes_and_full_graph(tmp_path, monkeypatch, changed, request):
    fixture = inno_fixture()
    original = retained_host_original(tmp_path)
    if changed == 'transport':
        with original.transport.open('ab') as output:
            output.write(b'changed after metadata')
    elif changed == 'candidate-bytes':
        original.candidate_path.write_text(original.candidate_path.read_text() + '\n')
        original.repack()
    elif changed == 'archive':
        original.archive.write_bytes(b'changed archive')
        original.repack()
    elif changed == 'manifest':
        original.sidecar.write_text(original.sidecar.read_text() + '\n')
        original.repack()
    elif changed == 'lock':
        (original.original / 'inputs/uv.lock').write_text('package = []\n')
        original.repack()
    else:
        candidate = original.candidate
        if changed == 'candidate-source': candidate['source'] = 'b' * 40
        elif changed == 'probe': candidate['qualification']['runtime']['probe']['workerImportsAvailable'] = False
        elif changed == 'graph':
            from amplifier_web.app_component_graph import digest
            runtime = candidate['qualification']['runtime']
            runtime['componentGraph'][-1]['revision'] = 'f' * 40
            runtime['componentDigest'] = digest(runtime['componentGraph'])
        else:
            original.archive.write_bytes(b'not a ZIP, even when its claimed checksum matches')
            original.chosen['archiveSha256'] = candidate['sha256'] = shared.digest(original.archive)
        original.candidate_path.write_text(json.dumps(candidate))
        original.repack(bind_candidate=True)
    retained_host_download(monkeypatch, fixture, original)
    work = tmp_path / 'acquired'; work.mkdir()
    if changed == 'forged-archive':
        # Acquisition binds original evidence; the existing production composer
        # owns validation of every byte inside the selected host archive.
        arguments, _, _ = fixture.retained_host_inputs(
            json.dumps(original.chosen), work, github=original.github)
        with pytest.raises((ValueError, zipfile.BadZipFile)):
            inno.compose(**{**request.getfixturevalue('complete_windows'), **arguments})
        return
    with pytest.raises((ValueError, zipfile.BadZipFile)):
        fixture.retained_host_inputs(json.dumps(original.chosen), work, github=original.github)


def retained_bootstrap_source_github(host):
    import base64
    import hashlib
    paths = [*(f'amplifier_web/{name}.py' for name in shared.MODULES),
             'LICENSE', 'scripts/package_consumer_bootstrap.py', 'pyproject.toml']
    items = {}
    for name in paths:
        raw = (shared.ROOT / name).read_bytes()
        items[name] = {'path': name, 'encoding': 'base64', 'size': len(raw),
            'sha': hashlib.sha1(b'blob ' + str(len(raw)).encode() + b'\0' + raw).hexdigest(),
            'content': base64.b64encode(raw).decode()}
    class Github:
        def json(self, endpoint):
            prefix = 'repos/microsoft/amplifier-unified/contents/'
            assert endpoint.startswith(prefix) and endpoint.endswith('?ref=' + host['source'])
            return items[endpoint[len(prefix):].split('?ref=', 1)[0]]
    return items, Github()


def test_retained_bootstrap_source_binds_original_inputs_before_source_stamping():
    import tomllib
    fixture = inno_fixture()
    host = {'source': 'a' * 40,
            'version': tomllib.loads((shared.ROOT / 'pyproject.toml').read_text())['project']['version']}
    items, github = retained_bootstrap_source_github(host)
    proof = fixture.verify_bootstrap_source(host, github=github)
    assert proof == {name: {'sha256': shared.digest(shared.ROOT / name), 'gitBlob': item['sha']}
                     for name, item in items.items()}


@pytest.mark.parametrize('changed', ['module', 'builder', 'license', 'version', 'blob-identity', 'path'])
def test_retained_bootstrap_source_refuses_false_original_stamp(changed):
    import base64
    import hashlib
    import tomllib
    fixture = inno_fixture()
    host = {'source': 'a' * 40,
            'version': tomllib.loads((shared.ROOT / 'pyproject.toml').read_text())['project']['version']}
    items, github = retained_bootstrap_source_github(host)
    name = {'module': 'amplifier_web/consumer_online.py', 'builder': 'scripts/package_consumer_bootstrap.py',
            'license': 'LICENSE'}.get(changed, 'amplifier_web/consumer_online.py')
    item = items[name]
    if changed in {'module', 'builder', 'license'}:
        raw = base64.b64decode(item['content']) + b'\n# changed source\n'
        item.update(content=base64.b64encode(raw).decode(), size=len(raw),
            sha=hashlib.sha1(b'blob ' + str(len(raw)).encode() + b'\0' + raw).hexdigest())
    elif changed == 'version': host['version'] = '999.0.0'
    elif changed == 'blob-identity': item['sha'] = '0' * 40
    else: item['path'] = 'amplifier_web/other.py'
    with pytest.raises(ValueError):
        fixture.verify_bootstrap_source(host, github=github)


def recomposition_inputs(tmp_path, monkeypatch, *, version='1.0.0'):
    """Small original runtime; mock only source lookup and command execution."""
    from amplifier_web import consumer_composition as composition
    from scripts.package_consumer_archive import seal
    from scripts.package_consumer_composition import release
    from tests.test_consumer_composition import application, selected
    fixture = inno_fixture()
    original_root = tmp_path / 'original'; original_root.mkdir()
    app, runtime, _, _, host_tree, manifest = selected(original_root, target='windows-x86_64')
    sealed = seal(host_tree, original_root / 'archive',
                  expected_sha256=shared.digest(host_tree / 'bundle.json'), target=manifest['target'])
    originals = original_root / 'composition'; originals.mkdir()
    runtime = runtime.rename(originals / 'amplifier-runtime-1.0.0-windows-x86_64.zip')
    _, descriptor = composition._read_runtime_manifest(runtime)
    inputs = {'application': {'name': app.name, 'sha256': shared.digest(app), 'size': app.stat().st_size},
        'runtime': {'name': runtime.name, 'sha256': shared.digest(runtime), 'size': runtime.stat().st_size,
                    'inputSha256': descriptor['composition']['inputSha256']},
        'completeManifestSha256': sealed['manifestSha256']}
    candidate = {**sealed, 'composition': inputs}
    candidate_path = original_root / 'candidate.json'
    inputs_path = originals / 'inputs.json'
    host = {key: sealed[key] for key in ('source', 'version', 'target', 'sha256', 'manifestSha256')}
    original = {'host': host, 'source': host['source'], 'runId': '101', 'attempt': 1,
                'originalConclusion': 'failure'}
    def bind():
        candidate_path.write_text(json.dumps(candidate))
        inputs_path.write_text(json.dumps(inputs))
        original['candidateSha256'] = shared.digest(candidate_path)
    bind()
    checkout = tmp_path / 'application'; (checkout / 'scripts').mkdir(parents=True)
    (checkout / 'pyproject.toml').write_text(f'[project]\nversion="{version}"\n')
    for name in ('release.py', 'package_consumer_composition.py', 'package_consumer_archive.py'):
        (checkout / 'scripts' / name).write_text('# Synthetic command path; never executed.\n')
    source = '9' * 40
    case = SimpleNamespace(fixture=fixture, folder=original_root, original=original, inputs=inputs,
        candidate=candidate, candidate_path=candidate_path, inputs_path=inputs_path, runtime=runtime,
        checkout=checkout, repository=checkout, source=source, version=version, head=source, dirty='', work=tmp_path / 'recomposed',
        evidence=tmp_path / 'evidence', bind=bind, calls=[], environments=[], git_reads=[],
        public_reads=[], requires=('worker==2.0.0',))
    def git(command, *, cwd, text):
        assert Path(cwd) == checkout and text is True
        case.git_reads.append(command)
        if command == ['git', 'rev-parse', '--show-toplevel']:
            return str(case.repository) + '\n'
        if command == ['git', 'rev-parse', 'HEAD']:
            return case.head + '\n'
        assert command == ['git', 'status', '--porcelain']
        return case.dirty
    monkeypatch.setattr(fixture.subprocess, 'check_output', git)
    from amplifier_web import release_channels
    import consumer_release_handoff
    import io
    def public_json(endpoint):
        case.public_reads.append(endpoint)
        if endpoint.endswith('/commits/v' + case.version):
            return {'sha': source}
        assert endpoint.endswith('/releases/tags/v' + case.version)
        distribution = tmp_path / 'published'; distribution.mkdir()
        packed, _ = application(distribution, version=case.version, revision=source, requires=case.requires)
        case.published_bytes = packed.read_bytes()
        name = f'amplifier-application-{case.version}.zip'
        case.public_asset = {'id': 31, 'name': name, 'size': len(case.published_bytes),
            'digest': 'sha256:' + shared.digest(packed),
            'browser_download_url': f'https://github.com/microsoft/amplifier-unified/releases/download/v{case.version}/{name}'}
        return {'id': 21, 'tag_name': 'v' + case.version, 'draft': False, 'prerelease': False,
                'assets': [case.public_asset]}
    monkeypatch.setattr(consumer_release_handoff.Github, 'json', lambda self, endpoint: public_json(endpoint))
    fetch = release_channels.fetch
    monkeypatch.setattr(release_channels, 'fetch',
        lambda artifact, destination: fetch(artifact, destination, open_url=lambda _: io.BytesIO(case.published_bytes)))
    monkeypatch.setenv('GH_TOKEN', 'private-artifact-token')
    monkeypatch.setenv('GITHUB_TOKEN', 'private-workflow-token')
    def execute(command, **kwargs):
        assert Path(kwargs['cwd']) == checkout
        assert kwargs['check'] is True and kwargs['timeout'] == 900
        assert kwargs['stderr'] == subprocess.STDOUT
        assert not {'GH_TOKEN', 'GITHUB_TOKEN'} & kwargs['env'].keys()
        assert kwargs['env']['UV_OFFLINE'] == '1' and kwargs['env']['UV_PYTHON_DOWNLOADS'] == 'never'
        command = list(map(str, command)); case.calls.append(command)
        case.environments.append(dict(kwargs['env']))
        def option(name):
            return command[command.index('--' + name) + 1]
        assert command[:5] == [sys.executable, '-I', '-X', 'utf8', '-B']
        script = Path(command[5]); assert script.parent == checkout / 'scripts'
        if script.name == 'package_consumer_composition.py' and command[6] == 'release':
            value = release(Path(option('application')), Path(option('runtime')), Path(option('output')),
                application_url=option('application-url'), runtime_url=option('runtime-url'),
                manifest_url=option('manifest-url'), runtime_input_sha256=option('runtime-input-sha256'),
                sequence=int(option('sequence')))
        elif script.name == 'package_consumer_composition.py' and command[6] == 'compose':
            value = composition.compose(Path(option('application')), Path(option('runtime')),
                Path(option('manifest')), Path(option('output')),
                recipe=json.loads(Path(option('recipe')).read_bytes()))
        else:
            assert script.name == 'package_consumer_archive.py'
            value = seal(Path(option('host')), Path(option('output')),
                expected_sha256=option('manifest-sha256'), target=option('target'))
        kwargs['stdout'].write('Finite command progress.\n' + json.dumps(value) + '\n')
        return SimpleNamespace(returncode=0)
    monkeypatch.setattr(fixture.subprocess, 'run', execute)
    return case


def assert_recomposition_contract_evidence(case, proof):
    import hashlib
    from amplifier_web import consumer_composition as composition
    application = case.work / f'dist/amplifier-application-{case.version}.zip'
    with zipfile.ZipFile(application) as package:
        raw = package.read(composition.APPLICATION)
    descriptor = json.loads(raw)
    _, runtime = composition._read_runtime_manifest(case.runtime)
    assert proof['application'] == {'name': application.name, 'sha256': shared.digest(application),
        'size': application.stat().st_size, 'descriptorSha256': hashlib.sha256(raw).hexdigest(),
        'contract': descriptor['contract']}
    assert proof['runtimeContract'] == runtime['composition']['applicationContract']


@pytest.mark.parametrize('version', ['1.0.0', '1.0.1'])
def test_retained_runtime_recomposition_binds_new_application_and_keeps_original_failure(tmp_path, monkeypatch, version):
    case = recomposition_inputs(tmp_path, monkeypatch, version=version)
    before = {path: path.read_bytes() for path in case.folder.rglob('*') if path.is_file()}
    arguments, host, proof = case.fixture.recompose_retained_application(case.folder, case.original,
        case.checkout, case.source, case.work, case.evidence)
    assert host['source'] == proof['applicationSource'] == case.source
    assert host['version'] == version and host['target'] == 'windows-x86_64'
    assert host['sha256'] == shared.digest(arguments['host_archive']) == arguments['host_archive_sha256']
    assert host['manifestSha256'] == arguments['host_manifest_sha256']
    assert proof['runtimeOriginal'] == {'source': 'a' * 40, 'version': '1.0.0', 'runId': '101', 'attempt': 1,
        'candidateSha256': case.original['candidateSha256'], 'originalConclusion': 'failure',
        **case.inputs['runtime']}
    assert proof['status'] == 'prepared' and proof['sequenceScope'] == 'private-local-only'
    assert_recomposition_contract_evidence(case, proof)
    assert proof['runtimeRebuilt'] is proof['applicationRebuilt'] is proof['published'] is proof['nativeInstallQualified'] is False
    assert [row['name'] for row in proof['commands']] == ['release', 'compose', 'seal']
    assert len(case.calls) == 3 and len(case.git_reads) == 6
    assert (case.work / f'dist/amplifier-application-{version}.zip').read_bytes() == case.published_bytes
    assert proof['applicationOriginal'] == {'releaseId': 21, 'assetId': 31, 'tag': 'v' + version,
        'source': case.source, 'url': case.public_asset['browser_download_url'],
        'size': case.public_asset['size'], 'sha256': case.public_asset['digest'][7:]}
    assert json.loads((case.evidence / 'recomposition.json').read_bytes()) == proof
    for row in proof['commands']:
        assert row['exitCode'] == 0 and row['elapsedSeconds'] >= 0
        assert shared.digest(case.evidence / row['log']['name']) == row['log']['sha256']
    assert {path: path.read_bytes() for path in before} == before
    assert case.original['originalConclusion'] == 'failure'
    assert not any('materializ' in argument for command in case.calls for argument in command)
    recipe = json.loads(Path(proof['composition']['recipe']['path']).read_bytes())
    assert recipe['version'] == version
    assert recipe['application']['url'].endswith(f'/v{version}/amplifier-application-{version}.zip')
    assert recipe['runtime']['url'].endswith('/v1.0.0/amplifier-runtime-1.0.0-windows-x86_64.zip')


def test_retained_runtime_recomposition_isolated_python_reads_utf8_notes(tmp_path, monkeypatch):
    run_python = subprocess.run
    case = recomposition_inputs(tmp_path, monkeypatch)
    case.fixture.recompose_retained_application(case.folder, case.original,
        case.checkout, case.source, case.work, case.evidence)
    text = 'Release notes: “Ready” — café.\r\n'
    raw = text.encode('utf-8')
    with pytest.raises(UnicodeDecodeError):
        raw.decode('cp1252')
    notes = tmp_path / 'release-notes.json'; notes.write_bytes(raw)
    environment = {**case.environments[0], 'PYTHONUTF8': '0', 'PYTHONIOENCODING': 'ascii'}
    result = run_python(case.calls[0][:5] + ['-c',
        'import json,pathlib,sys; print(json.dumps({"text":pathlib.Path(sys.argv[1]).read_text(),'
        '"utf8":sys.flags.utf8_mode,"isolated":sys.flags.isolated,"noBytecode":sys.dont_write_bytecode}))',
        str(notes)], cwd=tmp_path, env=environment, capture_output=True, text=True, timeout=20, check=True)
    assert json.loads(result.stdout) == {'text': text.replace('\r\n', '\n'),
        'utf8': 1, 'isolated': 1, 'noBytecode': True}
    assert result.stderr == '' and notes.read_bytes() == raw


@pytest.mark.parametrize('changed', ['tag', 'source', 'draft', 'missing', 'duplicate', 'url',
                                    'digest', 'size', 'descriptor-source', 'descriptor-version'])
def test_retained_runtime_recomposition_refuses_changed_published_application(tmp_path, monkeypatch, changed):
    import consumer_release_handoff
    from tests.test_consumer_composition import application
    case = recomposition_inputs(tmp_path, monkeypatch)
    original_json = consumer_release_handoff.Github.json
    def changed_json(self, endpoint):
        value = original_json(self, endpoint)
        if '/commits/' in endpoint:
            if changed == 'source': value['sha'] = '8' * 40
            return value
        asset = value['assets'][0]
        if changed == 'tag': value['tag_name'] = 'v1.0.1'
        elif changed == 'draft': value['draft'] = True
        elif changed == 'missing': value['assets'] = []
        elif changed == 'duplicate': value['assets'].append(dict(asset))
        elif changed == 'url': asset['browser_download_url'] += '.other'
        elif changed == 'digest': asset['digest'] = 'sha256:' + '0' * 64
        elif changed == 'size': asset['size'] += 1
        elif changed.startswith('descriptor-'):
            other = tmp_path / 'other'; other.mkdir()
            packed, _ = application(other,
                version='1.0.1' if changed == 'descriptor-version' else case.version,
                revision='8' * 40 if changed == 'descriptor-source' else case.source)
            case.published_bytes = packed.read_bytes()
            asset.update(digest='sha256:' + shared.digest(packed), size=len(case.published_bytes))
        return value
    monkeypatch.setattr(consumer_release_handoff.Github, 'json', changed_json)
    with pytest.raises(ValueError):
        case.fixture.recompose_retained_application(case.folder, case.original,
            case.checkout, case.source, case.work, case.evidence)
    proof = json.loads((case.evidence / 'recomposition.json').read_bytes())
    assert proof['status'] == 'failed' and proof['applicationRebuilt'] is False
    assert case.calls == [] and not (case.work / 'host').exists()


@pytest.mark.parametrize('changed', ['source-shape', 'source-head', 'nested-checkout', 'dirty', 'version',
    'candidate-digest', 'candidate-source', 'candidate-version', 'candidate-target',
    'inputs-mismatch', 'original-manifest', 'runtime-name', 'runtime-size', 'runtime-hash', 'runtime-input-shape'])
def test_retained_runtime_recomposition_refuses_unbound_source_or_original_before_download(tmp_path, monkeypatch, changed):
    case = recomposition_inputs(tmp_path, monkeypatch)
    if changed == 'source-shape': case.source = 'HEAD'
    elif changed == 'source-head': case.head = '8' * 40
    elif changed == 'nested-checkout': case.repository = case.checkout.parent
    elif changed == 'dirty': case.dirty = ' M amplifier_web/consumer_online_windows.py\n'
    elif changed == 'version': (case.checkout / 'pyproject.toml').write_text('[project]\nversion="invalid"\n')
    elif changed == 'candidate-digest': case.original['candidateSha256'] = '0' * 64
    elif changed == 'candidate-source': case.candidate['source'] = '7' * 40; case.bind()
    elif changed == 'candidate-version': case.candidate['version'] = '1.0.1'; case.bind()
    elif changed == 'candidate-target': case.candidate['target'] = 'windows-aarch64'; case.bind()
    elif changed == 'inputs-mismatch': case.inputs_path.write_text('{}')
    elif changed == 'original-manifest': case.inputs['completeManifestSha256'] = '0' * 64; case.bind()
    elif changed == 'runtime-name': case.inputs['runtime']['name'] = '../outside.zip'; case.bind()
    elif changed == 'runtime-size': case.inputs['runtime']['size'] += 1; case.bind()
    elif changed == 'runtime-hash': case.inputs['runtime']['sha256'] = '0' * 64; case.bind()
    else: case.inputs['runtime']['inputSha256'] = 'unknown'; case.bind()
    before = {path: path.read_bytes() for path in case.folder.rglob('*') if path.is_file()}
    with pytest.raises(ValueError):
        case.fixture.recompose_retained_application(case.folder, case.original,
            case.checkout, case.source, case.work, case.evidence)
    assert case.calls == case.public_reads == [] and not case.work.exists() and not case.evidence.exists()
    assert {path: path.read_bytes() for path in before} == before


@pytest.mark.parametrize('changed', ['runtime-closure', 'application-contract'])
def test_retained_runtime_recomposition_stops_before_payload_on_incompatible_inputs(tmp_path, monkeypatch, changed):
    case = recomposition_inputs(tmp_path, monkeypatch, version='1.0.1')
    if changed == 'runtime-closure':
        case.inputs['runtime']['inputSha256'] = '0' * 64; case.bind()
    else:
        case.requires = ('worker==3.0.0',)
    before = {path: path.read_bytes() for path in case.folder.rglob('*') if path.is_file()}
    with pytest.raises(ValueError):
        case.fixture.recompose_retained_application(case.folder, case.original,
            case.checkout, case.source, case.work, case.evidence)
    proof = json.loads((case.evidence / 'recomposition.json').read_bytes())
    assert proof['status'] == 'failed' and proof['runtimeRebuilt'] is False
    assert_recomposition_contract_evidence(case, proof)
    assert (proof['application']['contract'] != proof['runtimeContract']) == (changed == 'application-contract')
    assert proof['runtimeOriginal']['originalConclusion'] == 'failure'
    assert [row['name'] for row in proof['commands']] == ['release']
    assert not (case.work / 'host').exists() and not (case.work / 'archive').exists()
    assert {path: path.read_bytes() for path in before} == before


def test_retained_runtime_recomposition_rechecks_application_before_accepting_output(tmp_path, monkeypatch):
    case = recomposition_inputs(tmp_path, monkeypatch)
    execute = case.fixture.subprocess.run
    def source_changes(command, **kwargs):
        result = execute(command, **kwargs)
        if any(str(item).endswith('/scripts/package_consumer_archive.py') for item in command):
            case.head = '8' * 40
        return result
    monkeypatch.setattr(case.fixture.subprocess, 'run', source_changes)
    with pytest.raises(ValueError, match='checkout/source/version changed'):
        case.fixture.recompose_retained_application(case.folder, case.original,
            case.checkout, case.source, case.work, case.evidence)
    proof = json.loads((case.evidence / 'recomposition.json').read_bytes())
    assert proof['status'] == 'failed' and 'host' not in proof
    assert proof['commands'][-1]['name'] == 'seal' and proof['commands'][-1]['exitCode'] == 0
    assert case.original['originalConclusion'] == proof['runtimeOriginal']['originalConclusion'] == 'failure'


@pytest.mark.parametrize('baseline', ['absent', 'success', 'refused'])
@pytest.mark.parametrize('recompose', [False, True])
def test_retained_host_run_composes_original_scope_and_keeps_new_producer_identity(tmp_path, monkeypatch, baseline, recompose):
    import tomllib
    fixture = inno_fixture()
    version = tomllib.loads((shared.ROOT / 'pyproject.toml').read_text())['project']['version']
    original = retained_host_original(tmp_path / 'host-original', version=version)
    selected, raw, native_github = complete_native_originals(tmp_path / 'native-original')
    _, source_github = retained_bootstrap_source_github(original.candidate)
    original_candidate = original.candidate_path.read_bytes()
    original_archive = original.archive.read_bytes()
    application_source = '9' * 40 if recompose else original.chosen['source']
    composed_hosts = []
    if recompose:
        def application_identity(checkout, source, selected_version=None):
            assert checkout == shared.ROOT and source == application_source and selected_version is None
            return checkout
        monkeypatch.setattr(fixture, 'application_checkout_identity', application_identity)
        def recompose_application(folder, proof, application_checkout, selected_source, work, evidence):
            from scripts.package_consumer_archive import seal
            from tests.test_windows_packaged_host import payload
            assert (folder / 'candidate.json').read_bytes() == original_candidate
            assert proof['host']['source'] == original.chosen['source']
            assert proof['originalConclusion'] == 'failure'
            assert application_checkout == shared.ROOT
            assert selected_source == application_source
            root = work / 'corrected-host'
            delivery = payload(root, version, application_source, target=selected['target'])
            sealed = seal(root, work / 'corrected-archive',
                          expected_sha256=delivery['manifestSha256'], target=selected['target'])
            host = {key: sealed[key] for key in ('source', 'version', 'target', 'sha256', 'manifestSha256')}
            composed_hosts.append(host)
            return ({'host_archive': Path(sealed['archive']), 'host_archive_sha256': host['sha256'],
                     'host_manifest_sha256': host['manifestSha256']}, host,
                    {'applicationSource': application_source, 'runtimeRebuilt': False})
        monkeypatch.setattr(fixture, 'recompose_retained_application', recompose_application)
    baseline_client = None
    if baseline != 'absent':
        baseline_root = tmp_path / 'baseline-original'
        baseline_selected, _, baseline_github = complete_native_originals(baseline_root)
        baseline_client = {**baseline_selected['client'], 'source': 'e' * 40, 'runId': '104', 'artifactId': 14}
        metadata = baseline_github.metadata.pop(12)
        metadata.update(id=14, workflow_run={'id': 104, 'head_sha': baseline_client['source']})
        baseline_github.metadata[14] = metadata
        manifest_path = baseline_root / 'original-client/client-manifest.json'
        manifest = json.loads(manifest_path.read_bytes())
        manifest['source'] = baseline_client['source']
        manifest_path.write_text(json.dumps(manifest))
        def baseline_download(repository, chosen, *, workflows, name, destination):
            shutil.copytree(baseline_root / 'original-client', destination)
            return {'repository': repository, **chosen, 'artifact': name,
                    'transportSha256': baseline_client['transportSha256']}
        baseline_github.artifact = baseline_download
        if baseline == 'refused':
            metadata['digest'] = 'sha256:' + '0' * 64
    acquire_host, acquire_native = fixture.retained_host_inputs, fixture.native_inputs
    verify_source = fixture.verify_bootstrap_source
    monkeypatch.setattr(fixture, 'retained_host_inputs',
        lambda text, work: acquire_host(text, work, github=original.github))
    monkeypatch.setattr(fixture, 'verify_bootstrap_source',
        lambda host: verify_source(host, github=source_github))
    def native(text, work, **kwargs):
        assert fixture.os.environ['GH_TOKEN'] == 'original-artifact-read-token'
        assert fixture.os.environ['GITHUB_TOKEN'] == 'standard-artifact-read-token'
        selection = json.loads(text)
        github = baseline_github if selection['client']['source'] == 'e' * 40 else native_github
        return acquire_native(text, work, github=github, **kwargs)
    monkeypatch.setattr(fixture, 'native_inputs', native)
    calls = offline_webview_boundaries(monkeypatch, fixture, selected['webview2'], raw)
    verify_signature = fixture.subprocess.run
    def subprocess_run(command, **kwargs):
        if command[:2] == ['gh', 'api']:
            assert command[2] == 'repos/microsoft/amplifier-unified/actions/artifacts/404/zip'
            kwargs['stdout'].write(original.transport.read_bytes())
            calls.append('host-download')
            return SimpleNamespace(returncode=0)
        return verify_signature(command, **kwargs)
    monkeypatch.setattr(fixture.subprocess, 'run', subprocess_run)
    monkeypatch.setattr(fixture.subprocess, 'check_output', lambda *a, **k: 'c' * 40)
    monkeypatch.setattr(fixture, 'sys', SimpleNamespace(platform='win32'))
    monkeypatch.setenv('GITHUB_ACTIONS', 'true')
    monkeypatch.setenv('RUNNER_ENVIRONMENT', 'github-hosted')
    monkeypatch.setenv('RUNNER_TEMP', str(tmp_path))
    monkeypatch.setenv('GH_TOKEN', 'original-artifact-read-token')
    monkeypatch.setenv('GITHUB_TOKEN', 'standard-artifact-read-token')
    compiler = tmp_path / 'iscc.exe'; compiler.write_bytes(b'MZ synthetic compiler')
    def compile(**kwargs):
        # Verify the actual graph and full original ZIP. Only compiler execution
        # is replaced; no interpreter or code from the payload is executed.
        result = inno.compose(**{**kwargs, 'compiler': None})
        assert result['source'] == application_source
        assert not {'GH_TOKEN', 'GITHUB_TOKEN'} & fixture.os.environ.keys()
        executable = Path(kwargs['output']) / f"AmplifierSetup-{version}-windows-x86_64.exe"
        executable.write_bytes(b'MZ retained composition ' + result['desktop']['source'].encode())
        calls.append('compiler')
        return {**result, 'compiled': True, 'file': str(executable), 'sha256': shared.digest(executable)}
    monkeypatch.setattr(fixture, 'compose', compile)
    receipt, output = tmp_path / 'composition.json', tmp_path / 'retained'
    arguments = {'native': json.dumps(selected), 'retained_host': json.dumps(original.chosen)}
    if recompose:
        arguments.update(application_source=application_source, application_checkout=shared.ROOT)
    if baseline_client is not None:
        arguments['baseline_client'] = json.dumps(baseline_client)
    if baseline == 'refused':
        with pytest.raises(ValueError):
            fixture.run(compiler, receipt, output, **arguments)
        result = json.loads(receipt.read_bytes())
        assert result['ok'] is False
    else:
        result = fixture.run(compiler, receipt, output, **arguments)
        assert result['ok'] is True
    assert result['source'] == 'c' * 40 and result['bootstrapSource'] == application_source
    assert result['version'] == original.chosen['version']
    assert result['retainedHost']['scope'] == 'sealed-host-only'
    assert result['retainedHost']['originalConclusion'] == 'failure'
    assert original.run['conclusion'] == 'failure'
    assert result['setupExecuted'] is result['nativeInstallQualified'] is False
    bootstrap = json.loads((output / 'bootstrap-receipt.json').read_bytes())
    assert bootstrap['source'] == application_source and bootstrap['version'] == version
    compiled = json.loads((output / 'windows-x86_64-receipt.json').read_bytes())
    if recompose:
        assert len(composed_hosts) == 1
        assert result['applicationRecomposition'] == {'applicationSource': application_source, 'runtimeRebuilt': False}
        assert compiled['host'] == composed_hosts[0]
        assert compiled['host']['sha256'] != original.chosen['archiveSha256']
    else:
        assert compiled['host']['sha256'] == original.chosen['archiveSha256']
    assert compiled['desktop']['source'] == selected['client']['source']
    assert shared.digest(output / Path(compiled['file']).name) == compiled['sha256']
    assert calls.count('host-download') == calls.count('download') == calls.count('signature') == 1
    assert calls.count('compiler') == (2 if baseline == 'success' else 1)
    if baseline == 'success':
        baseline_receipt = json.loads((output / 'baseline/windows-x86_64-receipt.json').read_bytes())
        assert baseline_receipt['desktop']['source'] == baseline_client['source']
        assert baseline_receipt['host'] == compiled['host']
        assert result['baselineInputs'] and result['baselineCompiled'] and result['baselineRetained']
    else:
        assert not (output / 'baseline').exists()
    assert original.candidate_path.read_bytes() == original_candidate
    assert original.archive.read_bytes() == original_archive
    assert not list(tmp_path.glob('amplifier-inno-*'))


def test_retained_host_workflow_is_explicit_compose_only_with_scoped_dependencies():
    import re
    import tomllib
    workflow = yaml.load((shared.ROOT / '.github/workflows/windows-private-shell.yml').read_text(),
                         Loader=yaml.BaseLoader)
    assert workflow['on']['workflow_dispatch']['inputs']['retained_host']['type'] == 'string'
    job = workflow['jobs']['online-bootstrap']
    line_endings = [item for item in job['steps'] if item.get('run', '').strip() == 'git config --global core.autocrlf false']
    assert len(line_endings) == 1 and line_endings[0]['if'] == "inputs.application_source != ''"
    first_checkout = next(index for index, item in enumerate(job['steps'])
                          if item.get('uses', '').startswith('actions/checkout@'))
    assert job['steps'].index(line_endings[0]) < first_checkout
    assert "inputs.retained_host != ''" in job['if']
    bound = re.search(r"inputs\.retained_host != '' && (\d+)", job['timeout-minutes'])
    assert bound and int(bound.group(1)) > 15  # Existing compiler alone permits 900 seconds.
    step = next(item for item in job['steps'] if 'INNO_RETAINED_HOST' in item.get('env', {}))
    assert step['env']['INNO_RETAINED_HOST'] == '${{ inputs.retained_host }}'
    assert '${{ inputs.retained_host }}' not in step['run']
    assert '--retained-host "$env:INNO_RETAINED_HOST"' in step['run']
    assert 'python -I -B tests/fixtures/consumer_inno_compile.py' in step['run']
    assert 'python -I -S -B tests/fixtures/consumer_inno_compile.py --compiler' in step['run']
    assert 'GH_TOKEN' not in workflow.get('env', {}) and 'GH_TOKEN' not in job.get('env', {})
    graph_reader = [item for item in job['steps'] if "pip install 'packaging==" in item.get('run', '')]
    assert len(graph_reader) == 2
    assert graph_reader[0]['if'] == "inputs.retained_host != '' && inputs.application_source == ''"
    assert "pip install 'packaging==25.0'" in graph_reader[0]['run']
    assert graph_reader[1]['if'] == "inputs.application_source != ''"
    locked = {item['name']: item['version']
              for item in tomllib.loads((shared.ROOT / 'uv.lock').read_text())['package']}
    # Packaging serializes direct URL requirements into the application contract.
    pins = dict(re.findall(r"['\"]([a-z][a-z0-9-]*)==([0-9.]+)['\"]", graph_reader[1]['run']))
    assert pins == {'packaging': locked['packaging']}
    assert not any('hatchling' in item.get('run', '') or 'setup-uv@' in item.get('uses', '')
                   for item in job['steps'])
    assert step['env']['INNO_APPLICATION_SOURCE'] == '${{ inputs.application_source }}'
    assert "@('--application-source', $env:INNO_APPLICATION_SOURCE, '--application-checkout'," in step['run']
    assert any(item.get('with', {}).get('path') == '.ci/retained-runtime-application'
               and item['with']['ref'] == '${{ inputs.application_source }}'
               and item['with']['persist-credentials'] == 'false' for item in job['steps'])
    for name, other in workflow['jobs'].items():
        if name != 'online-bootstrap':
            assert "inputs.retained_host == ''" in other['if']


def test_application_checkout_preserves_git_bytes_before_build_with_isolated_config(tmp_path):
    import os
    git = shutil.which('git')
    assert git is not None, 'The source-checkout regression requires the existing Git executable.'
    environment = {key: value for key, value in os.environ.items() if not key.upper().startswith('GIT_')}
    configuration = tmp_path / 'isolated.gitconfig'
    environment.update(GIT_CONFIG_GLOBAL=str(configuration), GIT_CONFIG_NOSYSTEM='1',
                       GIT_ATTR_NOSYSTEM='1', GIT_TERMINAL_PROMPT='0')
    def run(*arguments, cwd=tmp_path):
        return subprocess.run([git, *map(str, arguments)], cwd=cwd, env=environment,
            capture_output=True, timeout=20, check=True).stdout
    attributes = tmp_path / 'isolated.attributes'; attributes.write_bytes(b'')
    run('config', '--global', 'core.attributesfile', attributes)
    source = tmp_path / 'source'
    run('-c', 'init.templateDir=', 'init', '-q', '--initial-branch=main', source)
    contents = {'amplifier_web/runtime_deps/pyproject.toml': b'[project]\ndependencies = ["worker==2.0.0"]\n',
                'components/reach.source.json': b'{\n  "revision": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"\n}\n'}
    for name, raw in contents.items():
        path = source / name; path.parent.mkdir(parents=True, exist_ok=True); path.write_bytes(raw)
    run('config', '--global', 'core.autocrlf', 'false')
    run('add', '--', *contents, cwd=source)
    run('-c', 'user.name=Checkout fixture', '-c', 'user.email=fixture@example.invalid',
        '-c', 'commit.gpgsign=false', 'commit', '-qm', 'Original synthetic source', cwd=source)
    revision = run('rev-parse', 'HEAD', cwd=source)
    run('config', '--global', 'core.autocrlf', 'true')
    windows_ending = tmp_path / 'converted-checkout'
    run('clone', '-q', '--no-hardlinks', source, windows_ending)
    for name, raw in contents.items():
        assert (windows_ending / name).read_bytes() == raw.replace(b'\n', b'\r\n')
        assert run('show', 'HEAD:' + name, cwd=windows_ending) == raw
    run('config', '--global', 'core.autocrlf', 'false')
    exact = tmp_path / 'exact-checkout'
    run('clone', '-q', '--no-hardlinks', source, exact)
    for name, raw in contents.items():
        assert (exact / name).read_bytes() == raw == run('show', 'HEAD:' + name, cwd=exact)
    assert run('rev-parse', 'HEAD', cwd=exact) == revision == run('rev-parse', 'HEAD', cwd=windows_ending)
    assert run('status', '--porcelain', cwd=exact) == b''
    origin, value = run('config', '--global', '--show-origin', '--get', 'core.autocrlf').decode().strip().split('\t')
    assert value == 'false' and origin.startswith('file:')
    assert Path(origin.removeprefix('file:')).resolve() == configuration.resolve()


@pytest.mark.parametrize('mode', ['source-probe', 'same-job', 'missing-native'])
def test_retained_host_cli_refuses_mixed_or_incomplete_modes(tmp_path, mode):
    fixture = Path(__file__).with_name('fixtures') / 'consumer_inno_compile.py'
    arguments = ['--retained-host', '{}', '--receipt', str(tmp_path / 'result.json')]
    if mode == 'source-probe':
        arguments += ['--native-path-probe', '--native-inputs', '{}']
    else:
        arguments += ['--compiler', 'must-not-run.exe', '--output', str(tmp_path / 'output')]
        if mode == 'same-job':
            arguments += ['--complete-host', 'must-not-read.json', '--native-inputs', '{}']
    result = subprocess.run([sys.executable, '-I', '-S', '-B', str(fixture), *arguments],
        cwd=tmp_path, capture_output=True, text=True, timeout=20)
    assert result.returncode == 2
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize('mode', ['source-only', 'checkout-only', 'missing-host', 'same-job', 'source-probe'])
def test_recomposition_cli_requires_paired_source_checkout_and_retained_original(tmp_path, mode):
    fixture = Path(__file__).with_name('fixtures') / 'consumer_inno_compile.py'
    arguments = ['--compiler', 'must-not-run.exe', '--output', str(tmp_path / 'output'),
                 '--receipt', str(tmp_path / 'result.json'), '--native-inputs', '{}']
    if mode != 'checkout-only':
        arguments += ['--application-source', '9' * 40]
    if mode != 'source-only':
        arguments += ['--application-checkout', str(tmp_path / 'must-not-read')]
    if mode in {'source-only', 'checkout-only', 'source-probe'}:
        arguments += ['--retained-host', '{}']
    if mode == 'same-job': arguments += ['--complete-host', 'must-not-read.json']
    if mode == 'source-probe': arguments += ['--native-path-probe']
    result = subprocess.run([sys.executable, '-I', '-S', '-B', str(fixture), *arguments],
        cwd=tmp_path, capture_output=True, text=True, timeout=20)
    assert result.returncode == 2
    assert not list(tmp_path.iterdir())
