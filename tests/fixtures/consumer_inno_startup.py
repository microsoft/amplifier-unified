"""Fixed stdlib-only startup observation; no application code or repair action.

The live operator guards the stopped installation before/after this diagnostic.
Only this process's own public Windows facts are read. The original expired
processes and maintenance locks are not recreated or inspected.
"""
import argparse
import ctypes
from ctypes import wintypes as w
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import time

OPERATION = '73e4d71d4a8d401aafc4db3ffd4e61c7'
SOURCE = '9d0ea141958f265d393d6a7addacd561a3cfc071'
WORKER_SHA256 = '4cecafa96b29d45d9024f07fd3334cb57ca58073343d05c67fa183c0c3f286d7'
PHASES = ('entry', 'backend', 'maintenance', 'worker')


def digest(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def inputs(path, expected):
    if path.is_symlink() or not path.is_absolute() or path.stat().st_size > 8192 or digest(path) != expected:
        raise ValueError('input-identity')
    value = json.loads(path.read_text(encoding='utf-8'))
    if (set(value) != {'operation', 'source', 'candidatePython', 'candidateSha256',
                      'workerPython', 'workerSha256', 'scratch'}
            or value['operation'] != OPERATION or value['source'] != SOURCE
            or value['workerSha256'] != WORKER_SHA256):
        raise ValueError('input-binding')
    for name, hash_name in (('candidatePython', 'candidateSha256'), ('workerPython', 'workerSha256')):
        executable = Path(value[name])
        if (not executable.is_absolute() or executable.is_symlink()
                or executable.name.lower() != 'python.exe' or digest(executable) != value[hash_name]):
            raise ValueError('interpreter-identity')
    scratch = Path(value['scratch'])
    if not scratch.is_absolute() or scratch.is_symlink() or not scratch.is_dir():
        raise ValueError('scratch-identity')
    return value


def own_facts():
    api = ctypes.WinDLL('kernel32', use_last_error=True)
    class Startup(ctypes.Structure):
        _fields_ = [('cb', w.DWORD), ('reserved', ctypes.c_void_p), ('desktop', ctypes.c_void_p),
                    ('title', ctypes.c_void_p), ('x', w.DWORD), ('y', w.DWORD),
                    ('xSize', w.DWORD), ('ySize', w.DWORD), ('xChars', w.DWORD),
                    ('yChars', w.DWORD), ('fill', w.DWORD), ('flags', w.DWORD),
                    ('show', w.WORD), ('reservedBytes', w.WORD), ('reservedData', ctypes.c_void_p),
                    ('stdin', w.HANDLE), ('stdout', w.HANDLE), ('stderr', w.HANDLE)]
    api.GetStartupInfoA.argtypes = [ctypes.POINTER(Startup)]
    api.GetStdHandle.argtypes, api.GetStdHandle.restype = [w.DWORD], w.HANDLE
    api.GetFileType.argtypes, api.GetFileType.restype = [w.HANDLE], w.DWORD
    api.GetHandleInformation.argtypes = [w.HANDLE, ctypes.POINTER(w.DWORD)]
    api.GetCurrentProcess.restype = w.HANDLE
    api.ProcessIdToSessionId.argtypes = [w.DWORD, ctypes.POINTER(w.DWORD)]
    api.IsProcessInJob.argtypes = [w.HANDLE, w.HANDLE, ctypes.POINTER(w.BOOL)]
    api.IsWow64Process2.argtypes = [w.HANDLE, ctypes.POINTER(w.USHORT), ctypes.POINTER(w.USHORT)]
    api.GetDllDirectoryW.argtypes, api.GetDllDirectoryW.restype = [w.DWORD, w.LPWSTR], w.DWORD
    startup = Startup(cb=ctypes.sizeof(Startup))
    api.GetStartupInfoA(ctypes.byref(startup))
    session, job, machine, native = w.DWORD(), w.BOOL(), w.USHORT(), w.USHORT()
    if not (api.ProcessIdToSessionId(os.getpid(), ctypes.byref(session))
            and api.IsProcessInJob(api.GetCurrentProcess(), None, ctypes.byref(job))
            and api.IsWow64Process2(api.GetCurrentProcess(), ctypes.byref(machine), ctypes.byref(native))):
        raise OSError(ctypes.get_last_error(), 'own-process-query')
    def handle(value):
        flags = w.DWORD()
        ok = bool(api.GetHandleInformation(value, ctypes.byref(flags)))
        return {'valid': ok, 'type': int(api.GetFileType(value)), 'inheritable': bool(flags.value & 1) if ok else None}
    return {'pid': os.getpid(), 'bits': ctypes.sizeof(ctypes.c_void_p) * 8,
            'session': session.value, 'inJob': bool(job.value),
            'processMachine': machine.value, 'nativeMachine': native.value,
            'errorMode': int(api.GetErrorMode()),
            'dllDirectoryNonempty': bool(api.GetDllDirectoryW(0, None)),
            'startup': {'flags': startup.flags, 'show': startup.show,
                        'reservedBytes': startup.reservedBytes, 'reservedDataPresent': bool(startup.reservedData),
                        'desktopPresent': bool(startup.desktop), 'titlePresent': bool(startup.title),
                        'handles': {name: handle(getattr(startup, name)) for name in ('stdin', 'stdout', 'stderr')}},
            'standardHandles': {name: handle(api.GetStdHandle(code)) for name, code in
                                (('stdin', -10), ('stdout', -11), ('stderr', -12))}}


def observe(args, value):
    phase = args.phase
    expected = value['workerPython'] if phase == 'worker' else value['candidatePython']
    if os.path.normcase(sys.executable) != os.path.normcase(expected):
        raise ValueError('running-interpreter')
    result = {'phase': phase, 'own': own_facts(), 'ok': False}
    if phase == 'worker':
        return {**result, 'ok': True, 'startup': True, 'version': list(sys.version_info[:3]),
                'venv': sys.prefix != sys.base_prefix}
    next_phase = PHASES[PHASES.index(phase) + 1]
    command = [value['workerPython'] if next_phase == 'worker' else value['candidatePython'],
               '-I', '-B', str(Path(__file__).resolve()), '--input', str(args.input),
               '--input-sha256', args.input_sha256, '--phase', next_phase]
    options = {'capture_output': True, 'creationflags': subprocess.CREATE_NO_WINDOW,
               'timeout': {'entry': 45, 'backend': 30, 'maintenance': 15}[phase]}
    if phase == 'backend':
        options['env'] = {**os.environ, 'PYTHONDONTWRITEBYTECODE': '1', 'UV_NO_INDEX': '1', 'PIP_NO_INDEX': '1'}
    if phase == 'maintenance':
        scratch = value['scratch']
        options.update(cwd=scratch, env={'HOME': scratch, 'PATH': os.defpath, 'TMPDIR': scratch,
            'USERPROFILE': scratch, 'LOCALAPPDATA': scratch, 'TEMP': scratch, 'TMP': scratch,
            'SystemRoot': os.environ.get('SystemRoot', r'C:\Windows')})
    started = time.monotonic()
    child = subprocess.run(command, **options)
    result.update(exitCode=child.returncode, durationMs=round((time.monotonic() - started) * 1000),
                  stdoutBytes=len(child.stdout), stderrBytes=len(child.stderr),
                  stderrSha256=hashlib.sha256(child.stderr).hexdigest())
    if child.stderr:
        with (Path(value['scratch']) / (phase + '-stderr-private.bin')).open('xb') as stream:
            stream.write(child.stderr[:8192])
    if child.stdout and len(child.stdout) <= 32768:
        try:
            result['child'] = json.loads(child.stdout)
            result['ok'] = child.returncode == 0 and result['child'].get('ok') is True
        except (ValueError, AttributeError):
            result['childJsonInvalid'] = True
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--input', type=Path, required=True)
    parser.add_argument('--input-sha256', required=True)
    parser.add_argument('--phase', choices=PHASES, required=True)
    args = parser.parse_args()
    if sys.platform != 'win32':
        parser.error('Windows-only observation')
    value = inputs(args.input, args.input_sha256)
    try:
        result = observe(args, value)
    except (OSError, ValueError, subprocess.TimeoutExpired) as error:
        result = {'phase': args.phase, 'ok': False, 'errorType': type(error).__name__,
                  'winerror': getattr(error, 'winerror', None)}
    if args.phase == 'entry':
        with (Path(value['scratch']) / 'result.json').open('x', encoding='utf-8') as stream:
            json.dump(result, stream, sort_keys=True)
    print(json.dumps(result, sort_keys=True))
    return 0 if result['ok'] else 1


if __name__ == '__main__':
    raise SystemExit(main())
