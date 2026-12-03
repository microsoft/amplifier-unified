"""Compile the Inno installer on a disposable hosted Windows runner.

No Setup, application, service or trust change is executed. Compilation results
do not qualify installation. Native composition reads selected original artifacts.
Ordinary source checks retain the x64 shell and shared bootstrap. An explicit
native selection composes one target from original bootstrap/client artifacts;
it never rebuilds the client or claims installed acceptance.
The explicit source-path probe reads the retained client only and never compiles
or executes native code. Its result cannot identify a historical installer path.
"""
from __future__ import annotations

import argparse
import ctypes
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import tomllib

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / 'scripts'))
from package_consumer_bootstrap import bootstrap as verify_bootstrap, build, digest
from package_consumer_inno import compose


def native_inputs(text, work, *, github=None, source_path_only=False):
    """Acquire exact successful originals through the existing artifact reader."""
    from consumer_release_handoff import Github, SOURCE, extract_artifact, run_selection, validate_run
    from package_consumer_desktop import _client_metadata
    from amplifier_web.consumer_bundles import _object
    if len(text.encode()) > 16 * 1024:
        raise ValueError('Choose bounded original native installer inputs.')
    value = json.loads(text, object_pairs_hook=_object)
    keys = {'target', 'client', 'desktop'} if source_path_only else {'target', 'bootstrap', 'client'}
    if (not isinstance(value, dict) or set(value) != keys
            or value['target'] not in {'windows-x86_64', 'windows-aarch64'}):
        raise ValueError('Select one Windows target and its bootstrap/client originals.')
    if source_path_only:
        from amplifier_web.windows_consumer_desktop import _version
        desktop = value['desktop']
        if (not isinstance(desktop, dict)
                or set(desktop) != {'source', 'version', 'target', 'manifestSha256', 'entrypoint'}
                or not isinstance(desktop['source'], str) or not SOURCE.fullmatch(desktop['source'])
                or _version(desktop['version']) is None or desktop['target'] != value['target']
                or desktop['entrypoint'] != 'Amplifier.exe'
                or not isinstance(desktop['manifestSha256'], str)
                or not re.fullmatch('[a-f0-9]{64}', desktop['manifestSha256'])):
            raise ValueError('Select the exact original native desktop inventory.')
    for chosen in ([value['client']] if source_path_only else [value['bootstrap'], value['client']]):
        run_selection(chosen)
        if type(chosen.get('artifactId')) is not int or chosen['artifactId'] < 1:
            raise ValueError('Select the exact original artifact ID.')
        if source_path_only and (not isinstance(chosen.get('transportSha256'), str)
                or not re.fullmatch('[a-f0-9]{64}', chosen['transportSha256'])):
            raise ValueError('Select the exact retained client transport digest.')
    github = github or Github()
    origins = {}
    for name, repository, workflow in (
            ('bootstrap', 'microsoft/amplifier-unified', 'windows-private-shell.yml'),
            ('client', 'bkrabach/amplifier-client-windows', 'build.yml')):
        if source_path_only and name == 'bootstrap':
            continue
        chosen = value[name]
        item = github.json(f'repos/{repository}/actions/artifacts/{chosen["artifactId"]}')
        if (item.get('id') != chosen['artifactId'] or item.get('expired') is not False
                or str(item.get('workflow_run', {}).get('id')) != chosen['runId']
                or item.get('workflow_run', {}).get('head_sha') != chosen['source']
                or (name == 'bootstrap' and item.get('name') != 'online-bootstrap')
                or (source_path_only and item.get('digest') != 'sha256:' + chosen['transportSha256'])):
            raise ValueError('The selected artifact differs from its original run/source.')
        origins[name] = github.artifact(repository, chosen, workflows=[workflow],
            name=item['name'], destination=work / name)
        if origins[name]['artifactId'] != chosen['artifactId']:
            raise ValueError('The selected original artifact changed.')
        if source_path_only and origins[name].get('transportSha256') != chosen['transportSha256']:
            raise ValueError('The acquired native client transport changed.')
    archive, receipt = None, value.get('desktop')
    if not source_path_only:
        folder = work / 'bootstrap' / 'online-bootstrap'
        archive = folder / 'amplifier-unified-bootstrap.pyz'
        receipt = json.loads((folder / 'bootstrap-receipt.json').read_bytes())
        metadata = verify_bootstrap(archive, receipt['sha256'])
        if (metadata['source'] != value['bootstrap']['source']
                or any(receipt.get(key) != metadata[key] for key in ('source', 'version'))):
            raise ValueError('The retained bootstrap differs from its selected source.')
    client = work / 'client'
    manifest = client / 'client-manifest.json'
    metadata = _client_metadata(manifest, value['target'])
    chosen = value['client']
    origins['client']['checkoutSource'] = metadata['source']
    if metadata['source'] != chosen['source']:
        # Ordinary PR checkout builds the merge commit; the Actions run names
        # its head. Keep both identities and accept only the identical source
        # tree with that exact head as the merge's second parent.
        repository = 'bkrabach/amplifier-client-windows'
        run = github.json(f'repos/{repository}/actions/runs/{chosen["runId"]}')
        validate_run(run, chosen, repository=repository, workflows=['build.yml'])
        checkout = github.json(f'repos/{repository}/git/commits/{metadata["source"]}')
        head = github.json(f'repos/{repository}/git/commits/{chosen["source"]}')
        parents = checkout.get('parents', [])
        tree = checkout.get('tree', {}).get('sha')
        if (run.get('event') != 'pull_request' or checkout.get('sha') != metadata['source']
                or head.get('sha') != chosen['source'] or len(parents) != 2
                or parents[1].get('sha') != chosen['source']
                or not isinstance(tree, str) or not SOURCE.fullmatch(tree)
                or tree != head.get('tree', {}).get('sha')):
            raise ValueError('The retained native client differs from its selected source.')
        origins['client']['checkoutTree'] = tree
    archives = list(client.glob('*.zip'))
    if len(archives) != 1:
        raise ValueError('Select the original native client archive.')
    tree = work / 'native-client'
    extract_artifact(archives[0], tree)
    arguments = {'client': tree, 'client_manifest': manifest,
                 'prerequisite': client / 'MicrosoftEdgeWebview2Setup.exe',
                 'prerequisite_manifest': client / 'webview2-manifest.json'}
    return value['target'], archive, receipt, arguments, origins


def path_reasons(value):
    """Closed facts about supplied spelling, never its names or path text."""
    from amplifier_web.windows_files import _component, _RESERVED
    if not isinstance(value, str):
        return ['nontext']
    text = value.replace('/', '\\')
    text = text[3:] if re.match(r'^[A-Za-z]:\\', text) else text
    reasons = set()
    for part in text.split('\\'):
        try:
            _component(part)
        except ValueError:
            if not part: reasons.add('empty')
            if part in {'.', '..'}: reasons.add('dot')
            if len(part.encode('utf-16-le')) // 2 > 255: reasons.add('too-long')
            if part.endswith(('.', ' ')): reasons.add('trailing')
            if _RESERVED.fullmatch(part.split('.')[0].rstrip(' ')): reasons.add('reserved')
            if '~' in part: reasons.add('alias-marker')
            if any(char in part for char in '<>:"/\\|?*'): reasons.add('forbidden')
            if any(ord(char) < 32 for char in part): reasons.add('control')
    return sorted(reasons)


def directory_identity(first, second):
    """Observe only: an OS alias must name the same non-reparse directory."""
    for path in (Path(first), Path(second)):
        for component in (*reversed(path.parents), path):
            info = component.lstat()
            if not stat.S_ISDIR(info.st_mode) or getattr(info, 'st_file_attributes', 0) & 0x400:
                raise ValueError('The diagnostic directory contains a link or reparse point.')
    left, right = Path(first).stat(), Path(second).stat()
    return bool(left.st_ino and (left.st_dev, left.st_ino) == (right.st_dev, right.st_ino))


def win32_path(name, value=None):
    """Read ordinary Win32 TEMP or an existing name spelling; no policy writes."""
    kernel = ctypes.WinDLL('kernel32', use_last_error=True)
    buffer = ctypes.create_unicode_buffer(32768)
    if name == 'GetTempPathW' and value is None:
        call = kernel.GetTempPathW
        call.argtypes = [ctypes.c_uint32, ctypes.c_wchar_p]
        call.restype = ctypes.c_uint32
        size = call(len(buffer), buffer)
    elif name in {'GetShortPathNameW', 'GetLongPathNameW'} and value is not None:
        call = getattr(kernel, name)
        call.argtypes = [ctypes.c_wchar_p, ctypes.c_wchar_p, ctypes.c_uint32]
        call.restype = ctypes.c_uint32
        size = call(str(value), buffer, len(buffer))
    else:
        raise ValueError('Choose only the read-only diagnostic path calls.')
    if not size:
        raise ctypes.WinError(ctypes.get_last_error())
    if size >= len(buffer):
        raise ValueError('The diagnostic path exceeded its read boundary.')
    return Path(buffer.value)


def source_case(role, path, checksum, target, source_info):
    from amplifier_web.update_diagnostics import exception_facts
    if role not in {'canonical-long', 'inherited-temp', 'win32-temp', 'system-short-path',
                    'expanded-canonical', 'expanded-short', 'canonical-recheck'}:
        raise ValueError('Unknown source-path diagnostic role.')
    result = {'role': role, 'pathRole': 'native-source',
              'lexicalReasons': path_reasons(str(Path(path) / 'client-manifest.json'))}
    try:
        selected, _, _ = source_info(path, checksum, target)
        result.update(status='accepted', selection=selected)
    except (OSError, ValueError) as error:
        result.update(status='refused', error=exception_facts(error))
    return result


def run_source_path_probe(receipt, native, *, github=None):
    """Deliberate read-only reproduction, not the failed installer's original path."""
    from importlib.util import spec_from_file_location, module_from_spec
    from amplifier_web.update_diagnostics import exception_facts
    from amplifier_web.windows_consumer_desktop import source_info
    from package_consumer_inno import _desktop
    if (sys.platform != 'win32' or os.environ.get('GITHUB_ACTIONS') != 'true'
            or os.environ.get('RUNNER_ENVIRONMENT') != 'github-hosted'):
        raise ValueError('The source-path probe requires a disposable hosted Windows runner.')
    if 'CONSUMER_QUALIFICATION_OPENAI_API_KEY' in os.environ:
        raise ValueError('The source-path probe must not receive a model credential.')
    receipt = Path(receipt)
    if receipt.exists():
        raise ValueError('Use a new finite diagnostic receipt.')
    result = {'schemaVersion': 1, 'source': subprocess.check_output(
        ['git', 'rev-parse', 'HEAD'], cwd=ROOT, text=True).strip(),
        'scope': 'deliberate native-source path reproduction; not the original installer input',
        'innoTemporaryPathObserved': False, 'setupExecuted': False,
        'nativeExecuted': False, 'nativeInstallQualified': False, 'modelCredentialUsed': False,
        'cases': [], 'ok': False, 'phase': 'temporary-root'}
    work_path = native_path = None
    try:
        spec = spec_from_file_location('inno_probe_paths', ROOT / 'tests/fixtures/manual_app_handoff_native.py')
        helper = module_from_spec(spec); spec.loader.exec_module(helper)
        canonical = helper.canonical_temp()
        inherited, win_temp = Path(os.environ['TEMP']), win32_path('GetTempPathW')
        result['temporaryRoots'] = {
            'inherited': {'identityEqual': directory_identity(inherited, canonical),
                          'lexicalReasons': path_reasons(str(inherited).rstrip('\\/'))},
            'win32': {'identityEqual': directory_identity(win_temp, canonical),
                      'lexicalReasons': path_reasons(str(win_temp).rstrip('\\/'))}}
        runner_temp = os.environ.get('RUNNER_TEMP')
        if not runner_temp or not Path(runner_temp).is_absolute():
            raise ValueError('Choose the existing hosted artifact staging directory.')
        with tempfile.TemporaryDirectory(prefix='amplifier-source-inputs-', dir=runner_temp) as work:
            work_path = Path(work)
            result['phase'] = 'original-client'
            target, _, expected, arguments, origins = native_inputs(
                native, work_path, github=github, source_path_only=True)
            result['originalInputs'] = origins
            # Artifact authentication is not inherited by a test program.
            os.environ.pop('GH_TOKEN', None)
            os.environ.pop('GITHUB_TOKEN', None)
            with tempfile.TemporaryDirectory(prefix='amplifier-native-path-', dir=canonical) as temp:
                native_path = Path(temp)
                result['phase'] = 'canonical-inventory'
                selected, _ = _desktop(**arguments, output=native_path, target=target)
                if selected != expected:
                    raise ValueError('The staged native inventory differs from the selected original.')
                result['selection'] = selected
                folder = native_path / 'native'
                def observe(role, path):
                    value = source_case(role, path, selected['manifestSha256'], target, source_info)
                    result['cases'].append(value)
                    return value
                first = observe('canonical-long', folder)
                if first.get('selection') != selected:
                    raise ValueError('The unchanged long-path native source did not pass.')
                result['phase'] = 'temporary-spellings'
                for role, parent in (('inherited-temp', inherited), ('win32-temp', win_temp)):
                    path = parent / native_path.name / 'native'
                    if directory_identity(parent, canonical) and directory_identity(path, folder):
                        observe(role, path)
                    else:
                        result['cases'].append({'role': role, 'pathRole': 'native-source', 'status': 'different-root'})
                result['phase'] = 'system-short-path'
                short = win32_path('GetShortPathNameW', folder)
                same = directory_identity(short, folder)
                result['shortAlias'] = {'identityEqual': same, 'reparseAbsent': True,
                                        'hasAliasMarker': 'alias-marker' in path_reasons(str(short))}
                if not same:
                    raise ValueError('The system short name did not identify the same owned directory.')
                if short == folder or not result['shortAlias']['hasAliasMarker']:
                    result['outcome'] = 'alias-unavailable'
                else:
                    alias = observe('system-short-path', short)
                    result['deliberateRefusalReproduced'] = (alias['status'] == 'refused'
                        and alias.get('error', {}).get('errorType') == 'ValueError'
                        and alias.get('error', {}).get('failureLocation', '').startswith(
                            'amplifier_web.windows_files:_component:'))
                    result['outcome'] = 'reproduced' if result['deliberateRefusalReproduced'] else 'unexpected-alias-result'
                    result['phase'] = 'long-path-spellings'
                    for role, spelling in (('expanded-canonical', folder), ('expanded-short', short)):
                        expanded = win32_path('GetLongPathNameW', spelling)
                        same = directory_identity(expanded, folder)
                        if not same:
                            raise ValueError('The expanded name changed the owned native directory.')
                        checked = observe(role, expanded)
                        checked.update(identityEqual=True, reparseAbsent=True)
                        if checked.get('selection') != selected:
                            raise ValueError('The expanded native source did not preserve its inventory.')
                    result['longPathExpansionQualified'] = True
                result['phase'] = 'canonical-recheck'
                last = observe('canonical-recheck', folder)
                result['inventoryUnchanged'] = last.get('selection') == selected
                result['ok'] = (result.get('deliberateRefusalReproduced', False)
                    and result.get('longPathExpansionQualified', False) and result['inventoryUnchanged'])
    except (OSError, ValueError, RuntimeError, AssertionError, subprocess.SubprocessError) as error:
        result['error'] = exception_facts(error)
        result['ok'] = False
    finally:
        os.environ.pop('GH_TOKEN', None)
        os.environ.pop('GITHUB_TOKEN', None)
        result['cleanup'] = {'artifactWorkspaceRemoved': work_path is None or not work_path.exists(),
                             'nativeWorkspaceRemoved': native_path is None or not native_path.exists()}
        result['ok'] = result['ok'] and all(result['cleanup'].values())
        receipt.parent.mkdir(parents=True, exist_ok=True)
        with receipt.open('x', encoding='utf-8') as output:
            json.dump(result, output, sort_keys=True); output.write('\n')
    return result


def retain_originals(output, archive, bootstrap, compiled):
    """Copy the selected compiled bytes and unchanged typed receipts."""
    archive, output = Path(archive), Path(output)
    installer = Path(compiled['file'])
    target = compiled.get('target')
    if (compiled.get('kind') != 'windows-inno-online-bootstrap'
            or target not in {'windows-x86_64', 'windows-aarch64'} or compiled.get('compiled') is not True
            or compiled.get('nativeInstallQualified') is not False
            or any(compiled.get(key) != bootstrap.get(key) for key in ('source', 'version'))
            or compiled.get('bootstrapSha256') != bootstrap.get('sha256')
            or archive.name != 'amplifier-unified-bootstrap.pyz'
            or installer.name != f"AmplifierSetup-{bootstrap['version']}-{target}.exe"):
        raise ValueError('Retain the exact original installer and its shared bootstrap.')
    for path, expected in ((archive, bootstrap['sha256']), (installer, compiled['sha256'])):
        if path.is_symlink() or not path.is_file() or digest(path) != expected:
            raise ValueError('Original online installer bytes changed before retention.')
    output.mkdir(parents=True, exist_ok=False)
    retained = []
    for path, expected in ((archive, bootstrap['sha256']), (installer, compiled['sha256'])):
        saved = output / path.name
        shutil.copyfile(path, saved)
        if digest(saved) != expected:
            raise ValueError('Retained online installer bytes differ from their original receipt.')
        retained.append({'file': saved.name, 'sha256': expected, 'size': saved.stat().st_size})
    for name, value in (('bootstrap-receipt.json', bootstrap), (target + '-receipt.json', compiled)):
        with (output / name).open('x', encoding='utf-8') as stream:
            json.dump(value, stream, sort_keys=True)
            stream.write('\n')
    return retained


def run(compiler, receipt, output, *, native=None):
    if (sys.platform != 'win32' or os.environ.get('GITHUB_ACTIONS') != 'true'
            or os.environ.get('RUNNER_ENVIRONMENT') != 'github-hosted'):
        raise ValueError('This source compilation check requires a disposable hosted Windows runner.')
    compiler, receipt, output = Path(compiler), Path(receipt), Path(output)
    if not compiler.is_file() or compiler.is_symlink() or receipt.exists() or output.exists():
        raise ValueError('Choose the installed compiler and a new result file.')
    source = subprocess.check_output(['git', 'rev-parse', 'HEAD'], cwd=ROOT, text=True).strip()
    version = tomllib.loads((ROOT / 'pyproject.toml').read_text())['project']['version']
    result = {'schemaVersion': 1, 'source': source, 'version': version,
              'compilerSha256': digest(compiler), 'compiled': [],
              'setupExecuted': False, 'nativeInstallQualified': False, 'ok': False}
    try:
        runner_temp = os.environ.get('RUNNER_TEMP')
        if not runner_temp or not Path(runner_temp).is_absolute():
            raise ValueError('Hosted Inno compilation requires an absolute RUNNER_TEMP folder.')
        # The account's default TEMP may contain RUNNER~1, which the native
        # package reader correctly refuses. Use the runner's staging folder.
        with tempfile.TemporaryDirectory(prefix='amplifier-inno-', dir=runner_temp) as temporary:
            work = Path(temporary)
            arguments = {}
            targets = ('windows-x86_64', 'windows-aarch64')
            if native:
                target, archive, bootstrap, arguments, origins = native_inputs(native, work)
                targets = (target,)
                result['originalInputs'] = origins
                result['bootstrapSource'] = bootstrap['source']
                result['version'] = bootstrap['version']
            else:
                archive = work / 'amplifier-unified-bootstrap.pyz'
                bootstrap = build(archive, version=version, source=source)
            result['bootstrapSha256'] = bootstrap['sha256']
            for target in targets:
                compiled = compose(archive=archive, archive_sha256=bootstrap['sha256'],
                    target=target, output=work / target, compiler=compiler, **arguments)
                result['compiled'].append({'target': target, 'sha256': compiled['sha256'],
                    'size': Path(compiled['file']).stat().st_size,
                    'scope': 'retained-original' if native or target == 'windows-x86_64' else 'compilation-only'})
                if digest(compiler) != result['compilerSha256']:
                    raise ValueError('The selected Inno compiler changed during the check.')
                if native or target == 'windows-x86_64':
                    result['retained'] = retain_originals(output, archive, bootstrap, compiled)
            if digest(compiler) != result['compilerSha256']:
                raise ValueError('The selected Inno compiler changed during the check.')
        result['ok'] = True
    finally:
        receipt.parent.mkdir(parents=True, exist_ok=True)
        with receipt.open('x', encoding='utf-8') as output:
            json.dump(result, output, sort_keys=True)
            output.write('\n')
    return result


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--compiler', type=Path)
    parser.add_argument('--receipt', type=Path, required=True)
    parser.add_argument('--output', type=Path)
    parser.add_argument('--native-path-probe', action='store_true', help='Read native source paths only; no compiler or installer')
    parser.add_argument('--native-inputs', dest='native', help='Exact target/bootstrap/client artifact selection JSON')
    args = parser.parse_args()
    if args.native_path_probe:
        if not args.native or args.compiler or args.output:
            parser.error('Source-path mode requires only --native-inputs and --receipt.')
        raise SystemExit(0 if run_source_path_probe(args.receipt, args.native)['ok'] else 1)
    if not args.compiler or not args.output:
        parser.error('Compilation requires --compiler and --output.')
    run(args.compiler, args.receipt, args.output, native=args.native)
