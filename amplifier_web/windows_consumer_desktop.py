"""Native Windows workspace inside the existing consumer installation.

Setup owns software files and the completion record; client settings remain in
its existing per-user directory. This adds no task, updater or uninstall owner.
"""
from __future__ import annotations

import ctypes
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time

from .consumer_bundles import _path, _object, _regular
from .consumer_composition import native_version as _version

FOLDER = 'bin/desktop'
MANIFEST = 'client-manifest.json'
MAX_BYTES = 1024 * 1024 * 1024
MAX_FILES = 4096
MAX_MANIFEST_BYTES = 1024 * 1024
SELECTION_FIELDS = frozenset({'source', 'version', 'target', 'manifestSha256', 'entrypoint'})


def inventory(raw, target):
    if not isinstance(raw, bytes) or len(raw) > MAX_MANIFEST_BYTES:
        raise ValueError('The native package inventory is too large.')
    value = json.loads(raw, object_pairs_hook=_object)
    if (not isinstance(value, dict) or set(value) != {'schema_version', 'product', 'version', 'source', 'targets', 'entrypoint', 'files'}
            or value['schema_version'] != 1 or value['product'] != 'amplifier-client-windows'
            or value['targets'] != [target] or target not in {'windows-x86_64', 'windows-aarch64'}
            or _version(value.get('version')) is None
            or not re.fullmatch('[a-f0-9]{40}', value.get('source', ''))
            or value.get('entrypoint') != 'Amplifier.exe'
            or not isinstance(value['files'], list) or not 0 < len(value['files']) <= MAX_FILES):
        raise ValueError('The selected native Amplifier package is invalid.')
    names, folded, total = set(), set(), 0
    for row in value['files']:
        if (not isinstance(row, dict) or set(row) != {'path', 'size', 'sha256'}
                or type(row['size']) is not int or row['size'] < 0
                or not isinstance(row['sha256'], str) or not re.fullmatch('[a-f0-9]{64}', row['sha256'])):
            raise ValueError('The native package inventory is invalid.')
        name = str(_path(row['path']))
        if name in names or name.casefold() in folded or name.casefold() == MANIFEST.casefold():
            raise ValueError('The native package repeats a file.')
        names.add(name); folded.add(name.casefold()); total += row['size']
    if total > MAX_BYTES or value['entrypoint'] not in names:
        raise ValueError('The native package has no bounded application entry.')
    return value


def selection(raw, value):
    return {'source': value['source'], 'version': value['version'], 'target': value['targets'][0],
            'manifestSha256': hashlib.sha256(raw).hexdigest(), 'entrypoint': value['entrypoint']}


def _open_file(path):
    if os.name == 'nt':
        from .windows_read_files import open_file
        return open_file(path)
    return Path(path).open('rb')  # The packaging owner also validates sources on POSIX.


def _matches(path, row, *, owner=None):
    if _regular(path).st_size != row['size']:
        return False
    total, digest = 0, hashlib.sha256()
    with (owner.open_payload(path.name) if owner is not None else _open_file(path)) as stream:
        while True:
            chunk = stream.read(min(65536, row['size'] - total + 1))
            if not chunk:
                break
            total += len(chunk)
            if total > row['size']:
                return False
            digest.update(chunk)
    return total == row['size'] and digest.hexdigest() == row['sha256']


def source_info(path, checksum, target):
    path = Path(path)
    if path.is_symlink() or not path.is_dir() or not re.fullmatch('[a-f0-9]{64}', checksum):
        raise ValueError('The native app package is invalid.')
    manifest = path / MANIFEST
    if _regular(manifest).st_size > MAX_MANIFEST_BYTES:
        raise ValueError('The native package differs from Setup’s selection.')
    with _open_file(manifest) as stream:
        raw = stream.read(MAX_MANIFEST_BYTES + 1)
    if len(raw) > MAX_MANIFEST_BYTES or hashlib.sha256(raw).hexdigest() != checksum:
        raise ValueError('The native package differs from Setup’s selection.')
    value = inventory(raw, target)
    wanted = {row['path']: row for row in value['files']}
    seen = set()
    for folder, directories, names in os.walk(path, followlinks=False):
        if any((Path(folder) / name).is_symlink() for name in directories):
            raise ValueError('The native package contains a directory link.')
        for name in names:
            member = Path(folder) / name
            relative = member.relative_to(path).as_posix()
            if relative == MANIFEST:
                continue
            row = wanted.get(relative)
            if row is None or not _matches(member, row):
                raise ValueError('A native package file differs from its inventory.')
            seen.add(relative)
    if seen != wanted.keys() or not _matches(manifest, {'size': len(raw), 'sha256': checksum}):
        raise ValueError('The native package is incomplete or changed.')
    return selection(raw, value), raw, value


def _identity(selected):
    if selected is not None and (
            not isinstance(selected, dict)
            or not SELECTION_FIELDS <= set(selected) <= SELECTION_FIELDS | {'releaseSelection', 'shellSelection'}
            or selected.get('target') not in {'windows-x86_64', 'windows-aarch64'}
            or selected.get('entrypoint') != 'Amplifier.exe'
            or not isinstance(selected.get('source'), str) or not re.fullmatch('[a-f0-9]{40}', selected['source'])
            or _version(selected.get('version')) is None
            or not isinstance(selected.get('manifestSha256'), str) or not re.fullmatch('[a-f0-9]{64}', selected['manifestSha256'])):
        raise ValueError('The installed native app selection is invalid. Its files were kept.')
    if selected is not None and 'releaseSelection' in selected:
        floor = selected['releaseSelection']
        if (not isinstance(floor, dict) or set(floor) != {'sequence', 'recipeSha256'}
                or type(floor['sequence']) is not int or floor['sequence'] < 1
                or not isinstance(floor['recipeSha256'], str) or not re.fullmatch('[a-f0-9]{64}', floor['recipeSha256'])):
            raise ValueError('The installed native release ordering record is invalid. Its files were kept.')
    if selected is not None and 'shellSelection' in selected:
        shell_floor = selected['shellSelection']
        if (not isinstance(shell_floor, dict) or set(shell_floor) != {'shellSequence', 'shellSha256'}
                or type(shell_floor['shellSequence']) is not int or shell_floor['shellSequence'] < 1
                or not isinstance(shell_floor['shellSha256'], str) or not re.fullmatch('[a-f0-9]{64}', shell_floor['shellSha256'])):
            raise ValueError('The installed native shell ordering record is invalid. Its files were kept.')
    return {key: selected[key] for key in SELECTION_FIELDS} if selected is not None else None


def installed_completion(root):
    """Read the original completion once, keeping missing distinct from no desktop.

    A present record is not by itself proof of a headless installation: the
    caller must also establish packaged completion and absence of app files.
    """
    from .windows_files import directory
    from .windows_uninstall import COMPLETE
    with directory(root, owned_root=root) as owner:
        try:
            record = json.loads(owner.read_private(COMPLETE, limit=128 * 1024))
        except FileNotFoundError:
            return None
    if not isinstance(record, dict) or record.get('schema') != 1:
        raise ValueError('The installed setup completion record is invalid.')
    selected = record.get('desktop')
    _identity(selected)
    return record


def installed_record(root):
    """Read inventory identity and its optional accepted-release ordering floor."""
    record = installed_completion(root)
    return record.get('desktop') if record is not None else None


def installed(root):
    return _identity(installed_record(root))


def release_selection(recipe, *, previous=None):
    """Ordering is retained separately from the observed five-field inventory."""
    from .consumer_composition import validate_recipe
    recipe = validate_recipe(recipe)
    if recipe['schemaVersion'] != 2 or 'native' not in recipe:
        raise ValueError('The native update needs its exact ordered release selection.')
    _identity(previous)
    floor = previous.get('releaseSelection') if previous is not None else None
    selected = {'sequence': recipe['sequence'], 'recipeSha256': hashlib.sha256(
        json.dumps(recipe, sort_keys=True, separators=(',', ':')).encode()).hexdigest()}
    if floor is not None and (selected['sequence'] < floor['sequence'] or
            selected['sequence'] == floor['sequence'] and selected != floor):
        raise ValueError('The native release is older or changed its accepted sequence.')
    return selected


def shell_release_selection(shell, *, previous=None):
    """Order shells.json entries independently of legacy host recipe sequences."""
    from .consumer_composition import validate_shell_entry
    entry = validate_shell_entry(shell, target=shell.get('target'))
    _identity(previous)
    floor = previous.get('shellSelection') if previous is not None else None
    selected = {'shellSequence': entry['sequence'], 'shellSha256': hashlib.sha256(
        json.dumps(entry, sort_keys=True, separators=(',', ':')).encode()).hexdigest()}
    if floor is not None and (selected['shellSequence'] < floor['shellSequence'] or
            selected['shellSequence'] == floor['shellSequence'] and selected != floor):
        raise ValueError('The native shell release is older or changed its accepted sequence.')
    return selected


def completion(selected, *, recipe=None, shell=None, previous=None):
    """Offline Repair preserves ordering without claiming an online selection."""
    identity = _identity(selected)
    _identity(previous)
    if identity is None:
        return None
    floor = previous.get('releaseSelection') if previous is not None else None
    shell_floor = previous.get('shellSelection') if previous is not None else None
    if shell is not None:
        from .consumer_composition import validate_shell_entry
        entry = validate_shell_entry(shell, target=identity['target'])
        if all(entry[key] == identity[key] for key in ('version', 'source', 'manifestSha256')):
            shell_floor = shell_release_selection(entry, previous=previous)
    elif recipe is not None and recipe.get('schemaVersion') == 2 and recipe.get('native') is not None:
        from .consumer_composition import validate_recipe
        recipe = validate_recipe(recipe, target=identity['target'])
        native = recipe['native']
        if all(native[key] == identity[key] for key in ('version', 'source', 'manifestSha256')):
            floor = release_selection(recipe, previous=previous)
    return {**identity,
            **({'releaseSelection': floor} if floor is not None else {}),
            **({'shellSelection': shell_floor} if shell_floor is not None else {})}


def verified(root, selected, *, contents=True):
    from .windows_files import directory
    root = Path(root)
    with directory(root / FOLDER, owned_root=root) as owner:
        raw = owner.read_private(MANIFEST, limit=MAX_MANIFEST_BYTES)
        value = inventory(raw, selected['target'])
        if selection(raw, value) != selected:
            raise ValueError('The installed native app no longer matches Setup’s record.')
    _verify_members(root, raw, value, complete=contents, contents=contents)
    return value


def _verify_members(root, raw, value, *, complete, contents):
    """A pending finish may own only an exact subset of this saved inventory."""
    from .windows_files import directory
    root = Path(root)
    wanted = {row['path']: row for row in value['files']}
    parents = {parent.as_posix() for name in wanted for parent in Path(name).parents
               if parent != Path('.')}
    seen = set()
    def refused(error):
        raise error  # An unreadable subtree is not proof of an empty subset.
    with directory(root / FOLDER, owned_root=root):
        for folder, directories, names in os.walk(root / FOLDER, followlinks=False, onerror=refused):
            with directory(folder, owned_root=root) as owner:
                for name in directories:
                    child = Path(folder) / name
                    if child.relative_to(root / FOLDER).as_posix() not in parents:
                        raise ValueError('The native app folder contains an unrecognized directory. Its files were kept.')
                    with directory(child, owned_root=root):
                        pass
                for name in names:
                    path = Path(folder) / name
                    relative = path.relative_to(root / FOLDER).as_posix()
                    if relative == MANIFEST:
                        if not _matches(path, {'size': len(raw), 'sha256': hashlib.sha256(raw).hexdigest()}, owner=owner):
                            raise ValueError('The pending native manifest changed. Its files were kept.')
                        continue
                    if relative not in wanted:
                        raise ValueError('The native app folder contains an unrecognized file. Its files were kept.')
                    seen.add(relative)
                    if contents and not _matches(path, wanted[relative], owner=owner):
                        raise ValueError('Run Amplifier Setup to restore its changed app files.')
    if complete and seen != wanted.keys():
        raise ValueError('Run Amplifier Setup to restore its missing app files.')


def stage_directory(root, request):
    """One operation-owned source location; never an arbitrary inside-root repair."""
    from .windows_files import address
    operation, incoming = request.get('operation'), request.get('windowsDesktop')
    if (request.get('nativeOnly') is not True or not isinstance(operation, str)
            or not re.fullmatch('[a-f0-9]{32}', operation) or not isinstance(incoming, dict)
            or set(incoming) != {'directory', 'sha256'} or not isinstance(incoming['directory'], str)
            or not isinstance(incoming['sha256'], str) or not re.fullmatch('[a-f0-9]{64}', incoming['sha256'])):
        raise ValueError('Choose the exact native operation’s private source folder.')
    source = address(root) / 'temp' / ('native-' + operation) / 'source'
    if incoming['directory'] != str(source):
        raise ValueError('Keep native extraction in its exact operation’s private source folder.')
    return source


def source_location(root, request):
    """Ordinary Repair stays external; only a confirmed native stage is internal."""
    incoming = request.get('windowsDesktop')
    source = Path(incoming['directory']) if incoming is not None else None
    # A replaced parent must not turn the operation's internal spelling into
    # an apparently external source and bypass its saved directory identity.
    if source is not None and (source.is_relative_to(root) or source.resolve().is_relative_to(Path(root).resolve())):
        from .consumer_online_windows import native_stage_source
        stage_directory(root, request)
        return native_stage_source(root, request)
    return None


def _process_created(handle, *, kernel):
    """Return kernel FILETIME creation timestamp (100ns int) from an open handle, or None."""
    from ctypes import wintypes as W
    times = [W.FILETIME() for _ in range(4)]
    if not kernel.GetProcessTimes(handle, *[ctypes.byref(t) for t in times]):
        return None
    return (times[0].dwHighDateTime << 32) | times[0].dwLowDateTime


def _pid_created(pid, *, kernel):
    """Open a query-only handle to pid and return its kernel creation timestamp, or None."""
    handle = kernel.OpenProcess(0x1000, False, pid)
    if not handle:
        return None
    try:
        return _process_created(handle, kernel=kernel)
    finally:
        kernel.CloseHandle(handle)


def _ancestry_guard(*, kernel):
    """Return (known_ancestors, broken_at_created) or None if observation is incomplete.

    When the parent walk breaks at a missing nonzero parent (e.g. Windows explorer.exe whose
    userinit.exe exited at logon, or an exited intermediate launcher) or a recycled PID
    (parent created after child), ``broken_at_created`` records the birth time of the oldest
    verified ancestor. Any candidate process created at or before ``broken_at_created`` could
    be an unobserved ancestor above the break and is refused.
    """
    own_pid = os.getpid()
    if sys.platform != 'win32':
        return ({own_pid}, None)
    from ctypes import wintypes as W

    class PROCESSENTRY32W(ctypes.Structure):
        _fields_ = [
            ('dwSize', W.DWORD), ('cntUsage', W.DWORD), ('th32ProcessID', W.DWORD),
            ('th32DefaultHeapID', ctypes.c_size_t), ('th32ModuleID', W.DWORD),
            ('cntThreads', W.DWORD), ('th32ParentProcessID', W.DWORD),
            ('pcPriClassBase', W.LONG), ('dwFlags', W.DWORD), ('szExeFile', W.WCHAR * 260),
        ]

    snap_kernel = ctypes.WinDLL('kernel32', use_last_error=True)
    snap_kernel.CreateToolhelp32Snapshot.argtypes = [W.DWORD, W.DWORD]
    snap_kernel.CreateToolhelp32Snapshot.restype = W.HANDLE
    snap_kernel.Process32FirstW.argtypes = [W.HANDLE, ctypes.POINTER(PROCESSENTRY32W)]
    snap_kernel.Process32FirstW.restype = W.BOOL
    snap_kernel.Process32NextW.argtypes = [W.HANDLE, ctypes.POINTER(PROCESSENTRY32W)]
    snap_kernel.Process32NextW.restype = W.BOOL
    snap_kernel.CloseHandle.argtypes = [W.HANDLE]
    snap_kernel.CloseHandle.restype = W.BOOL

    snap = snap_kernel.CreateToolhelp32Snapshot(0x00000002, 0)
    if not snap or snap == ctypes.c_void_p(-1).value:
        return None
    parents = {}
    try:
        entry = PROCESSENTRY32W()
        entry.dwSize = ctypes.sizeof(PROCESSENTRY32W)
        if not snap_kernel.Process32FirstW(snap, ctypes.byref(entry)):
            return None
        while True:
            parents[entry.th32ProcessID] = entry.th32ParentProcessID
            if not snap_kernel.Process32NextW(snap, ctypes.byref(entry)):
                if ctypes.get_last_error() != 18:  # ERROR_NO_MORE_FILES
                    return None
                break
    finally:
        snap_kernel.CloseHandle(snap)
    return _walk_ancestry(own_pid, parents, kernel=kernel)


def current_filetime():
    """Return current Windows UTC time as a 64-bit FILETIME int (100ns ticks), or None."""
    if sys.platform != 'win32':
        return None
    try:
        from ctypes import wintypes as W
        kernel = ctypes.WinDLL('kernel32', use_last_error=True)
        kernel.GetSystemTimeAsFileTime.argtypes = [ctypes.POINTER(W.FILETIME)]
        kernel.GetSystemTimeAsFileTime.restype = None
        ft = W.FILETIME()
        kernel.GetSystemTimeAsFileTime(ctypes.byref(ft))
        value = (ft.dwHighDateTime << 32) | ft.dwLowDateTime
        return value if value > 0 else None
    except (OSError, ValueError):
        return None


def _system_process_times(*, own_pid, own_created):
    """Read {pid: create_time} from NtQuerySystemInformation without OpenProcess.

    Self-checks that the table's CreateTime for own_pid matches GetProcessTimes
    (own_created); returns {} if unavailable or if the self-check disagrees.
    """
    if sys.platform != 'win32' or own_created is None:
        return {}
    try:
        from ctypes import wintypes as W

        class UNICODE_STRING(ctypes.Structure):
            _fields_ = [('Length', W.USHORT), ('MaximumLength', W.USHORT), ('Buffer', W.LPWSTR)]

        class SYSTEM_PROCESS_INFORMATION(ctypes.Structure):
            _fields_ = [
                ('NextEntryOffset', W.ULONG),
                ('NumberOfThreads', W.ULONG),
                ('WorkingSetPrivateSize', ctypes.c_int64),
                ('HardFaultCount', W.ULONG),
                ('NumberOfThreadsHighWatermark', W.ULONG),
                ('CycleTime', ctypes.c_uint64),
                ('CreateTime', ctypes.c_int64),
                ('UserTime', ctypes.c_int64),
                ('KernelTime', ctypes.c_int64),
                ('ImageName', UNICODE_STRING),
                ('BasePriority', W.LONG),
                ('UniqueProcessId', W.HANDLE),
                ('InheritedFromUniqueProcessId', W.HANDLE),
            ]

        ntdll = ctypes.WinDLL('ntdll')
        ntdll.NtQuerySystemInformation.argtypes = [
            W.ULONG, ctypes.c_void_p, W.ULONG, ctypes.POINTER(W.ULONG),
        ]
        ntdll.NtQuerySystemInformation.restype = W.LONG

        size = 256 * 1024
        max_size = 32 * 1024 * 1024
        buf = None
        for _ in range(6):
            buf = ctypes.create_string_buffer(size)
            needed = W.ULONG(0)
            status = ntdll.NtQuerySystemInformation(5, buf, size, ctypes.byref(needed)) & 0xFFFFFFFF
            if status == 0:
                break
            if status == 0xC0000004:  # STATUS_INFO_LENGTH_MISMATCH
                next_size = max(size * 2, needed.value + 65536)
                if next_size > max_size:
                    return {}
                size = next_size
                continue
            return {}
        else:
            return {}

        entry_size = ctypes.sizeof(SYSTEM_PROCESS_INFORMATION)
        base = ctypes.addressof(buf)
        offset = 0
        times = {}
        while offset + entry_size <= size:
            info = SYSTEM_PROCESS_INFORMATION.from_address(base + offset)
            pid = int(info.UniqueProcessId or 0)
            if pid > 0 and info.CreateTime > 0:
                times[pid] = int(info.CreateTime)
            if not info.NextEntryOffset:
                break
            if info.NextEntryOffset < entry_size or offset + info.NextEntryOffset > size:
                return {}
            offset += info.NextEntryOffset
        if times.get(own_pid) != own_created:
            return {}
        return times
    except (OSError, ValueError):
        return {}


def _walk_ancestry(own_pid, parents, *, kernel, system_times=None):
    """Walk pid->parent verifying birth order; return (ancestors, broken_at_created) or None."""
    if own_pid not in parents:
        return None
    own_created = _pid_created(own_pid, kernel=kernel)
    if own_created is None:
        return None
    current_created = own_created
    fallback_times = None
    ancestors = {own_pid}
    current = own_pid
    broken_at = None
    while True:
        parent = parents[current]
        if not parent:
            break
        if parent in ancestors or parent not in parents:
            broken_at = current_created
            break
        parent_created = _pid_created(parent, kernel=kernel)
        if parent_created is None:
            if fallback_times is None:
                fallback_times = (
                    system_times if system_times is not None
                    else _system_process_times(own_pid=own_pid, own_created=own_created)
                )
            parent_created = fallback_times.get(parent)
        if parent_created is None or parent_created > current_created:
            broken_at = current_created
            break
        ancestors.add(parent)
        current = parent
        current_created = parent_created
    return (ancestors, broken_at)


def _image_inside_directory(image, desktop_dir):
    """Verify containment via filesystem identity (os.path.samefile), never case-folded prefix matching."""
    if not image:
        return False
    try:
        if not desktop_dir.is_dir():
            return False
        for ancestor in Path(image).parents:
            try:
                if os.path.samefile(ancestor, desktop_dir):
                    return True
            except OSError:
                continue
    except OSError:
        return False
    return False


def _token_user_sid(process_handle):
    """Read the TokenUser SID string directly from an already-open process handle."""
    if sys.platform != 'win32':
        return None
    from ctypes import wintypes as W
    advapi = ctypes.WinDLL('advapi32', use_last_error=True)
    kernel = ctypes.WinDLL('kernel32', use_last_error=True)
    advapi.OpenProcessToken.argtypes = [W.HANDLE, W.DWORD, ctypes.POINTER(W.HANDLE)]
    advapi.OpenProcessToken.restype = W.BOOL
    advapi.GetTokenInformation.argtypes = [W.HANDLE, W.DWORD, ctypes.c_void_p, W.DWORD, ctypes.POINTER(W.DWORD)]
    advapi.GetTokenInformation.restype = W.BOOL
    advapi.ConvertSidToStringSidW.argtypes = [ctypes.c_void_p, ctypes.POINTER(W.LPWSTR)]
    advapi.ConvertSidToStringSidW.restype = W.BOOL
    kernel.CloseHandle.argtypes = [W.HANDLE]
    kernel.CloseHandle.restype = W.BOOL
    kernel.LocalFree.argtypes = [ctypes.c_void_p]
    kernel.LocalFree.restype = ctypes.c_void_p

    token = W.HANDLE()
    # TOKEN_QUERY = 0x0008
    if not advapi.OpenProcessToken(process_handle, 0x0008, ctypes.byref(token)):
        return None
    try:
        needed = W.DWORD(0)
        advapi.GetTokenInformation(token, 1, None, 0, ctypes.byref(needed))
        if not needed.value:
            return None
        buf = ctypes.create_string_buffer(needed.value)
        if not advapi.GetTokenInformation(token, 1, buf, needed.value, ctypes.byref(needed)):
            return None
        sid_ptr = ctypes.cast(buf, ctypes.POINTER(ctypes.c_void_p)).contents
        text = W.LPWSTR()
        if not advapi.ConvertSidToStringSidW(sid_ptr, ctypes.byref(text)):
            return None
        try:
            return text.value
        finally:
            kernel.LocalFree(text)
    finally:
        kernel.CloseHandle(token)


def _open_verified_desktop_handles(root, *, kernel):
    """Open and retain live, TokenUser-verified, samefile-contained process handles for root/FOLDER."""
    if sys.platform != 'win32':
        return []
    from ctypes import wintypes as W
    from .application_retention import _own_windows_pids
    from .windows_files import _API

    desktop_dir = Path(root) / FOLDER
    if not desktop_dir.is_dir():
        return []
    guard = _ancestry_guard(kernel=kernel)
    if guard is None:
        return []  # Fail closed when launch-chain ancestry cannot be completely observed.
    excluded, broken_at = guard
    own_sid = _API().sid
    pinned = []
    try:
        for pid in _own_windows_pids():
            if pid in excluded:
                continue
            # PROCESS_QUERY_LIMITED_INFORMATION | SYNCHRONIZE | PROCESS_TERMINATE
            handle = kernel.OpenProcess(0x101001, False, pid)
            if not handle:
                continue
            keep = False
            try:
                # WAIT_TIMEOUT (258) proves the process is still live; holding this handle prevents PID reuse.
                if kernel.WaitForSingleObject(handle, 0) != 258:
                    continue
                if _token_user_sid(handle) != own_sid:
                    continue
                buffer, size = ctypes.create_unicode_buffer(32768), W.DWORD(32768)
                if not kernel.QueryFullProcessImageNameW(handle, 0, buffer, ctypes.byref(size)):
                    continue
                if not _image_inside_directory(buffer.value, desktop_dir):
                    continue
                if broken_at is not None:
                    created = _process_created(handle, kernel=kernel)
                    if created is None or created <= broken_at:
                        continue
                pinned.append({'pid': pid, 'handle': handle, 'image': buffer.value})
                keep = True
            except (OSError, ValueError):
                pass
            finally:
                if not keep:
                    kernel.CloseHandle(handle)
        return pinned
    except BaseException:
        for item in pinned:
            kernel.CloseHandle(item['handle'])
        raise


def _kernel32():
    from ctypes import wintypes as W
    kernel = ctypes.WinDLL('kernel32', use_last_error=True)
    kernel.OpenProcess.argtypes = [W.DWORD, W.BOOL, W.DWORD]
    kernel.OpenProcess.restype = W.HANDLE
    kernel.GetProcessTimes.argtypes = [W.HANDLE] + [ctypes.POINTER(W.FILETIME)] * 4
    kernel.GetProcessTimes.restype = W.BOOL
    kernel.QueryFullProcessImageNameW.argtypes = [W.HANDLE, W.DWORD, W.LPWSTR, ctypes.POINTER(W.DWORD)]
    kernel.QueryFullProcessImageNameW.restype = W.BOOL
    kernel.ProcessIdToSessionId.argtypes = [W.DWORD, ctypes.POINTER(W.DWORD)]
    kernel.ProcessIdToSessionId.restype = W.BOOL
    kernel.TerminateProcess.argtypes = [W.HANDLE, W.UINT]
    kernel.TerminateProcess.restype = W.BOOL
    kernel.WaitForSingleObject.argtypes = [W.HANDLE, W.DWORD]
    kernel.WaitForSingleObject.restype = W.DWORD
    kernel.CloseHandle.argtypes = [W.HANDLE]
    kernel.CloseHandle.restype = W.BOOL
    return kernel


def _pid_session_id(pid, *, kernel):
    """Return the Windows session ID for pid, or None on error."""
    if sys.platform != 'win32':
        return None
    try:
        from ctypes import wintypes as W
        session_id = W.DWORD(0)
        if not kernel.ProcessIdToSessionId(pid, ctypes.byref(session_id)):
            return None
        return int(session_id.value)
    except (OSError, ValueError):
        return None


def _interactive_session_id(*, kernel=None):
    """Return this process's interactive Windows session ID, or None (fail closed)."""
    if sys.platform != 'win32':
        return None
    try:
        from ctypes import wintypes as W
        kernel = kernel if kernel is not None else _kernel32()
        own_session = _pid_session_id(os.getpid(), kernel=kernel)
        if own_session is None or own_session == 0:
            return None
        user32 = ctypes.WinDLL('user32', use_last_error=True)
        user32.GetProcessWindowStation.argtypes = []
        user32.GetProcessWindowStation.restype = W.HANDLE
        user32.GetUserObjectInformationW.argtypes = [
            W.HANDLE, ctypes.c_int, ctypes.c_void_p, W.DWORD, ctypes.POINTER(W.DWORD),
        ]
        user32.GetUserObjectInformationW.restype = W.BOOL

        class USEROBJECTFLAGS(ctypes.Structure):
            _fields_ = [('fInherit', W.BOOL), ('fReserved', W.BOOL), ('dwFlags', W.DWORD)]

        winsta = user32.GetProcessWindowStation()
        if not winsta:
            return None
        flags = USEROBJECTFLAGS()
        needed = W.DWORD(0)
        # UOI_FLAGS = 1, WSF_VISIBLE = 0x0001
        if not user32.GetUserObjectInformationW(winsta, 1, ctypes.byref(flags), ctypes.sizeof(flags), ctypes.byref(needed)):
            return None
        if not (flags.dwFlags & 0x0001):
            return None
        return own_session
    except (OSError, ValueError):
        return None


_GWL_EXSTYLE = -20
_WS_EX_TOOLWINDOW = 0x00000080
_WS_EX_APPWINDOW = 0x00040000
_WS_EX_NOACTIVATE = 0x08000000


def _is_passive_overlay_style(ex_style):
    """Identify passive non-activating tool overlays (Native.Passive: TempoWindow/NoticeWindow).

    Interactive windows (WorkspaceWindow, ComposerWindow, LocalRecoveryDialog, Settings dialogs,
    MessageBox) never carry WS_EX_NOACTIVATE | WS_EX_TOOLWINDOW. Minimized and DWM-cloaked
    workspace windows are intentionally never skipped. WPF popups (e.g. Tempo's context menu or
    tooltip) also use this style; under an open workspace they remain protected by their owner.
    """
    return (
        (ex_style & _WS_EX_TOOLWINDOW) != 0
        and (ex_style & _WS_EX_NOACTIVATE) != 0
        and (ex_style & _WS_EX_APPWINDOW) == 0
    )


def _visit_visible_window(hwnd, *, user32, visible, ignore_passive_overlays=False):
    """Inspect one top-level HWND; return True to continue enumeration, False to fail closed."""
    from ctypes import wintypes as W
    if not user32.IsWindowVisible(hwnd):
        return True
    pid = W.DWORD(0)
    tid = user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    if not tid or not pid.value:
        # Tolerate a transient window that closed mid-enumeration; fail closed if still live.
        return not user32.IsWindow(hwnd)
    if ignore_passive_overlays:
        # GWL_EXSTYLE is 32-bit on both 32-bit and 64-bit Windows; failure returns 0 (fail closed).
        ex_style = int(user32.GetWindowLongW(hwnd, _GWL_EXSTYLE)) & 0xFFFFFFFF
        if _is_passive_overlay_style(ex_style):
            return True
    visible.add(int(pid.value))
    return True


def _pids_with_visible_windows(*, ignore_passive_overlays=False):
    """Return PIDs owning any visible top-level window on the caller's desktop, or None on error."""
    if sys.platform != 'win32':
        return set()
    try:
        from ctypes import wintypes as W
        user32 = ctypes.WinDLL('user32', use_last_error=True)
        WNDENUMPROC = ctypes.WINFUNCTYPE(W.BOOL, W.HWND, W.LPARAM)
        user32.EnumWindows.argtypes = [WNDENUMPROC, W.LPARAM]
        user32.EnumWindows.restype = W.BOOL
        user32.IsWindow.argtypes = [W.HWND]
        user32.IsWindow.restype = W.BOOL
        user32.IsWindowVisible.argtypes = [W.HWND]
        user32.IsWindowVisible.restype = W.BOOL
        user32.GetWindowThreadProcessId.argtypes = [W.HWND, ctypes.POINTER(W.DWORD)]
        user32.GetWindowThreadProcessId.restype = W.DWORD
        user32.GetWindowLongW.argtypes = [W.HWND, ctypes.c_int]
        user32.GetWindowLongW.restype = W.LONG

        visible = set()
        failed = False

        def callback(hwnd, _lparam):
            nonlocal failed
            try:
                if not _visit_visible_window(
                    hwnd, user32=user32, visible=visible,
                    ignore_passive_overlays=ignore_passive_overlays,
                ):
                    failed = True
                    return False
                return True
            except Exception:
                failed = True
                return False

        proc = WNDENUMPROC(callback)
        if not user32.EnumWindows(proc, 0) or failed:
            return None
        return visible
    except Exception:
        return None


def _same_entrypoint(image, entrypoint):
    try:
        return bool(image) and os.path.samefile(image, entrypoint)
    except OSError:
        return False


def close_running(root, *, timeout=10.0, only_headless=False, created_before=None,
                  require_created_before=False, entrypoint=None,
                  ignore_passive_overlays=False, stats=None):
    """Close only this installation's own verified non-ancestor desktop processes via pinned handles."""
    if stats is not None:
        stats.pop('reasons', None)
        stats.update({'candidates': 0, 'excluded': 0, 'closed': 0})

    def record_excluded(reason, count=1):
        if stats is None or count <= 0:
            return
        stats['excluded'] = stats.get('excluded', 0) + count
        reasons = stats.setdefault('reasons', {})
        reasons[reason] = reasons.get(reason, 0) + count

    if sys.platform != 'win32':
        return []
    if only_headless and require_created_before and created_before is None:
        return []
    from .application_retention import process_references
    kernel = _kernel32()
    pinned = _open_verified_desktop_handles(root, kernel=kernel)
    if not pinned:
        return []
    if stats is not None:
        stats['candidates'] = len(pinned)
    targets = pinned
    if only_headless:
        remaining = list(pinned)
        try:
            own_session = _interactive_session_id(kernel=kernel)
            if own_session is None:
                record_excluded('nonInteractive', len(pinned))
                return []
            visible = _pids_with_visible_windows(ignore_passive_overlays=ignore_passive_overlays)
            if visible is None:
                record_excluded('enumFailed', len(pinned))
                return []
            targets, excluded = [], []
            for item in pinned:
                if _pid_session_id(item['pid'], kernel=kernel) != own_session:
                    excluded.append(item)
                    record_excluded('otherSession')
                    continue
                if item['pid'] in visible:
                    excluded.append(item)
                    record_excluded('visibleWindow')
                    continue
                if entrypoint is not None and not _same_entrypoint(item['image'], entrypoint):
                    excluded.append(item)
                    record_excluded('otherEntrypoint')
                    continue
                if created_before is not None:
                    created = _process_created(item['handle'], kernel=kernel)
                    if created is None:
                        excluded.append(item)
                        record_excluded('missingCreated')
                        continue
                    if created >= created_before:
                        excluded.append(item)
                        record_excluded('newerThanCutoff')
                        continue
                targets.append(item)
            remaining = excluded
            if not targets:
                return []
        finally:
            for item in remaining:
                kernel.CloseHandle(item['handle'])
    closed = []
    start = time.monotonic()
    total_deadline = start + max(0.0, timeout)
    try:
        for item in targets:
            if kernel.WaitForSingleObject(item['handle'], 0) == 258:
                if only_headless:
                    current_visible = _pids_with_visible_windows(
                        ignore_passive_overlays=ignore_passive_overlays,
                    )
                    if current_visible is None:
                        record_excluded('toctouEnumFailed')
                        continue
                    if item['pid'] in current_visible:
                        record_excluded('toctouVisible')
                        continue
                remaining_ms = max(200, int((total_deadline - time.monotonic()) * 1000))
                if kernel.TerminateProcess(item['handle'], 0):
                    kernel.WaitForSingleObject(item['handle'], remaining_ms)
        closed = [item['pid'] for item in targets if kernel.WaitForSingleObject(item['handle'], 0) == 0]
    finally:
        for item in targets:
            kernel.CloseHandle(item['handle'])
    if stats is not None:
        stats['closed'] = len(closed)
    if closed and not only_headless:
        settle_deadline = max(total_deadline, time.monotonic() + min(3.0, max(0.0, timeout)))
        target = [str(Path(root) / FOLDER)]
        while process_references(target) and time.monotonic() < settle_deadline:
            time.sleep(0.2)
    return closed


def close_tray(root, *, timeout=10.0, stats=None):
    """Close this installation's own headless tray desktop process after service stop.

    Protects visible interactive workspace windows (e.g. remote sessions or
    unsaved drafts) and never closes an ancestor process (such as Tray Quit
    invoking `service stop`). Delegates to the existing handle-pinned
    `close_running(only_headless=True)` boundary so interactive windows are
    never targeted by external window-message broadcasts. Returns closed PIDs,
    or [] when no desktop client is installed or eligible.
    """
    if sys.platform != 'win32':
        return []
    root = Path(root)
    selected = installed(root)
    if selected is None:
        return []
    entrypoint = root / FOLDER / selected['entrypoint']
    return close_running(
        root,
        timeout=timeout,
        only_headless=True,
        entrypoint=entrypoint,
        ignore_passive_overlays=True,
        stats=stats,
    )


def prepare(root, request, *, pending=None):
    """Selection and live-process refusal happen before Setup starts an effect."""
    from .application_retention import process_references
    previous = installed_record(root) if Path(root).exists() else None
    earlier = _identity(previous)
    incoming = request.get('windowsDesktop')
    if incoming is None:
        if pending is not None:
            raise ValueError('The pending native app requires its exact source package.')
        return earlier
    source_location(root, request)
    selected, raw, value = source_info(incoming['directory'], incoming['sha256'], request['target'])
    # A captured native release carries ordering even when the host is current.
    # An offline installer has no self-referential final recipe and keeps the floor.
    completion(selected, recipe=request.get('delivery', {}).get('recipe'),
               shell=request.get('shellSelection'), previous=previous)
    if pending is not None and pending != selected:
        raise ValueError('The pending native app differs from the saved setup selection.')
    if earlier is not None and _version(selected['version']) < _version(earlier['version']):
        raise ValueError('The installed native app is newer. Use its current installer.')
    if pending is not None:
        if os.path.lexists(Path(root) / FOLDER):
            _verify_members(root, raw, value, complete=False, contents=True)
    elif earlier is not None:
        verified(root, earlier, contents=False)
    elif os.path.lexists(Path(root) / FOLDER):
        raise ValueError('The native app folder has no setup ownership record. Its files were kept.')
    if earlier == selected:
        try:
            verified(root, earlier)
            return selected
        except (OSError, ValueError):
            pass  # Explicit repair can replace known damaged program files.
    if process_references([str(Path(root) / FOLDER)]):
        raise ValueError('Quit Amplifier, then run Setup again. Your chats and saved settings will be kept.')
    return selected


def install(root, request, *, pending=None):
    """Part of the existing saved finish operation, never an untracked copy."""
    from .windows_files import directory
    from .windows_removal import folder
    incoming, selected = request.get('windowsDesktop'), request.get('desktopSelection')
    if incoming is None:
        return
    actual, raw, value = source_info(incoming['directory'], incoming['sha256'], request['target'])
    if actual != selected or prepare(root, request, pending=pending) != selected:
        raise ValueError('The native app selection changed before installation.')
    if installed(root) == selected:
        try:
            verified(root, selected)
            return
        except (OSError, ValueError):
            pass
    if pending is None and os.path.lexists(Path(root) / FOLDER):
        with folder(Path(root) / "bin") as owned:
            result = owned.remove(["desktop"])
            if result['leftCount'] or "desktop" in owned.names():
                raise ValueError('The previous native app is still in use. Setup’s saved operation was kept.')
    with directory(Path(root) / FOLDER, owned_root=root, create=True):
        for row in value['files']:
            output = Path(root) / FOLDER / row['path']
            with directory(output.parent, owned_root=root, create=True) as owner:
                if pending is not None and os.path.lexists(output):
                    if not _matches(output, row, owner=owner):
                        raise ValueError('The pending native app changed. Its files were kept.')
                    continue
                with _open_file(Path(incoming['directory']) / row['path']) as source:
                    owner.publish_payload(output.name, source, size=row['size'], sha256=row['sha256'])
        with directory(Path(root) / FOLDER, owned_root=root) as owner:
            if pending is not None and os.path.lexists(Path(root) / FOLDER / MANIFEST):
                if owner.read_private(MANIFEST, limit=MAX_MANIFEST_BYTES) != raw:
                    raise ValueError('The pending native manifest changed. Its files were kept.')
            else:
                owner.publish_private(MANIFEST, raw)
    verified(root, selected)


def native_selection(request):
    """Read one captured native selection without inventing host provenance."""
    from .consumer_updates import validate_delivery
    if (not isinstance(request, dict) or request.get('target') not in {'windows-x86_64', 'windows-aarch64'}
            or not isinstance(request.get('version'), str) or not re.fullmatch(r'\d+\.\d+\.\d+', request['version'])
            or not isinstance(request.get('revision'), str) or not re.fullmatch('[a-f0-9]{40}', request['revision'])):
        raise ValueError('Choose the exact native installer and its selected host.')
    delivery = validate_delivery(request.get('delivery'), version=request['version'], target=request['target'])
    if delivery.get('kind') == 'composed':
        recipe = delivery['recipe']
        shell = request.get('shellSelection')
        if shell is not None:
            from .consumer_composition import validate_shell_entry
            if 'nativeInstallerReceipt' in request or recipe['revision'] != request['revision']:
                raise ValueError('The native app update has no exact release selection.')
            entry = validate_shell_entry(shell, target=request['target'])
            return {key: entry[key] for key in ('source', 'version', 'manifestSha256')} | {
                'target': entry['target'], 'entrypoint': 'Amplifier.exe'}
        native = recipe.get('native')
        if ('nativeInstallerReceipt' in request or native is None or recipe['revision'] != request['revision']):
            raise ValueError('The native app update has no exact release selection.')
        return {key: native[key] for key in ('source', 'version', 'manifestSha256')} | {
            'target': recipe['target'], 'entrypoint': 'Amplifier.exe'}
    receipt = request.get('nativeInstallerReceipt')
    try:
        raw = json.dumps(receipt, sort_keys=True, separators=(',', ':'), allow_nan=False).encode()
    except (TypeError, ValueError, RecursionError):
        raise ValueError('The complete native installer receipt is invalid.') from None
    fields = {'schemaVersion', 'kind', 'target', 'version', 'source', 'bootstrapSha256', 'compiled',
              'signed', 'nativeInstallQualified', 'host', 'includesApplication', 'desktop', 'webview2', 'file', 'sha256'}
    host = {'version': request['version'], 'source': request['revision'], 'target': request['target'],
            **{key: delivery[key] for key in ('sha256', 'manifestSha256')}}
    if (request.get('nativeOnly') is not True or len(raw) > 128 * 1024
            or not isinstance(receipt, dict) or set(receipt) != fields
            or type(receipt.get('schemaVersion')) is not int or receipt['schemaVersion'] != 1
            or receipt.get('kind') != 'windows-inno-complete-installer'
            or receipt.get('compiled') is not True or receipt.get('includesApplication') is not True
            or type(receipt.get('signed')) is not bool or type(receipt.get('nativeInstallQualified')) is not bool
            or any(receipt.get(key) != host[key] for key in ('version', 'source', 'target'))
            or receipt.get('host') != host
            or any(not isinstance(receipt.get(key), str) or not re.fullmatch('[a-f0-9]{64}', receipt[key])
                   for key in ('sha256', 'bootstrapSha256'))
            or not isinstance(receipt.get('file'), str) or not receipt['file']
            or not isinstance(receipt.get('webview2'), dict)
            or not isinstance(receipt.get('desktop'), dict) or set(receipt['desktop']) != SELECTION_FIELDS):
        raise ValueError('The complete native installer differs from the selected host.')
    selected = _identity(receipt['desktop'])
    if selected['target'] != request['target']:
        raise ValueError('The complete native installer targets another platform.')
    incoming = request.get('windowsDesktop')
    if not isinstance(incoming, dict) or incoming.get('sha256') != selected['manifestSha256']:
        raise ValueError('The complete native installer differs from its selected app inventory.')
    return selected


def native_order(request, previous):
    """Keep published ordering; complete media grants no new sequence."""
    from . import release_channels
    selected, earlier = native_selection(request), _identity(previous)
    shell = request.get('shellSelection')
    if shell is not None:
        shell_release_selection(shell, previous=previous)
        return release_channels.compare_shell(shell, installed=earlier)
    recipe = request['delivery'].get('recipe')
    if recipe is not None:
        release_selection(recipe, previous=previous)
        return release_channels.compare_native(recipe, installed=earlier)
    if earlier is None:
        return None
    if earlier['target'] != selected['target']:
        raise ValueError('The installed native app targets another platform.')
    if selected == earlier:
        return 'current'
    if 'releaseSelection' in previous or 'shellSelection' in previous:
        raise ValueError('Use the ordered release selection to replace this native app.')
    return 'ahead' if _version(selected['version']) < _version(earlier['version']) else 'update'


def verify_native_installer(request):
    """Verify the supplied local EXE; the compiler's recorded path is inert."""
    from .consumer_composition import MAX_BYTES as MAX_INSTALLER_BYTES, verify_artifact, verify_shell_artifact
    native_selection(request)
    installer = request.get('nativeInstaller')
    if not isinstance(installer, str) or not Path(installer).is_absolute():
        raise ValueError('Choose the exact retained native installer.')
    shell = request.get('shellSelection')
    if shell is not None:
        return verify_shell_artifact(installer, shell['installer'])
    recipe = request['delivery'].get('recipe')
    if recipe is not None:
        return verify_artifact(installer, recipe['native']['installer'])
    installer = Path(installer)
    size = _regular(installer).st_size
    if (not 0 < size <= MAX_INSTALLER_BYTES
            or not _matches(installer, {'size': size, 'sha256': request['nativeInstallerReceipt']['sha256']})):
        raise ValueError('The complete native installer differs from its compiler receipt.')
    return installer


def native_source(request):
    """Bind the final installer and its exact native inventory before effects."""
    expected = native_selection(request)
    incoming = request.get('windowsDesktop')
    if (not isinstance(incoming, dict) or set(incoming) != {'directory', 'sha256'}
            or not isinstance(incoming['directory'], str) or not Path(incoming['directory']).is_absolute()
            or not isinstance(incoming['sha256'], str) or not re.fullmatch('[a-f0-9]{64}', incoming['sha256'])):
        raise ValueError('Choose the exact native installer and its selected app files.')
    verify_native_installer(request)
    selected, _, _ = source_info(incoming['directory'], incoming['sha256'], request['target'])
    if selected != expected:
        raise ValueError('The native app differs from the selected release.')
    return selected


def remove_previous(root, raw, selected):
    """Finish only old-file removal, never interpret a mixed old/new copy."""
    from .application_retention import process_references
    from .windows_removal import folder
    value = inventory(raw, selected['target'])
    if selection(raw, value) != selected or installed(root) != selected:
        raise ValueError('The original native app ownership changed. Its files were kept.')
    root = Path(root)
    if process_references([str(root / FOLDER)]):
        raise ValueError('Quit Amplifier before finishing its saved native update.')
    if not os.path.lexists(root / FOLDER):
        return  # A lost removal result does not authorize another copy phase.
    with folder(root / 'bin') as owned:
        identity = owned.identity('desktop')
        _verify_members(root, raw, value, complete=False, contents=True)
        if process_references([str(root / FOLDER)]):
            raise ValueError('The native app is still in use. Its saved update was kept.')
        result = owned.remove(['desktop'], expected_folders={'desktop': identity})
        if result['leftCount'] or os.path.lexists(root / FOLDER):
            raise ValueError('The previous native app removal is unconfirmed. Keep its saved update.')


def launch(root, *, background=False, recycle_headless=False, created_before=None, stats=None):
    from .windows_files import directory
    from .windows_consumer_shell import identity
    from .windows_uninstall import unfinished
    root = Path(root)
    selected = installed(root)
    if selected is None:
        return False
    if unfinished(root):
        raise ValueError('Finish removing this Amplifier installation before opening it.')
    value = verified(root, selected)
    with directory(root / FOLDER, owned_root=root):
        executable = root / FOLDER / value['entrypoint']
        key = 'AmplifierUnified-' + identity(root)
        arguments = ['--background-installation', key] if background else ['--register-installation', key]
        options = {'cwd': str(root / FOLDER), 'creationflags': getattr(subprocess, 'CREATE_NO_WINDOW', 0),
                   'env': {**os.environ, 'NoDefaultCurrentDirectoryInExePath': '1'}}
        if background:
            if recycle_headless:
                try:
                    close_running(
                        root, only_headless=True, created_before=created_before,
                        require_created_before=True, entrypoint=executable,
                        ignore_passive_overlays=True, stats=stats,
                    )
                except Exception:
                    pass
            subprocess.Popen([str(executable), *arguments], **options)
        else:
            try:
                subprocess.run([str(executable), *arguments], check=True, timeout=65, **options)
            except subprocess.SubprocessError:
                try:
                    closed = close_running(root, only_headless=True, entrypoint=executable, stats=stats)
                except Exception:
                    closed = []
                if not closed:
                    raise
                subprocess.run([str(executable), *arguments], check=True, timeout=65, **options)
            subprocess.Popen([str(executable)], **options)
    return True
