"""Retire unused complete application payloads, preserving their small receipts."""
from __future__ import annotations

import asyncio
import base64
from contextlib import ExitStack
import hashlib
import json
import logging
import os
from pathlib import Path
import re
import subprocess
import sys

from . import application_generations as generations, update_retention as retention

LOG = logging.getLogger(__name__)


def folders(home):
    home = Path(home)
    for root in (home / 'updates/a', home / 'updates/applications'):
        if not root.exists():
            continue
        if root.is_symlink() or root.resolve() != root.absolute():
            raise ValueError('Application storage is redirected')
        for entry in root.iterdir():
            if entry.is_symlink() or not entry.is_dir():
                continue
            if root.name == 'a' and re.fullmatch('[a-f0-9]{32}', entry.name):
                yield entry
            elif root.name == 'applications' and re.fullmatch('[a-f0-9]{40}', entry.name):
                for child in entry.iterdir():
                    if (re.fullmatch('[a-f0-9]{32}', child.name)
                            and child.is_dir() and not child.is_symlink()):
                        yield child


def _read(path, limit=4 * 1024 * 1024):
    from .consumer_bundles import _regular
    if _regular(path).st_size > limit:
        raise ValueError('Application receipt exceeds its bound')
    return path.read_bytes()


def candidate(home, folder):
    from .consumer_updates import validate_delivery
    receipt = folder / 'validated.json'
    staged = not os.path.lexists(receipt)
    if staged:
        receipt = folder / 'selection.json'
    raw = _read(receipt)
    value = json.loads(raw)
    if staged and (set(value) != {'schema', 'revision', 'generation', 'version', 'consumerBundle'} or value['schema'] != 1):
        raise ValueError('Invalid staged application ownership')
    if (not isinstance(value, dict)
            or generations.directory(home, value['revision'], value['generation']) != folder
            or folder.name != value['generation']):
        raise ValueError('Application generation identity changed')
    item = {'kind': 'generation', 'home': str(home), 'folder': str(folder), 'generation': value['generation'],
            'revision': value['revision'], 'version': value['version'],
            'witnesses': [[str(receipt), hashlib.sha256(raw).hexdigest()]]}
    delivery = value.get('consumerBundle')
    if isinstance(delivery, dict):
        validate_delivery(delivery, version=value['version'], target=delivery.get('target'))
        item.update(delivery=delivery, path=str(folder / 'payload'))
    else:
        from .app_component_graph import digest, validate_graph
        if digest(validate_graph(value.get('componentGraph'))) != value.get('componentDigest'):
            raise ValueError('Application package qualification changed')
        item.update(installation=value['installation'], path=str(folder / 'tools/amplifier-unified'),
                    artifact=value.get('artifact'))
    return item


def _same_receipts(item):
    from .consumer_setup_operations import MAX_RECORD_BYTES
    limit = MAX_RECORD_BYTES if item.get('kind') == 'repair' else 4 * 1024 * 1024
    return all(hashlib.sha256(_read(Path(path), limit)).hexdigest() == digest
               for path, digest in item['witnesses'])


def inspect_payload(item):
    from .consumer_bundles import validate_bundle, _digest
    from .storage_cleanup_measure import measure
    if not _same_receipts(item):
        raise ValueError('Application qualification changed')
    path = Path(item['path'])
    if path.resolve() != path.absolute() or path.is_symlink():
        raise ValueError('Application storage is redirected')
    if item.get('archive'):
        if _digest(path) != item['archive']:
            raise ValueError('Application archive differs from its selection')
    elif item.get('repairSnapshot'):
        from .consumer_bundles import repair_snapshot
        if repair_snapshot(path, expected_sha256=item['delivery']['manifestSha256'],
                           target=item['delivery']['target']) != item['repairSnapshot']:
            raise ValueError('The saved repair backup changed')
    elif item.get('delivery'):
        manifest = validate_bundle(path, expected_sha256=item['delivery']['manifestSha256'],
                                   target=item['delivery']['target'])
        if manifest['source'] != item['revision'] or manifest['version'] != item['version']:
            raise ValueError('Application payload differs from its qualification')
    else:
        from .runtime_environment_retention import inspect_environment
        identity = generations.bootstrap_identity(path)
        if identity['digest'] != item['installation']['digest']:
            raise ValueError('Application installation identity changed')
        inspect_environment(path, windows_interpreters=os.name == 'nt')
    if item.get('inode'):
        info = path.stat()
        if [info.st_dev, info.st_ino] != item['inode']:
            raise ValueError('The previous installation was replaced')
    if item.get('delivery') and not item.get('archive') and item['kind'] == 'generation':
        from .deployment import write_private
        manifest = _read(path / 'bundle.json', 16 * 1024 * 1024)
        if hashlib.sha256(manifest).hexdigest() != item['delivery']['manifestSha256'] or not _same_receipts(item):
            raise ValueError('Application inventory or ownership changed')
        # Small original evidence survives removal. This isolated inspection is
        # outside host admission; no full manifest copy belongs in its lock.
        write_private(Path(item['folder']) / 'bundle.manifest.json', manifest, owned_root=item['home'])
    result = measure([str(path)], seconds=90)
    if item.get('archive'):
        result['archiveSha256'] = item['archive']
    return result


def _own_windows_pids():
    """WTS provides SIDs without opening protected system-process tokens."""
    import ctypes as C
    from ctypes import wintypes as W
    from .windows_files import current_process_sid
    class Process(C.Structure):
        _fields_ = [('session', W.DWORD), ('pid', W.DWORD),
                    ('name', W.LPWSTR), ('sid', C.c_void_p)]
    api, security = C.WinDLL('wtsapi32', use_last_error=True), C.WinDLL('advapi32', use_last_error=True)
    kernel = C.WinDLL('kernel32', use_last_error=True)
    api.WTSEnumerateProcessesW.argtypes = [W.HANDLE, W.DWORD, W.DWORD,
                                          C.POINTER(C.POINTER(Process)), C.POINTER(W.DWORD)]
    api.WTSEnumerateProcessesW.restype = W.BOOL
    api.WTSFreeMemory.argtypes = [C.c_void_p]
    security.ConvertSidToStringSidW.argtypes = [C.c_void_p, C.POINTER(W.LPWSTR)]
    security.ConvertSidToStringSidW.restype = W.BOOL
    kernel.LocalFree.argtypes = [C.c_void_p]
    kernel.LocalFree.restype = C.c_void_p
    rows, count, own = C.POINTER(Process)(), W.DWORD(), current_process_sid()
    if not api.WTSEnumerateProcessesW(None, 0, 1, C.byref(rows), C.byref(count)):
        raise C.WinError(C.get_last_error())
    found = []
    try:
        if count.value > 65536:
            raise ValueError('Process inspection exceeds its bound')
        for row in rows[:count.value]:
            if not row.sid:  # No user-account SID is reported for system/idle pseudo-processes.
                continue
            value = W.LPWSTR()
            if not security.ConvertSidToStringSidW(row.sid, C.byref(value)):
                raise C.WinError(C.get_last_error())
            try:
                if value.value == own:
                    found.append(row.pid)
            finally:
                kernel.LocalFree(C.cast(value, C.c_void_p))
        if os.getpid() not in found:
            raise ValueError('Current-account process enumeration is incomplete')
        return found
    finally:
        api.WTSFreeMemory(rows)


_WINDOWS_PROCESSES = r"""
$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'
$env:PSModulePath = "$PSHOME\Modules"
[Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false)
$wanted = @(__PIDS__)
$answer = @()
$missing = @()
$seen = @()
try {
    Import-Module "$PSHOME\Modules\CimCmdlets\CimCmdlets.psd1" -ErrorAction Stop
    $rows = @(CimCmdlets\Get-CimInstance -Namespace root/cimv2 -ClassName Win32_Process -OperationTimeoutSec 20)
}
catch {
    ConvertTo-Json -InputObject @{error='cim';code=$_.Exception.HResult} -Compress
    return
}
foreach ($p in $rows) {
    if ($wanted -contains $p.ProcessId) {
        $seen += [int]$p.ProcessId
        if (-not $p.ExecutablePath -or -not $p.CommandLine) {
            $missing += @{pid=$p.ProcessId;name=$p.Name;
                missingImage=(-not $p.ExecutablePath);missingCommand=(-not $p.CommandLine)}
            continue
        }
        $answer += $p.ExecutablePath
        $answer += $p.CommandLine
    }
}
ConvertTo-Json -InputObject @{values=$answer;missing=$missing;seen=$seen} -Depth 3 -Compress
"""


_EXITING_PROCESS_OPERATIONS = frozenset({
    'GetProcessTimes', 'QueryFullProcessImageNameW', 'NtQueryInformationProcess',
})
_EXITING_WINERRORS = frozenset({31, 299})
_EXITING_NTSTATUSES = frozenset({
    -1073741558, 0xC000010A,  # STATUS_PROCESS_IS_TERMINATING
    -2147483635, 0x8000000D,  # STATUS_PARTIAL_COPY
    -1073741819, 0xC0000005,  # STATUS_ACCESS_VIOLATION
})


def _maybe_exiting_process_error(error):
    operation = getattr(error, 'native_operation', None)
    if operation not in _EXITING_PROCESS_OPERATIONS:
        return False
    return (getattr(error, 'winerror', None) in _EXITING_WINERRORS
            or getattr(error, 'native_status', None) in _EXITING_NTSTATUSES)


def _windows_process_missing(value):
    from .windows_task_runtime import process
    if (not isinstance(value, dict) or type(value.get('pid')) is not int
            or not 0 < value['pid'] <= 0xffffffff or not isinstance(value.get('name'), str)
            or not re.fullmatch(r'[A-Za-z0-9_.()@+ -]{1,128}', value['name'])
            or any(type(value.get(key)) is not bool for key in ('missingImage', 'missingCommand'))
            or not (value['missingImage'] or value['missingCommand'])):
        raise ValueError('Process inspection is incomplete')
    try:
        with process(value['pid'], query_only=True, command_line=True) as actual:
            if actual is None:  # The native owner proved that this PID is gone.
                return []
            return [actual['image'], actual['commandLine']]
    except (OSError, ValueError) as error:
        if isinstance(error, OSError) and _maybe_exiting_process_error(error):
            # A process that exited between enumeration and metadata read can leave a
            # zombie handle whose metadata query fails with ERROR_GEN_FAILURE (31),
            # ERROR_PARTIAL_COPY (299), or STATUS_PROCESS_IS_TERMINATING/PARTIAL_COPY.
            # Escalate (never weaken) to a synchronized handle so only kernel-proven
            # exit (WaitForSingleObject == 0 or OpenProcess winerror=87) can omit the
            # PID; a recycled live PID returns its current image/command line, and any
            # refusal preserves the original error.
            try:
                with process(value['pid'], query_only=False, command_line=True) as verified:
                    if verified is None:
                        return []
                    return [verified['image'], verified['commandLine']]
            except (OSError, ValueError):
                pass
        detail = ''
        facts = {
            'stage': 'process-text',
            'processName': value['name'],
            'missingImage': value['missingImage'],
            'missingCommand': value['missingCommand'],
        }
        operation = getattr(error, 'native_operation', None)
        if operation in {'OpenProcess', 'GetProcessTimes', 'QueryFullProcessImageNameW',
                         'NtQueryInformationProcess', 'CloseHandle'}:
            detail = f' nativeOperation={operation}'
            facts['nativeOperation'] = operation
            for key, fact_key in (('winerror', 'winerror'), ('native_status', 'nativeStatus')):
                code = getattr(error, key, None)
                if type(code) is int:
                    detail += f' {key}={code}'
                    facts[fact_key] = code
        raised = ValueError('Owned Windows process inspection incomplete: '
            f"pid={value['pid']} name={value['name']} "
            f"missingImage={value['missingImage']} missingCommand={value['missingCommand']}{detail}")
        raised.diagnostic_facts = facts
        raise raised from None


def _windows_process_text(output, *, pids):
    if len(output) > 4 * 1024 * 1024:
        raise ValueError('Process inspection exceeds its bound')
    result = json.loads(output)
    if isinstance(result, dict):
        # Failed observation reports only bounded OS identity and missing-field
        # facts. Never surface command lines, environment or raw CIM messages.
        if (result.get('error') == 'cim' and type(result.get('code')) is int
                and -(2**31) <= result['code'] < 2**31):
            raised = ValueError(f"Windows CIM process inspection failed: code={result['code']}")
            raised.diagnostic_facts = {'stage': 'process-text', 'cimCode': result['code']}
            raise raised
    if not isinstance(result, dict) or set(result) != {'values', 'missing', 'seen'}:
        raise ValueError('Process inspection is incomplete')
    values, missing = result['values'], result['missing']
    if not isinstance(values, list) or any(not isinstance(value, str) for value in values):
        raise ValueError('Process inspection is incomplete')
    if not isinstance(missing, list) or len(missing) > 65536:
        raise ValueError('Process inspection is incomplete')
    seen = result['seen']
    if (not isinstance(seen, list) or len(seen) > 65536
            or any(type(pid) is not int or not 0 < pid <= 0xffffffff for pid in seen)
            or len(seen) != len(set(seen)) or not set(seen).issubset(pids)
            or any(not isinstance(row, dict) or row.get('pid') not in seen for row in missing)
            or len({row['pid'] for row in missing}) != len(missing)
            or len(values) != 2 * (len(seen) - len(missing))):
        raise ValueError('Process inspection is incomplete')
    # A missing CIM row is not exit proof. The native owner must observe that
    # selected PID too; only its own nonexistent-process result can omit it.
    missing.extend({'pid': pid, 'name': 'unreported', 'missingImage': True, 'missingCommand': True}
                   for pid in pids if pid not in seen)
    for value in missing:
        values.extend(_windows_process_missing(value))
    return '\n'.join(values)


def process_text():
    """Private observation only; incomplete process visibility defers removal."""
    if os.name != 'nt':
        return retention.process_references(Path('/'))
    from .windows_service import _powershell
    pids = _own_windows_pids()
    script = _WINDOWS_PROCESSES.replace('__PIDS__', ','.join(str(pid) for pid in pids))
    command = [_powershell(), '-NoLogo', '-NoProfile', '-NonInteractive', '-EncodedCommand',
               base64.b64encode(script.encode('utf-16-le')).decode('ascii')]
    result = subprocess.run(command, capture_output=True, timeout=30, check=True,
                            creationflags=subprocess.CREATE_NO_WINDOW)
    return _windows_process_text(result.stdout.decode('utf-8-sig'), pids=pids)


def process_references(paths):
    from . import update_retention as retention
    text = retention._norm_scan_text(process_text())
    return sorted(path for path in paths if retention._norm_scan_text(path) in text)


def _declaration_sources(value, *, is_yaml):
    """Yield string module sources from a mount plan or YAML settings document."""
    def _walk_plan(plan):
        if not isinstance(plan, dict):
            return
        for section in ('providers', 'tools', 'hooks'):
            rows = plan.get(section)
            if isinstance(rows, list):
                for row in rows:
                    if isinstance(row, dict) and isinstance(row.get('source'), str):
                        yield row['source']
        session = plan.get('session')
        if isinstance(session, dict):
            for row in session.values():
                if isinstance(row, dict) and 'module' in row and isinstance(row.get('source'), str):
                    yield row['source']
        spawn = plan.get('spawn')
        if isinstance(spawn, dict) and isinstance(spawn.get('tools'), list):
            for row in spawn['tools']:
                if isinstance(row, dict) and isinstance(row.get('source'), str):
                    yield row['source']
        agents = plan.get('agents')
        if isinstance(agents, dict):
            for agent in agents.values():
                if isinstance(agent, dict):
                    yield from _walk_plan(agent)

    yield from _walk_plan(value)
    if not is_yaml:
        return
    if isinstance(value.get('config'), dict):
        yield from _walk_plan(value['config'])
    if isinstance(value.get('overrides'), dict):
        for row in value['overrides'].values():
            if isinstance(row, dict) and isinstance(row.get('source'), str):
                yield row['source']
    if isinstance(value.get('sources'), dict):
        for group in value['sources'].values():
            if isinstance(group, dict):
                for source in group.values():
                    if isinstance(source, str):
                        yield source


def references(home, workspaces, paths):
    """One bounded settings/worker scan per maintenance batch, never per copy."""
    from .runtime_environment_retention import reference_snapshot
    protected = set()
    def match(value):
        folded = retention._norm_scan_text(value)
        protected.update(path for path in paths if retention._norm_scan_text(path) in folded)
    def inspect(path, text):
        if path.name in {'execution-suspension.json', 'control-state.json'}:
            from .execution_suspension import FIELD, decode_controls, decode_dedicated, validate, retained, packaged_folder
            saved = (
                decode_dedicated(text, path.parent.name)
                if path.name == 'execution-suspension.json'
                else validate(decode_controls(text).get(FIELD), path.parent.name)
            )
            if retained(saved):
                binding = saved['runtime']
                if binding.get('kind') == 'packaged':
                    match(str(packaged_folder(binding)))
                elif binding.get('kind') != 'generation':
                    raise ValueError('Unrecognized suspended runtime; storage retained')
            return  # Completed frames and arbitrary transcript strings retain nothing.
        try:
            value = json.loads(text)
        except ValueError:
            if path.suffix != '.yaml':
                match(text)
                return
            import yaml
            value = yaml.safe_load(text)
        pending = [value]
        while pending:
            row = pending.pop()
            if isinstance(row, dict):
                pending.extend(row.values())
            elif isinstance(row, list):
                pending.extend(row)
            elif isinstance(row, str):
                match(row)
        if path.name in {'configuration.json', 'effective-configuration.json'} or path.suffix == '.yaml':
            if value is None and path.suffix == '.yaml':
                return
            if not isinstance(value, dict):
                raise ValueError('Saved session configuration could not be verified')
            for source in _declaration_sources(value, is_yaml=path.suffix == '.yaml'):
                for resolved in retention.local_source_paths(source, workspaces):
                    match(resolved)
    processes = process_text()
    match(processes)
    snapshot = reference_snapshot(home, workspaces, process_text=processes, on_text=inspect,
                                  include_effective=True, include_execution=True)
    from .sandbox_environments import retained_engine_references
    engines = retained_engine_references(home)
    for prefix in engines['prefixes']:
        match(prefix)
    snapshot['witnesses'].extend(engines['witnesses'])
    return {**snapshot, 'protected': sorted(protected)}


def _blocked(manager, *, owned_lock=False):
    if retention.maintenance_blocked(manager, owned_lock=owned_lock):
        return True
    if os.name == 'nt':
        from . import windows_launcher_refresh as refresh
        if refresh.unfinished(manager.home):
            return True
        request = refresh.read_json(manager.home, refresh.REQUEST)
        if request and request.get('status') == 'open':
            return True
        recovery = refresh.read_json(manager.home, 'task-app-recovery.json')
        if recovery and recovery.get('status') not in {'acknowledged', 'restored'}:
            return True
    return False


async def _current(manager):
    from .consumer_updates import running_runtime
    from .app_updates import installed_target
    runtime = await asyncio.to_thread(running_runtime, manager.home)
    selected = await installed_target()
    bootstrap = Path(selected[3]['installation']).resolve()
    return {'runtime': str(runtime.folder if runtime else Path(sys.prefix).resolve()),
            'bootstrap': str(bootstrap), 'active': generations.active(manager.home)}


def _protected(item, current):
    selected = current['active']
    if (item.get('runtimeSelection') and selected
            and selected.get('generation') == item['generation']
            and ((selected.get('consumerBundle') or {}).get('recipe') or {}).get('runtime') == item['runtimeSelection']):
        return True  # The next app can reuse this exact selected runtime archive.
    if (item.get('archive') and isinstance(item.get('artifact'), dict)
            and selected and selected.get('generation') == item.get('generation')):
        return True  # Launcher refresh needs the active generation's release wheel until settled.
    path = Path(item['path'])
    return (Path(current['runtime']).is_relative_to(path)
            or Path(current['bootstrap']).is_relative_to(path)
            or bool(current['active'] and (current['active']['folder'] == path
                    or current['active']['prefix'].is_relative_to(path))))


def archives(item):
    folder = Path(item['folder'])
    if (item.get('delivery') or {}).get('kind') == 'composed':
        return []  # Original composition inputs belong to _downloads.
    if item.get('delivery'):
        path, sha = folder / 'host.zip', item['delivery']['sha256']
    elif isinstance(item.get('artifact'), dict):
        path, sha = Path(item['artifact']['path']), item['artifact']['sha256']
        if path.parent != folder:
            raise ValueError('Application archive is outside its generation')
    else:
        return []
    paths = [path]
    if item.get('delivery'):
        paths.append(Path(item['home']) / 'updates/consumer-downloads' / item['generation'] / 'host.zip')
    return [{**item, 'path': str(path), 'archive': sha} for path in paths if path.exists()]


def _is_reparse_or_link(path):
    if path.is_symlink():
        return True
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        return False
    return bool(getattr(info, 'st_file_attributes', 0) & 0x400)


def _launcher_backup_witnesses(home, refresh):
    return [[str(home / 'config/services' / name),
             hashlib.sha256(_read(home / 'config/services' / name)).hexdigest()]
            for name in (refresh.KEPT, refresh.JOURNAL)
            if (home / 'config/services' / name).exists()]


def _unrecorded_windows_backups(home, store, current, seen, suffix, refresh):
    """Discover self-verified orphaned `launcher-<version>-<8hex>` backups in `store`.

    Ownership criterion:
    - Direct child of the verified installation `store` matching
      `launcher-<semver>-<8hex>(?:-(?:[2-9]|[1-9][0-9]+))?` (never `launcher-not-used*`).
    - Real non-symlink, non-reparse directory whose resolved path equals its absolute path.
    - Disjoint from the active bootstrap, running runtime, and active app generation.
    - Embedded `launcher_facts(prefix)` matches its own folder name `<version>-<digest[:8]>`,
      and (when packaged) `bundle.json` declares `product == 'amplifier-unified'` matching
      `facts['version']` and `facts['revision']`.

    Yielding a candidate grants no deletion authority on its own: `reclaim()` still runs
    full `application-references`, `application-payload` (`validate_bundle` /
    `inspect_environment`), `application-processes`, admission locks, and retirement
    verification. Any OSError or verification mismatch on one sibling skips only that
    sibling so it can never abort cleanup of other valid backups.
    """
    try:
        if not store.is_dir() or _is_reparse_or_link(store):
            return
        entries = sorted(store.iterdir(), key=lambda p: p.name)
    except OSError:
        return
    name_re = re.compile(r'launcher-\d+\.\d+\.\d+-[a-f0-9]{8}' + suffix)
    active_paths = [Path(current['bootstrap']), Path(current['runtime'])]
    if current.get('active'):
        active_paths.extend((Path(current['active']['folder']), Path(current['active']['prefix'])))
    witnesses = _launcher_backup_witnesses(home, refresh)
    for entry in entries:
        if os.path.normcase(str(entry)) in seen:
            continue
        try:
            if (not name_re.fullmatch(entry.name) or _is_reparse_or_link(entry)
                    or not entry.is_dir() or entry.parent != store
                    or entry.resolve() != entry.absolute()):
                continue
            if any(active.is_relative_to(entry) for active in active_paths):
                continue
            packaged = (entry / 'bundle.json').is_file()
            prefix = entry / 'python' if packaged else entry
            facts = refresh.launcher_facts(prefix)
            if not facts.get('version') or not facts.get('identity'):
                continue
            expected = re.escape('launcher-' + facts['version'] + '-' + facts['identity']['digest'][:8])
            if not re.fullmatch(expected + suffix, entry.name):
                continue
            item = {'kind': 'launcher', 'path': str(entry), 'folder': str(entry),
                    'generation': hashlib.sha256(str(entry).encode()).hexdigest()[:32],
                    'installation': facts.get('identity'), 'version': facts['version'],
                    'revision': facts['revision'], 'witnesses': witnesses}
            if packaged:
                manifest = _read(entry / 'bundle.json', 16 * 1024 * 1024)
                value = json.loads(manifest)
                if (not isinstance(value, dict) or value.get('product') != 'amplifier-unified'
                        or value.get('version') != facts['version']
                        or value.get('source') != facts['revision']
                        or not isinstance(value.get('target'), str)):
                    continue
                item['delivery'] = {'manifestSha256': hashlib.sha256(manifest).hexdigest(), 'target': value['target']}
            yield item
        except (OSError, ValueError, KeyError, TypeError, IndexError):
            continue


def _windows_backups(home, current):
    from . import windows_launcher_refresh as refresh
    service = refresh.TaskService(home)
    if Path(service.launcher).resolve() != Path(current['bootstrap']):
        raise ValueError('The service launcher changed')
    store = Path(service.launcher).parent.parent.resolve()
    kept = refresh.read_json(home, refresh.KEPT) or {'schema': 1, 'paths': []}
    journal = refresh.read_json(home, refresh.JOURNAL)
    if kept.get('schema') != 1 or not isinstance(kept.get('paths'), list):
        raise ValueError('The application cleanup receipt is invalid')
    paths = list(kept['paths'])
    if journal:
        if journal.get('done') is not True:
            raise ValueError('The launcher replacement is not settled')
        if journal.get('previous'):
            paths.append(journal['previous'])
    suffix = r'(?:-(?:[2-9]|[1-9][0-9]+))?'
    adopted = (store / 'consumer-adoption.json').is_file() or (home / 'config/consumer-installation.json').is_file()
    seen = set()
    for raw in dict.fromkeys(paths):
        path = Path(raw)
        seen.add(os.path.normcase(str(path)))
        proof = kept.get('proofs', {}).get(raw)
        if proof is None and journal and journal.get('previous') == raw:
            proof = journal.get('setupBaseline')
        unused = isinstance(proof, dict) and proof.get('kind') == 'unused-launcher'
        name = r'launcher-not-used' if unused else r'launcher-\d+\.\d+\.\d+-[a-f0-9]{8}'
        if path.parent != store:
            if (adopted and not unused and not _is_reparse_or_link(path)
                    and path.resolve() == path.absolute()
                    and re.fullmatch(name + suffix, path.name)):
                # Pre-adoption backups live outside the packaged store; never delete
                # them here, and never let one legacy entry block reclaiming valid
                # backups inside `store`.
                continue
            raise ValueError('The previous launcher does not belong to this installation')
        if (_is_reparse_or_link(path)
                or path.resolve() != path.absolute() or not re.fullmatch(name + suffix, path.name)):
            raise ValueError('The previous launcher does not belong to this installation')
        if not path.exists():
            continue
        if unused and proof.get('unverified') is True:
            continue  # Known interrupted disposal, but no complete file proof.
        packaged = (path / 'bundle.json').exists()
        prefix = path / 'python' if packaged else path
        if proof and packaged:
            manifest = _read(path / 'bundle.json', 16 * 1024 * 1024)
            value = json.loads(manifest)
            if hashlib.sha256(manifest).hexdigest() != proof['manifestSha256']:
                raise ValueError('The repair backup manifest changed')
            facts = {'version': value['version'], 'revision': value['source']}
            pattern = re.escape('launcher-' + facts['version'] + '-') + '[a-f0-9]{8}'
        else:
            facts = refresh.launcher_facts(prefix)
            pattern = re.escape('launcher-' + facts['version'] + '-' + facts['identity']['digest'][:8])
        if unused:
            if not packaged and proof.get('installation') != facts['identity']:
                raise ValueError('The unused launcher identity changed')
            pattern = 'launcher-not-used'
        if not re.fullmatch(pattern + suffix, path.name):
            raise ValueError('The old launcher identity changed')
        witnesses = _launcher_backup_witnesses(home, refresh)
        item = {'kind': 'launcher', 'path': str(path), 'folder': str(path),
                'generation': hashlib.sha256(str(path).encode()).hexdigest()[:32],
                'installation': facts.get('identity'), 'version': facts['version'],
                'revision': facts['revision'], 'witnesses': witnesses}
        if packaged:
            manifest = _read(path / 'bundle.json', 16 * 1024 * 1024)
            value = json.loads(manifest)
            item['delivery'] = {'manifestSha256': hashlib.sha256(manifest).hexdigest(), 'target': value['target']}
            if proof:
                item['repairSnapshot'] = proof['snapshot']
        yield item
    yield from _unrecorded_windows_backups(home, store, current, seen, suffix, refresh)


def _repair_backups(home, current, *, manager=None):
    from . import consumer_installation as installation, consumer_setup_operations as operations
    installed = installation.record(home)
    root = Path(installed['root'])
    path = root / operations.RECORD
    if not path.exists():
        return
    latest = operations.read(path)
    if latest.get('phase') not in {'ready', 'installed', 'rolled-back'}:
        raise ValueError('An external installation is not settled')
    records = [(path, latest)]
    folders = sorted(root.glob('repair-*'))
    cursor = getattr(manager, '_application_repair_cursor', '')
    folders = [folder for folder in folders if folder.name > cursor] + [folder for folder in folders if folder.name <= cursor]
    # Old small receipts accumulate; their count must never disable cleanup.
    # Read only one maintenance batch, always including the current operation.
    for folder in folders[:retention.MAX_CANDIDATES]:
        if manager is not None:
            manager._application_repair_cursor = folder.name
        prior = folder / 'previous-operation.json'
        if prior.exists():
            records.append((prior, operations.read(prior)))
    seen = set()
    for receipt, saved in records:
        operation, repair = saved.get('id'), saved.get('repair')
        if operation in seen or not isinstance(repair, dict):
            continue
        seen.add(operation)
        folder = installation.repair_folder(root, operation)
        phase = saved.get('phase')
        if phase not in {'ready', 'installed', 'rolled-back'} or saved.get('root') != str(root):
            continue
        name, value, inode = ('payload', repair['replacement'], repair['newPayload']) if phase == 'rolled-back' else (
            'previous', repair['original'], repair['previousPayload'])
        target = folder / name
        if not target.exists():
            continue
        # The current serving installation is independently verified by _current.
        # An installed-but-stopped result is never reached by this maintenance host.
        yield {'kind': 'repair', 'folder': str(folder), 'path': str(target), 'generation': operation,
               'revision': value['revision'], 'version': value['version'], 'delivery': value['delivery'],
               **({'repairSnapshot': repair['previousPayloadSnapshot']}
                  if phase != 'rolled-back' and repair.get('previousPayloadSnapshot') else {}),
               'inode': inode, 'witnesses': [[str(receipt), hashlib.sha256(_read(receipt, operations.MAX_RECORD_BYTES)).hexdigest()],
                     [str(path), hashlib.sha256(_read(path, operations.MAX_RECORD_BYTES)).hexdigest()]]}


def candidates(manager, current):
    rows = []
    for folder in folders(manager.home):
        try:
            item = candidate(manager.home, folder)
            rows.append(item)
            rows.extend(archives(item))
        except (OSError, ValueError, KeyError, TypeError):
            continue  # Unknown or not-yet-qualified stages are never deletion authority.
    rows.extend(_downloads(manager))
    if os.name == 'nt':
        rows.extend(_windows_backups(Path(manager.home), current))
    elif (Path(manager.home) / 'config/consumer-installation.json').exists():
        rows.extend(_repair_backups(Path(manager.home), current, manager=manager))
    return sorted({row['path']: row for row in rows if Path(row['path']).exists()}.values(), key=lambda row: row['path'])


def _downloads(manager):
    from .consumer_updates import validate_delivery
    from .release_channels import validate_recipe
    root = Path(manager.directory) / 'consumer-downloads'
    if not root.exists():
        return
    if root.resolve() != root.absolute():
        raise ValueError('Download storage is redirected')
    for folder in root.iterdir():
        if not re.fullmatch('[a-f0-9]{32}', folder.name) or folder.is_symlink():
            continue
        try:
            marker = folder / 'selection.json'
            if marker.exists():
                raw = _read(marker)
                value = json.loads(raw)
                if (set(value) != {'schemaVersion', 'kind', 'recipe'} or value['schemaVersion'] != 1
                        or value['kind'] != 'amplifier-release-download'):
                    raise ValueError('Unknown composed download ownership')
                recipe = validate_recipe(value['recipe'])
                for part, name in (('application', 'application.zip'), ('runtime', 'runtime.zip'), ('manifest', 'manifest.json')):
                    if (folder / name).exists():
                        yield {'kind': 'download', 'folder': str(folder), 'path': str(folder / name),
                            'generation': folder.name, 'archive': recipe[part]['sha256'],
                            **({'runtimeSelection': recipe[part]} if part == 'runtime' else {}),
                            'witnesses': [[str(marker), hashlib.sha256(raw).hexdigest()]]}
                continue
            if not (folder / 'host.zip').exists():
                continue
            raw = _read(folder / 'download.json')
            value = json.loads(raw)
            if set(value) != {'schema', 'version', 'delivery'} or value['schema'] != 1:
                raise ValueError('Unknown download ownership')
            delivery = validate_delivery(value['delivery'], version=value['version'], target=value['delivery']['target'])
            yield {'kind': 'download', 'folder': str(folder), 'path': str(folder / 'host.zip'),
                   'generation': folder.name, 'archive': delivery['sha256'],
                   'witnesses': [[str(folder / 'download.json'), hashlib.sha256(raw).hexdigest()]]}
        except (OSError, ValueError, KeyError, TypeError):
            continue


def _settled_backup(home, item):
    if item['kind'] != 'launcher':
        return
    from . import windows_launcher_refresh as refresh
    target = os.path.normcase(item['path'])
    kept = refresh.read_json(home, refresh.KEPT)
    if kept:
        paths = [path for path in kept['paths'] if os.path.normcase(path) != target]
        proofs = {path: value for path, value in kept.get('proofs', {}).items() if os.path.normcase(path) != target}
        if len(paths) != len(kept['paths']) or len(proofs) != len(kept.get('proofs', {})):
            refresh.write_json(home, refresh.KEPT, {**kept, 'paths': paths, **({'proofs': proofs} if 'proofs' in kept else {})})
    journal = refresh.read_json(home, refresh.JOURNAL)
    if journal and journal.get('done') is True and journal.get('previous') and os.path.normcase(journal['previous']) == target:
        refresh._retire(home)


def _format_error(exc):
    if isinstance(exc, retention.ProbeFailure):
        return f'{exc} ({exc.diagnostic_summary()})'
    return str(exc)


async def reclaim(manager):
    """Normal application housekeeping, independent of optional component policy."""
    from .runtime_environment_retention import references_unchanged
    result = {'removed': 0, 'retained': 0}
    if _blocked(manager):
        return {**result, 'deferred': True}
    current = await _current(manager)
    ref_timeout = 90 if os.name == 'nt' else 45
    remove_timeout = 300 if os.name == 'nt' else 120
    retired = Path(manager.directory) / 'retired'
    pending = sorted(retired.iterdir()) if retired.exists() else []
    retired_cursor = getattr(manager, '_application_retired_cursor', '')
    pending = [p for p in pending if p.name > retired_cursor] + [p for p in pending if p.name <= retired_cursor]
    for entry in pending[:retention.MAX_CANDIDATES]:
        manager._application_retired_cursor = entry.name
        if _blocked(manager):
            return {**result, 'deferred': True}
        try:
            if json.loads(_read(entry / 'retirement.json')).get('kind') == 'application':
                await retention.remove_retired(manager, entry, timeout=remove_timeout)
                result['removed'] += 1
        except (OSError, ValueError, KeyError, TypeError, TimeoutError) as exc:
            LOG.warning('Application retention deferred retired entry %s: %s', entry.name, _format_error(exc))
            result['retained'] += 1
    rows = candidates(manager, current)
    cursor = getattr(manager, '_application_retention_cursor', '')
    rows = [row for row in rows if row['path'] > cursor] + [row for row in rows if row['path'] <= cursor]
    workspaces = retention.workspace_paths(manager)
    rows = rows[:retention.MAX_CANDIDATES]
    query = {'home': str(manager.home), 'workspaces': workspaces, 'paths': [row['path'] for row in rows]}
    if not rows:
        return result
    snapshot = await retention._probe('application-references', query, timeout=ref_timeout)
    for item in rows:
        manager._application_retention_cursor = item['path']
        try:
            if _protected(item, current):
                continue
            if item['path'] in snapshot['protected']:
                result['retained'] += 1
                continue
            measured = await retention._probe('application-payload', item, timeout=480)
            entry = None
            for attempt in range(2):
                processes = await retention._probe('application-processes', {'paths': query['paths']}, timeout=ref_timeout)
                stale_snapshot = False
                async with manager.service.runtime_lifecycle(), manager.lock:
                    with ExitStack() as locks:
                        if os.name == 'nt':
                            from .windows_launcher_refresh import _lock
                            locks.enter_context(_lock(manager.home))
                        elif item['kind'] == 'repair':
                            from filelock import FileLock
                            locks.enter_context(FileLock(Path(item['folder']).parent / '.consumer-setup-operation.lock', timeout=0))
                        locks.enter_context(generations._pointer_lock(manager.home))
                        if (_blocked(manager, owned_lock=True)
                                or item['path'] in processes
                                or generations.active(manager.home) != current['active'] or not _same_receipts(item)):
                            result['retained'] += 1
                            break
                        if not references_unchanged(snapshot):
                            # Unrelated chat activity can touch control-state/settings during
                            # payload inspection. Refresh the snapshot once outside the lock so
                            # a newly added real reference still protects this item while
                            # unrelated writes stop livelocking cleanup.
                            if attempt == 0:
                                stale_snapshot = True
                            else:
                                LOG.warning(
                                    'Application retention retained %s: reference snapshot changed during admission',
                                    item.get('path'),
                                )
                                result['retained'] += 1
                                break
                        if not stale_snapshot:
                            entry = retention.retire(manager, Path(item['path']), None, remove_project=False,
                                generation=item['generation'], measurement=measured, kind='application')
                            _settled_backup(manager.home, item)
                            break
                if stale_snapshot:
                    snapshot = await retention._probe('application-references', query, timeout=ref_timeout)
                    if item['path'] in snapshot['protected']:
                        result['retained'] += 1
                        break
            if entry is None:
                continue
            await retention.remove_retired(manager, entry, timeout=remove_timeout)
            result['removed'] += 1
        except (OSError, ValueError, KeyError, TypeError, RuntimeError, TimeoutError) as exc:
            LOG.warning('Application retention skipped %s: %s', item.get('path'), _format_error(exc))
            result['retained'] += 1
    return result
