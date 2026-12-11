"""Compile the Inno installer on a disposable hosted Windows runner.

No Setup, application, service or trust change is executed. Compilation results
do not qualify installation. Native composition reads selected original artifacts.
Ordinary source checks retain the x64 shell and shared bootstrap. An explicit
native selection composes one target from original bootstrap/client artifacts;
it never rebuilds the client or claims installed acceptance.
Complete composition uses a same-job sealed host or the proved host scope of a
retained original, an original native client and a hash-selected
Microsoft standalone WebView runtime; no installer executes.
The explicit source-path probe reads the retained client only and never compiles
or executes native code. Its result cannot identify a historical installer path.
"""
from __future__ import annotations

import argparse
import base64
import ctypes
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import tomllib
from urllib.request import urlopen

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / 'scripts'))
from package_consumer_bootstrap import bootstrap as verify_bootstrap, build, digest
from package_consumer_inno import compose


class WebviewSignatureError(ValueError):
    def __init__(self, facts):
        super().__init__('Standalone WebView2 signature verification failed; inspect its finite result.')
        self.facts = facts


def webview_signature(executable):
    """Use inbox PowerShell's own modules and retain only closed failure facts."""
    powershell = Path(os.environ['WINDIR']) / 'System32/WindowsPowerShell/v1.0/powershell.exe'
    environment = {key: item for key, item in os.environ.items()
                   if key.upper() not in {'GH_TOKEN', 'GITHUB_TOKEN', 'PSMODULEPATH'}}
    environment['AMPLIFIER_WEBVIEW_INPUT'] = str(executable)
    command = "$ErrorActionPreference = 'Stop'; try { " \
        "$s = Get-AuthenticodeSignature -LiteralPath $env:AMPLIFIER_WEBVIEW_INPUT; " \
        "@{signature=[string]$s.Status;publisher=[string]$s.SignerCertificate.Subject} | ConvertTo-Json -Compress " \
        "} catch { @{errorId=[string]$_.FullyQualifiedErrorId;category=[string]$_.CategoryInfo.Category;" \
        "exceptionType=$_.Exception.GetType().FullName;hresult=$_.Exception.HResult} | ConvertTo-Json -Compress; exit 1 }"
    facts = {'stage': 'webview2-signature', 'timeoutSeconds': 60}
    try:
        checked = subprocess.run([str(powershell), '-NoProfile', '-NonInteractive', '-Command', command],
            capture_output=True, text=True, encoding='utf-8', errors='replace', timeout=60, env=environment)
    except subprocess.TimeoutExpired:
        raise WebviewSignatureError({**facts, 'outcome': 'timeout'}) from None
    except OSError as error:
        raise WebviewSignatureError({**facts, 'outcome': 'command-unavailable',
                                     'errno': error.errno, 'winerror': getattr(error, 'winerror', None)}) from None
    facts.update(returnCode=checked.returncode, stdoutBytes=len(checked.stdout.encode('utf-8')),
                 stderrBytes=len(checked.stderr.encode('utf-8')))
    try:
        if facts['stdoutBytes'] > 16384:
            raise ValueError('Bounded signature output required.')
        signature = json.loads(checked.stdout)
        if not isinstance(signature, dict):
            raise ValueError('Expected signature facts.')
    except ValueError:
        raise WebviewSignatureError({**facts, 'outcome': 'invalid-output'}) from None
    if checked.returncode:
        # No message, stack, path, subject or arbitrary stdout/stderr is retained.
        for name in ('errorId', 'category', 'exceptionType'):
            value = signature.get(name)
            if isinstance(value, str) and re.fullmatch(r'[A-Za-z0-9_.:,\-]{1,160}', value):
                facts[name] = value
        if type(signature.get('hresult')) is int and -(2 ** 31) <= signature['hresult'] < 2 ** 31:
            facts['hresult'] = signature['hresult']
        raise WebviewSignatureError({**facts, 'outcome': 'command-failed'})
    status = signature.get('signature')
    if isinstance(status, str) and status in {'Valid', 'UnknownError', 'NotSigned', 'HashMismatch', 'NotTrusted',
                  'NotSupportedFileFormat', 'Incompatible'}:
        facts['signature'] = status
    microsoft = isinstance(signature.get('publisher'), str) and bool(
        re.search(r'(^|,\s*)O=Microsoft Corporation(,|$)', signature['publisher']))
    if set(signature) != {'signature', 'publisher'} or status != 'Valid' or not microsoft:
        raise WebviewSignatureError({**facts, 'outcome': 'signature-refused', 'microsoftPublisher': microsoft})
    return signature


def webview_selection(value, target):
    architecture = 'X64' if target == 'windows-x86_64' else 'ARM64'
    if (not isinstance(value, dict) or set(value) != {'downloadUrl', 'sha256', 'bytes'}
            or not isinstance(value['downloadUrl'], str)
            or not re.fullmatch(r'https://msedge\.sf\.dl\.delivery\.mp\.microsoft\.com/'
                r'filestreamingservice/files/[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}/'
                + f'MicrosoftEdgeWebView2RuntimeInstaller{architecture}\\.exe', value['downloadUrl'])
            or not isinstance(value['sha256'], str) or not re.fullmatch('[a-f0-9]{64}', value['sha256'])
            or type(value['bytes']) is not int or not 0 < value['bytes'] <= 1024 ** 3):
        raise ValueError('Select the exact standalone Microsoft WebView2 runtime for this target.')
    return value


def offline_webview(value, work, target):
    """Acquire once on the producer; installation uses only the included bytes."""
    from package_consumer_inno import WEBVIEW_OFFLINE_URLS
    value = webview_selection(value, target)
    executable = work / 'MicrosoftEdgeWebView2RuntimeInstaller.exe'
    with urlopen(value['downloadUrl'], timeout=60) as response, executable.open('xb') as output:
        if response.geturl() != value['downloadUrl']:
            raise ValueError('The selected standalone WebView2 download redirected.')
        received = 0
        while block := response.read(min(1024 * 1024, value['bytes'] - received + 1)):
            received += len(block)
            if received > value['bytes']:
                raise ValueError('The standalone WebView2 download exceeded its selected size.')
            output.write(block)
    if executable.stat().st_size != value['bytes'] or digest(executable) != value['sha256']:
        raise ValueError('The standalone WebView2 bytes differ from the selected original.')
    signature = webview_signature(executable)
    receipt = {'schema_version': 1, 'product': 'microsoft-edge-webview2-standalone',
               'target': target, **signature, 'url': WEBVIEW_OFFLINE_URLS[target],
               'bytes': value['bytes'], 'sha256': value['sha256']}
    manifest = work / 'webview2-standalone.json'
    manifest.write_text(json.dumps(receipt, sort_keys=True) + '\n', encoding='utf-8')
    return executable, manifest, {**receipt, 'downloadUrl': value['downloadUrl']}


def native_inputs(text, work, *, github=None, source_path_only=False, complete=False, verified_webview=None):
    """Acquire exact successful originals through the existing artifact reader."""
    from consumer_release_handoff import Github, SOURCE, extract_artifact, run_selection, validate_run
    from package_consumer_desktop import _client_metadata
    from amplifier_web.consumer_bundles import _object
    if len(text.encode()) > 16 * 1024:
        raise ValueError('Choose bounded original native installer inputs.')
    value = json.loads(text, object_pairs_hook=_object)
    if source_path_only and complete:
        raise ValueError('A source-path observation cannot compose an installer.')
    if verified_webview is not None and not complete:
        raise ValueError('Only complete composition can reuse its verified offline WebView2 input.')
    client_only = source_path_only or complete
    keys = ({'target', 'client', 'desktop'} if source_path_only else
            {'target', 'client', 'webview2'} if complete else {'target', 'bootstrap', 'client'})
    if (not isinstance(value, dict) or set(value) != keys
            or value['target'] not in {'windows-x86_64', 'windows-aarch64'}):
        raise ValueError('Select one Windows target and its bootstrap/client originals.')
    if complete:
        webview_selection(value['webview2'], value['target'])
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
    for chosen in ([value['client']] if client_only else [value['bootstrap'], value['client']]):
        run_selection(chosen)
        if type(chosen.get('artifactId')) is not int or chosen['artifactId'] < 1:
            raise ValueError('Select the exact original artifact ID.')
        if client_only and (not isinstance(chosen.get('transportSha256'), str)
                or not re.fullmatch('[a-f0-9]{64}', chosen['transportSha256'])):
            raise ValueError('Select the exact retained client transport digest.')
    github = github or Github()
    origins = {}
    for name, repository, workflow in (
            ('bootstrap', 'microsoft/amplifier-unified', 'windows-private-shell.yml'),
            ('client', 'bkrabach/amplifier-client-windows', 'build.yml')):
        if client_only and name == 'bootstrap':
            continue
        chosen = value[name]
        item = github.json(f'repos/{repository}/actions/artifacts/{chosen["artifactId"]}')
        if (item.get('id') != chosen['artifactId'] or item.get('expired') is not False
                or str(item.get('workflow_run', {}).get('id')) != chosen['runId']
                or item.get('workflow_run', {}).get('head_sha') != chosen['source']
                or (name == 'bootstrap' and item.get('name') != 'online-bootstrap')
                or (client_only and item.get('digest') != 'sha256:' + chosen['transportSha256'])):
            raise ValueError('The selected artifact differs from its original run/source.')
        origins[name] = github.artifact(repository, chosen, workflows=[workflow],
            name=item['name'], destination=work / name)
        if origins[name]['artifactId'] != chosen['artifactId']:
            raise ValueError('The selected original artifact changed.')
        if client_only and origins[name].get('transportSha256') != chosen['transportSha256']:
            raise ValueError('The acquired native client transport changed.')
    archive, receipt = None, value.get('desktop')
    if not client_only:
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
    if complete:
        if verified_webview is None:
            prerequisite, prerequisite_manifest, origin = offline_webview(value['webview2'], work, value['target'])
        else:
            prerequisite, prerequisite_manifest, origin = verified_webview
            if (origin.get('target') != value['target']
                    or any(origin.get(key) != value['webview2'][key] for key in ('downloadUrl', 'sha256', 'bytes'))
                    or digest(prerequisite) != origin['sha256']
                    or json.loads(prerequisite_manifest.read_bytes()) !=
                       {key: item for key, item in origin.items() if key != 'downloadUrl'}):
                raise ValueError('The reused offline WebView2 input differs from its verified original.')
        arguments.update(prerequisite=prerequisite, prerequisite_manifest=prerequisite_manifest)
        origins['webview2'] = origin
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


HOST_STEPS = (
    'Materialize native wheels and seal the complete payload',
    'Confirm Windows runtime coverage excludes unsupported platform tools',
    'Record selected Windows acceptance scope',
    'Check the sealed Windows Work worker without installing a service',
    'Compose the complete Inno installer from the qualified local host',
    'Retain exact candidate assets and finite producer evidence',
)


def retained_host_run(chosen, github):
    """Admit proved host scope from success or a later composition-only failure."""
    from consumer_release_handoff import UNIFIED
    base = f'repos/{UNIFIED}/actions'
    run = github.json(f'{base}/runs/{chosen["runId"]}')
    if (str(run.get('id')) != chosen['runId'] or run.get('run_attempt') != chosen['attempt']
            or run.get('head_sha') != chosen['source'] or run.get('event') != 'workflow_dispatch'
            or run.get('repository', {}).get('full_name') != UNIFIED
            or run.get('head_repository', {}).get('full_name') != UNIFIED
            or run.get('path') != '.github/workflows/consumer-host-candidates.yml'
            or run.get('status') != 'completed' or run.get('conclusion') not in {'success', 'failure'}):
        raise ValueError('Select the exact completed original host producer and attempt.')
    listing = github.json(f'{base}/runs/{chosen["runId"]}/attempts/{chosen["attempt"]}/jobs?per_page=100')
    jobs = listing.get('jobs', [])
    if (not jobs or len(jobs) > 100 or listing.get('total_count') != len(jobs)
            or len({job.get('id') for job in jobs}) != len(jobs)
            or any(str(job.get('run_id')) != chosen['runId'] or job.get('run_attempt') != chosen['attempt']
                   or job.get('head_sha') != chosen['source'] or job.get('status') != 'completed'
                   or job.get('conclusion') not in {'success', 'skipped', 'failure'} for job in jobs)):
        raise ValueError('The original host attempt has incomplete or changed job evidence.')
    selected = [job for job in jobs if job.get('id') == chosen['jobId']]
    if (len(selected) != 1 or not selected[0].get('name', '').startswith(f'native ({chosen["target"]}, ')
            or selected[0].get('conclusion') != run['conclusion']
            or any(job['conclusion'] == 'failure' and job['id'] != chosen['jobId'] for job in jobs)):
        raise ValueError('Only the selected native composition job may have failed.')
    for name in ('prepare-candidate', 'freeze-windows'):
        matches = [job for job in jobs if job.get('name') == name]
        if len(matches) != 1 or matches[0]['conclusion'] != 'success':
            raise ValueError('Original application preparation and frozen Windows inputs must have passed.')
    steps = selected[0].get('steps', [])
    required = []
    for name in HOST_STEPS:
        matches = [step for step in steps if step.get('name') == name]
        expected = {'success'}
        if name == HOST_STEPS[4]:
            expected = {'failure'} if run['conclusion'] == 'failure' else {'success', 'skipped'}
        elif name == HOST_STEPS[2]:
            # Native-only production may omit installed acceptance. The sealed
            # host and Work worker remain required; no installed journey is claimed.
            expected = {'success', 'skipped'}
        if (len(matches) != 1 or matches[0].get('status') != 'completed'
                or matches[0].get('conclusion') not in expected or type(matches[0].get('number')) is not int):
            raise ValueError('The original sealed host, worker and composition step outcomes do not match.')
        required.append(matches[0])
    numbers = [step['number'] for step in required]
    if (numbers != sorted(set(numbers))
            or any(step.get('conclusion') not in {'success', 'skipped'}
                   and step.get('name') != HOST_STEPS[4] for step in steps)):
        raise ValueError('The original has another failure or changed host/worker/composition ordering.')
    return {'scope': 'sealed-host-only', 'repository': UNIFIED, 'runId': chosen['runId'],
            'attempt': chosen['attempt'], 'source': chosen['source'], 'workflow': run['path'],
            'jobId': chosen['jobId'], 'originalConclusion': run['conclusion'],
            'originalJobs': [{key: job[key] for key in ('id', 'name', 'conclusion')} for job in jobs],
            'passedSteps': [step['name'] for step in required if step['conclusion'] == 'success'],
            'originalNativeSteps': [{key: step.get(key) for key in ('number', 'name', 'status', 'conclusion')}
                                    for step in steps],
            'nativeInstallQualified': False}


def retained_host_inputs(text, work, *, github=None):
    """Read one exact retained host without changing global successful-run rules."""
    from amplifier_web.consumer_bundles import _object
    from consumer_release_handoff import Github, MAX_ARTIFACT, extract_artifact, run_selection
    if len(text.encode('utf-8')) > 16 * 1024:
        raise ValueError('Choose bounded retained host input.')
    chosen = json.loads(text, object_pairs_hook=_object)
    keys = {'runId', 'attempt', 'source', 'target', 'version', 'jobId', 'artifactId', 'bytes',
            'transportSha256', 'candidateSha256', 'archiveSha256', 'manifestSha256'}
    if (not isinstance(chosen, dict) or set(chosen) != keys
            or chosen['target'] not in {'windows-x86_64', 'windows-aarch64'}
            or not isinstance(chosen['version'], str) or not re.fullmatch(r'\d+\.\d+\.\d+', chosen['version'])
            or any(type(chosen[key]) is not int or chosen[key] < 1 for key in ('jobId', 'artifactId', 'bytes'))
            or chosen['bytes'] > MAX_ARTIFACT
            or any(not isinstance(chosen[key], str) or not re.fullmatch('[a-f0-9]{64}', chosen[key])
                   for key in ('transportSha256', 'candidateSha256', 'archiveSha256', 'manifestSha256'))):
        raise ValueError('Select the exact retained host, original artifact and immutable checksums.')
    run_selection(chosen)
    github = github or Github()
    proof = retained_host_run(chosen, github)
    base = f'repos/{proof["repository"]}/actions'
    item = github.json(f'{base}/artifacts/{chosen["artifactId"]}')
    if (item.get('id') != chosen['artifactId'] or item.get('expired') is not False
            or item.get('name') != 'consumer-host-' + chosen['target']
            or item.get('size_in_bytes') != chosen['bytes']
            or item.get('digest') != 'sha256:' + chosen['transportSha256']
            or str(item.get('workflow_run', {}).get('id')) != chosen['runId']
            or item.get('workflow_run', {}).get('head_sha') != chosen['source']):
        raise ValueError('The retained host artifact differs from its selected original.')
    archive = work / 'host.transport.zip'
    with archive.open('xb') as outgoing:
        subprocess.run(['gh', 'api', f'{base}/artifacts/{chosen["artifactId"]}/zip'],
                       stdout=outgoing, check=True, timeout=600)
    if archive.stat().st_size != chosen['bytes'] or digest(archive) != chosen['transportSha256']:
        raise ValueError('The original host transport bytes changed.')
    folder = work / 'host'
    extract_artifact(archive, folder)
    arguments, identity, graph = verify_retained_host(folder, chosen)
    proof.update(artifact=item['name'], artifactId=chosen['artifactId'], bytes=chosen['bytes'],
                 transportSha256=chosen['transportSha256'], candidateSha256=chosen['candidateSha256'],
                 host=identity, componentGraph=graph)
    return arguments, identity, proof


def verify_retained_host(folder, chosen):
    """Read the unchanged original candidate/graph at its acquired local path."""
    from amplifier_web.consumer_bundles import _object, _regular
    from consumer_release_handoff import qualify_native
    candidate = folder / 'candidate.json'
    if _regular(candidate).st_size > 64 * 1024 or digest(candidate) != chosen['candidateSha256']:
        raise ValueError('The original host candidate receipt changed.')
    # Actions source identifies the producer. Its hash-bound original candidate
    # identifies the application, which a later producer may package unchanged.
    original = json.loads(candidate.read_bytes(), object_pairs_hook=_object)
    source = original.get('source') if isinstance(original, dict) else None
    if not isinstance(source, str) or not re.fullmatch('[a-f0-9]{40}', source):
        raise ValueError('The original host candidate has no exact application source.')
    host, graph = qualify_native(folder, source=source, version=chosen['version'], target=chosen['target'])
    if host.get('sha256') != chosen['archiveSha256'] or host.get('manifestSha256') != chosen['manifestSha256']:
        raise ValueError('The original host archive or manifest selection changed.')
    # The candidate's path belongs to its original runner. Keep that receipt
    # unchanged and map only the separately bound local archive for composition.
    payload = folder / 'archive' / f'amplifier-unified-{chosen["version"]}-{chosen["target"]}.zip'
    _regular(payload)
    if digest(payload) != chosen['archiveSha256']:
        raise ValueError('The retained sealed host archive changed.')
    identity = {key: host[key] for key in ('source', 'version', 'target', 'sha256', 'manifestSha256')}
    return {'host_archive': payload, 'host_archive_sha256': host['sha256'],
            'host_manifest_sha256': host['manifestSha256']}, identity, graph


def verify_bootstrap_source(host, *, github=None):
    """An old source stamp requires its actual original bootstrap input bytes."""
    from consumer_release_handoff import Github, UNIFIED
    from package_consumer_bootstrap import MODULES
    github = github or Github()
    paths = ['scripts/package_consumer_bootstrap.py', 'LICENSE', 'pyproject.toml',
             *(f'amplifier_web/{name}.py' for name in MODULES)]
    bindings = {}
    for path in paths:
        item = github.json(f'repos/{UNIFIED}/contents/{path}?ref={host["source"]}')
        if (item.get('path') != path or item.get('encoding') != 'base64'
                or type(item.get('size')) is not int or not 0 < item['size'] <= 1024 * 1024):
            raise ValueError('Expected the bounded original bootstrap source input.')
        raw = base64.b64decode(item['content'])
        git_sha = hashlib.sha1(b'blob ' + str(len(raw)).encode() + b'\0' + raw).hexdigest()
        if len(raw) != item['size'] or item.get('sha') != git_sha:
            raise ValueError('The original bootstrap source blob changed.')
        normalized = raw.decode('utf-8').replace('\r\n', '\n').replace('\r', '\n')
        if path == 'pyproject.toml':
            if tomllib.loads(normalized)['project']['version'] != host['version']:
                raise ValueError('The retained host version differs from its original bootstrap source.')
        elif normalized != (ROOT / path).read_text(encoding='utf-8'):
            raise ValueError('Current bootstrap inputs differ from the original host source; do not restamp them.')
        bindings[path] = {'gitBlob': git_sha, 'sha256': hashlib.sha256(raw).hexdigest()}
    return bindings


def application_checkout_identity(checkout, source, version=None):
    """Keep a corrected application separate from the fixture and old runtime."""
    if not isinstance(source, str) or not re.fullmatch('[a-f0-9]{40}', source):
        raise ValueError('Select the exact corrected application source.')
    checkout = Path(checkout)
    if checkout.is_symlink() or not checkout.is_dir():
        raise ValueError('Use the selected clean application checkout.')
    repository = subprocess.check_output(['git', 'rev-parse', '--show-toplevel'], cwd=checkout, text=True).strip()
    head = subprocess.check_output(['git', 'rev-parse', 'HEAD'], cwd=checkout, text=True).strip()
    dirty = subprocess.check_output(['git', 'status', '--porcelain'], cwd=checkout, text=True)
    actual_version = tomllib.loads((checkout / 'pyproject.toml').read_text())['project']['version']
    if (Path(repository).resolve() != checkout.resolve() or head != source or dirty
            or not isinstance(actual_version, str) or not re.fullmatch(r'\d+\.\d+\.\d+', actual_version)
            or version is not None and actual_version != version):
        raise ValueError('The corrected application checkout/source/version changed.')
    return checkout.resolve()


def published_application(version, source, destination, *, github=None):
    """Reuse the published common bytes; rebuilding changes wheel provenance."""
    from amplifier_web.release_channels import fetch
    from consumer_release_handoff import Github, MAX_ARTIFACT, UNIFIED
    github = github or Github()
    tag = 'v' + version
    release = github.json(f'repos/{UNIFIED}/releases/tags/{tag}')
    commit = github.json(f'repos/{UNIFIED}/commits/{tag}')
    name = f'amplifier-application-{version}.zip'
    url = f'https://github.com/{UNIFIED}/releases/download/{tag}/{name}'
    assets = release.get('assets')
    if (release.get('tag_name') != tag or release.get('draft') is not False
            or release.get('prerelease') is not False or commit.get('sha') != source
            or type(release.get('id')) is not int or not isinstance(assets, list) or len(assets) > 100):
        raise ValueError('The published application tag differs from the selected source.')
    selected = [item for item in assets if item.get('name') == name]
    if len(selected) != 1:
        raise ValueError('Select the exact published common application archive.')
    item = selected[0]
    if (type(item.get('id')) is not int or item.get('browser_download_url') != url
            or type(item.get('size')) is not int or not 0 < item['size'] <= MAX_ARTIFACT
            or not isinstance(item.get('digest'), str)
            or not re.fullmatch(r'sha256:[a-f0-9]{64}', item['digest'])):
        raise ValueError('The published common application asset has no exact byte binding.')
    artifact = {'url': url, 'size': item['size'], 'sha256': item['digest'][7:]}
    fetch(artifact, destination)
    return {'releaseId': release['id'], 'assetId': item['id'], 'tag': tag, 'source': source, **artifact}


def recompose_retained_application(folder, original, application_checkout, application_source, work, evidence):
    """Compose the published application with the unchanged original runtime."""
    from amplifier_web.consumer_bundles import _object, _regular
    from consumer_release_handoff import MAX_ARTIFACT, UNIFIED
    folder, work, evidence = Path(folder), Path(work), Path(evidence)
    old = original['host']
    checkout = application_checkout_identity(application_checkout, application_source)
    version = tomllib.loads((checkout / 'pyproject.toml').read_text())['project']['version']

    def read(path):
        if _regular(path).st_size > 64 * 1024:
            raise ValueError('The retained composition receipt is too large.')
        return json.loads(path.read_bytes(), object_pairs_hook=_object)

    candidate_path = folder / 'candidate.json'
    candidate = read(candidate_path)
    selected = read(folder / 'composition' / 'inputs.json')
    if (digest(candidate_path) != original['candidateSha256']
            or candidate.get('source') != old['source']
            or candidate.get('version') != old['version'] or candidate.get('target') != old['target']
            or not isinstance(selected, dict)
            or set(selected) != {'application', 'runtime', 'completeManifestSha256'}
            or candidate.get('composition') != selected
            or selected['completeManifestSha256'] != old['manifestSha256']):
        raise ValueError('The retained runtime is not bound to its original candidate.')
    runtime = selected['runtime']
    if (not isinstance(runtime, dict) or set(runtime) != {'name', 'sha256', 'size', 'inputSha256'}
            or runtime['name'] != f'amplifier-runtime-{old["version"]}-{old["target"]}.zip'
            or type(runtime['size']) is not int or not 0 < runtime['size'] <= MAX_ARTIFACT
            or any(not isinstance(runtime[key], str) or not re.fullmatch('[a-f0-9]{64}', runtime[key])
                   for key in ('sha256', 'inputSha256'))):
        raise ValueError('Select the exact original runtime archive and input closure.')
    runtime_path = folder / 'composition' / runtime['name']
    if _regular(runtime_path).st_size != runtime['size'] or digest(runtime_path) != runtime['sha256']:
        raise ValueError('The retained runtime archive changed.')
    work.mkdir(parents=True, exist_ok=False)
    evidence.mkdir(parents=True, exist_ok=False)
    proof = {'schemaVersion': 1, 'status': 'preparing', 'applicationSource': application_source,
             'runtimeOriginal': {'source': old['source'], 'version': old['version'], 'runId': original['runId'],
                                 'attempt': original['attempt'], 'candidateSha256': original['candidateSha256'],
                                 'originalConclusion': original['originalConclusion'], **runtime},
             'runtimeRebuilt': False, 'applicationRebuilt': False,
             'published': False, 'sequenceScope': 'private-local-only',
             'nativeInstallQualified': False, 'commands': []}
    environment = {key: value for key, value in os.environ.items()
                   if key.upper() not in {'GH_TOKEN', 'GITHUB_TOKEN'}}
    environment.update(UV_OFFLINE='1', UV_PYTHON_DOWNLOADS='never')

    def command(name, arguments, *, result=False):
        log = evidence / (name + '.log')
        row = {'name': name, 'arguments': list(map(str, arguments))}
        proof['commands'].append(row)
        started = time.monotonic()
        try:
            with log.open('x', encoding='utf-8') as stream:
                completed = subprocess.run(row['arguments'], cwd=checkout, env=environment,
                                           stdout=stream, stderr=subprocess.STDOUT, timeout=900, check=True)
            row['exitCode'] = completed.returncode
        finally:
            row['elapsedSeconds'] = round(time.monotonic() - started, 3)
            if log.exists():
                row['log'] = {'name': log.name, 'sha256': digest(log), 'size': log.stat().st_size}
        if result:
            if log.stat().st_size > 2 * 1024 * 1024:
                raise ValueError('The composition result exceeds its finite log bound.')
            return json.loads(log.read_text(encoding='utf-8').splitlines()[-1], object_pairs_hook=_object)

    try:
        # Isolated Python ignores PYTHONUTF8; repository text is UTF-8 on Windows too.
        python = [sys.executable, '-I', '-X', 'utf8', '-B']
        target = old['target']
        distribution = work / 'dist'
        distribution.mkdir()
        application = distribution / f'amplifier-application-{version}.zip'
        proof['applicationOriginal'] = published_application(version, application_source, application)
        # Keep the actual finite contracts even if composition refuses their pairing.
        from amplifier_web import consumer_composition
        package, descriptor = consumer_composition._application_archive(application)
        with package:
            if descriptor['version'] != version or descriptor['revision'] != application_source:
                raise ValueError('The published application descriptor differs from its selected source.')
            proof['application'] = {'name': application.name, 'sha256': digest(application),
                                    'size': application.stat().st_size,
                                    'descriptorSha256': hashlib.sha256(package.read(consumer_composition.APPLICATION)).hexdigest(),
                                    'contract': descriptor['contract']}
        _, runtime_manifest = consumer_composition._read_runtime_manifest(runtime_path)
        proof['runtimeContract'] = runtime_manifest['composition']['applicationContract']
        composition = python + [checkout / 'scripts/package_consumer_composition.py']
        prefix = f'https://github.com/{UNIFIED}/releases/download/v{version}/'
        runtime_prefix = f'https://github.com/{UNIFIED}/releases/download/v{old["version"]}/'
        prepared = command('release', composition + ['release', '--application', application,
            '--runtime', runtime_path, '--runtime-input-sha256', runtime['inputSha256'],
            '--application-url', prefix + application.name, '--runtime-url', runtime_prefix + runtime['name'],
            '--manifest-url', prefix + f'amplifier-unified-{version}-{target}.manifest.json',
            '--sequence', '1', '--output', work / 'composition'], result=True)
        if (prepared.get('revision') != application_source or prepared.get('version') != version
                or prepared.get('target') != target or prepared.get('runtimeRebuilt') is not False):
            raise ValueError('The corrected composition changed its selected inputs.')
        command('compose', composition + ['compose', '--application', application, '--runtime', runtime_path,
            '--manifest', prepared['manifest']['path'], '--recipe', prepared['recipe']['path'],
            '--output', work / 'host'])
        sealed = command('seal', python + [checkout / 'scripts/package_consumer_archive.py',
            '--host', work / 'host', '--manifest-sha256', prepared['manifest']['sha256'],
            '--target', target, '--output', work / 'archive'], result=True)
        arguments, host = complete_host_inputs_value(sealed)
        if (host['source'] != application_source or host['version'] != version or host['target'] != target
                or host['manifestSha256'] != prepared['manifest']['sha256']):
            raise ValueError('The corrected sealed host differs from its selected application.')
        application_checkout_identity(checkout, application_source, version)
        for path in (Path(sealed['manifest']), Path(prepared['recipe']['path'])):
            shutil.copyfile(path, evidence / path.name)
        proof.update(status='prepared', host=host, composition=prepared)
        return arguments, host, proof
    finally:
        if proof['status'] == 'preparing':
            proof['status'] = 'failed'
        with (evidence / 'recomposition.json').open('x', encoding='utf-8') as stream:
            json.dump(proof, stream, sort_keys=True)
            stream.write('\n')


def complete_host_inputs(path):
    """Read this job's candidate; the composer verifies its full ZIP inventory."""
    from amplifier_web.consumer_bundles import _object, _regular
    path = Path(path)
    if _regular(path).st_size > 64 * 1024:
        raise ValueError('Choose the finite local host candidate receipt.')
    candidate = json.loads(path.read_bytes(), object_pairs_hook=_object)
    return complete_host_inputs_value(candidate)


def complete_host_inputs_value(candidate):
    from amplifier_web.consumer_bundles import _regular
    from consumer_release_handoff import SOURCE
    if (not isinstance(candidate, dict) or candidate.get('target') not in {'windows-x86_64', 'windows-aarch64'}
            or not isinstance(candidate.get('source'), str) or not SOURCE.fullmatch(candidate['source'])
            or not isinstance(candidate.get('version'), str) or not candidate['version']
            or not isinstance(candidate.get('archive'), str) or not Path(candidate['archive']).is_absolute()
            or any(not isinstance(candidate.get(key), str) or not re.fullmatch('[a-f0-9]{64}', candidate[key])
                   for key in ('sha256', 'manifestSha256'))):
        raise ValueError('Choose the exact locally sealed Windows host and both checksums.')
    archive = Path(candidate['archive'])
    _regular(archive)
    host = {key: candidate[key] for key in ('source', 'version', 'target', 'sha256', 'manifestSha256')}
    return {'host_archive': archive, 'host_archive_sha256': host['sha256'],
            'host_manifest_sha256': host['manifestSha256']}, host


def retain_originals(output, archive, bootstrap, compiled, *, host=None):
    """Copy the selected compiled bytes and unchanged typed receipts."""
    archive, output = Path(archive), Path(output)
    installer = Path(compiled['file'])
    target = compiled.get('target')
    kind = 'windows-inno-complete-installer' if host is not None else 'windows-inno-online-bootstrap'
    if (compiled.get('kind') != kind
            or target not in {'windows-x86_64', 'windows-aarch64'} or compiled.get('compiled') is not True
            or compiled.get('nativeInstallQualified') is not False
            or any(compiled.get(key) != bootstrap.get(key) for key in ('source', 'version'))
            or compiled.get('bootstrapSha256') != bootstrap.get('sha256')
            or archive.name != 'amplifier-unified-bootstrap.pyz'
            or installer.name != f"AmplifierSetup-{bootstrap['version']}-{target}.exe"):
        raise ValueError('Retain the exact original installer and its shared bootstrap.')
    if host is not None and (compiled.get('host') != host or host.get('target') != target
            or compiled.get('includesApplication') is not True
            or compiled.get('desktop', {}).get('target') != target
            or compiled.get('webview2', {}).get('target') != target
            or compiled.get('webview2', {}).get('product') != 'microsoft-edge-webview2-standalone'):
        raise ValueError('Retain the complete installer bound to the sealed host and offline native inputs.')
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


def run(compiler, receipt, output, *, native=None, complete_host=None, retained_host=None, baseline_client=None,
        application_source=None, application_checkout=None):
    if (sys.platform != 'win32' or os.environ.get('GITHUB_ACTIONS') != 'true'
            or os.environ.get('RUNNER_ENVIRONMENT') != 'github-hosted'):
        raise ValueError('This source compilation check requires a disposable hosted Windows runner.')
    compiler, receipt, output = Path(compiler), Path(receipt), Path(output)
    if not compiler.is_file() or compiler.is_symlink() or receipt.exists() or output.exists():
        raise ValueError('Choose the installed compiler and a new result file.')
    if complete_host is not None and retained_host is not None:
        raise ValueError('Choose either the same-job host or one retained original host.')
    if baseline_client is not None and retained_host is None:
        raise ValueError('An optional baseline client requires the same retained host composition.')
    if ((application_source is None) != (application_checkout is None)
            or application_source is not None and retained_host is None):
        raise ValueError('A corrected application needs its exact checkout and a retained runtime original.')
    if (complete_host is not None or retained_host is not None) and not native:
        raise ValueError('Complete composition requires the selected original native app and offline WebView2.')
    source = subprocess.check_output(['git', 'rev-parse', 'HEAD'], cwd=ROOT, text=True).strip()
    version = tomllib.loads((ROOT / 'pyproject.toml').read_text())['project']['version']
    if application_source is not None:
        application_checkout = application_checkout_identity(application_checkout, application_source)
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
            host = None
            artifact_tokens = {}
            targets = ('windows-x86_64', 'windows-aarch64')
            if complete_host is not None or retained_host is not None:
                if retained_host is not None:
                    host_arguments, host, original = retained_host_inputs(retained_host, work)
                    result['retainedHost'] = original
                    if application_source is not None:
                        host_arguments, host, corrected = recompose_retained_application(
                            host_arguments['host_archive'].parent.parent, original,
                            application_checkout, application_source, work / 'corrected-application',
                            receipt.with_name(receipt.stem + '-recomposition'))
                        result['applicationRecomposition'] = corrected
                    else:
                        result['bootstrapInputs'] = verify_bootstrap_source(host)
                    bootstrap_source, bootstrap_version = host['source'], host['version']
                else:
                    host_arguments, host = complete_host_inputs(complete_host)
                    result['hostCandidate'] = {'sha256': digest(Path(complete_host)), 'host': host}
                    bootstrap_source, bootstrap_version = source, version
                target, _, _, arguments, origins = native_inputs(native, work, complete=True)
                result['originalInputs'] = origins
                if target != host['target']:
                    raise ValueError('The sealed host and original native app must have the same target.')
                arguments.update(host_arguments)
                targets = (target,)
                archive = work / 'amplifier-unified-bootstrap.pyz'
                bootstrap = build(archive, version=bootstrap_version, source=bootstrap_source,
                                  **({'root': application_checkout} if application_source is not None else {}))
                result['bootstrapSource'] = bootstrap_source
                result['version'] = bootstrap_version
                # Cross-repository acquisition is over; do not pass its token to
                # the compiler or any other child process.
                artifact_tokens = {key: value for key, value in os.environ.items()
                                   if key.upper() in {'GH_TOKEN', 'GITHUB_TOKEN'}}
                for key in artifact_tokens:
                    os.environ.pop(key)
            elif native:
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
                    result['retained'] = retain_originals(output, archive, bootstrap, compiled, host=host)
            if baseline_client is not None:
                # Preserve the first target's original even if acquiring or
                # composing the fixture-bearing baseline later fails.
                from amplifier_web.consumer_bundles import _object
                if len(baseline_client.encode('utf-8')) > 8 * 1024:
                    raise ValueError('Choose one bounded baseline client original.')
                baseline = json.loads(baseline_client, object_pairs_hook=_object)
                if (not isinstance(baseline, dict)
                        or set(baseline) != {'runId', 'attempt', 'source', 'artifactId', 'transportSha256'}):
                    raise ValueError('Choose the exact baseline client original and transport checksum.')
                offline = origins['webview2']
                selected = {'target': host['target'], 'client': baseline,
                            'webview2': {key: offline[key] for key in ('downloadUrl', 'sha256', 'bytes')}}
                baseline_work = work / 'baseline-native'; baseline_work.mkdir()
                os.environ.update(artifact_tokens)
                try:
                    _, _, _, baseline_arguments, baseline_origins = native_inputs(
                        json.dumps(selected), baseline_work, complete=True,
                        verified_webview=(arguments['prerequisite'], arguments['prerequisite_manifest'], offline))
                finally:
                    for key in artifact_tokens:
                        os.environ.pop(key, None)
                result['baselineInputs'] = baseline_origins
                baseline_arguments.update(host_arguments)
                baseline_compiled = compose(archive=archive, archive_sha256=bootstrap['sha256'],
                    target=host['target'], output=work / 'baseline-complete', compiler=compiler, **baseline_arguments)
                if digest(compiler) != result['compilerSha256']:
                    raise ValueError('The selected Inno compiler changed during baseline composition.')
                result['baselineCompiled'] = {'target': host['target'], 'sha256': baseline_compiled['sha256'],
                    'size': Path(baseline_compiled['file']).stat().st_size, 'nativeInstallQualified': False}
                result['baselineRetained'] = retain_originals(output / 'baseline', archive, bootstrap,
                                                              baseline_compiled, host=host)
            if digest(compiler) != result['compilerSha256']:
                raise ValueError('The selected Inno compiler changed during the check.')
        result['ok'] = True
    except WebviewSignatureError as error:
        result['failure'] = error.facts
        raise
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
    parser.add_argument('--complete-host', type=Path, help='Same-job sealed candidate.json; native inputs select the client and offline WebView2')
    parser.add_argument('--retained-host', help='Exact original sealed-host scope selection JSON; no host materialization')
    parser.add_argument('--baseline-client', help='Optional exact baseline client original for the same retained host')
    parser.add_argument('--application-source', help='Exact corrected application source; reuse only the retained runtime')
    parser.add_argument('--application-checkout', type=Path, help='Clean checkout of that exact corrected application')
    args = parser.parse_args()
    if args.native_path_probe:
        if (not args.native or args.compiler or args.output or args.complete_host or args.retained_host
                or args.baseline_client or args.application_source or args.application_checkout):
            parser.error('Source-path mode requires only --native-inputs and --receipt.')
        raise SystemExit(0 if run_source_path_probe(args.receipt, args.native)['ok'] else 1)
    if not args.compiler or not args.output:
        parser.error('Compilation requires --compiler and --output.')
    if args.complete_host and args.retained_host:
        parser.error('Choose only one complete host input.')
    if args.baseline_client and not args.retained_host:
        parser.error('Baseline composition requires --retained-host.')
    if (bool(args.application_source) != (args.application_checkout is not None)
            or args.application_source and not args.retained_host):
        parser.error('Corrected application composition requires its exact source, checkout and --retained-host.')
    if (args.complete_host or args.retained_host) and not args.native:
        parser.error('Complete composition requires --native-inputs.')
    run(args.compiler, args.receipt, args.output, native=args.native,
        complete_host=args.complete_host, retained_host=args.retained_host, baseline_client=args.baseline_client,
        application_source=args.application_source, application_checkout=args.application_checkout)
