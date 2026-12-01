"""Reject macOS payload libraries that depend on the build machine.

Use the native loader's inspection tool for thin/universal extensions. Like
Constellation's maintained native import checks, system libraries remain owned
by macOS; every other imported library must resolve inside the movable payload.
This is a load-command audit, not proof of every optional ctypes/runtime path.
"""
from __future__ import annotations

from pathlib import Path
import re
import subprocess

from consumer_codesign import native_files, sha256, update_records

SYSTEM = ('/usr/lib/', '/System/Library/')
LOADS = {'LC_LOAD_DYLIB', 'LC_LOAD_WEAK_DYLIB', 'LC_REEXPORT_DYLIB',
         'LC_LAZY_LOAD_DYLIB', 'LC_LOAD_UPWARD_DYLIB'}


def commands(text):
    imports, rpaths, current = [], [], None
    seen = False
    for raw in text.splitlines():
        line = raw.strip()
        if line.startswith('cmd LC_'):
            current = line.split()[1]
            seen = True
        elif current in LOADS and line.startswith('name '):
            match = re.fullmatch(r'name (.+) \(offset [0-9]+\)', line)
            if match is None:
                raise ValueError('Malformed native library load command')
            imports.append(match[1]); current = None
        elif current == 'LC_RPATH' and line.startswith('path '):
            match = re.fullmatch(r'path (.+) \(offset [0-9]+\)', line)
            if match is None:
                raise ValueError('Malformed native library search command')
            rpaths.append(match[1]); current = None
    if not seen:
        raise ValueError('Native loader inspection returned no load commands')
    return {'imports': imports, 'rpaths': rpaths}


def expand(value, loader, python, root):
    for token, base in (('@loader_path/', loader.parent), ('@executable_path/', python.parent)):
        if value.startswith(token):
            path = (base / value[len(token):]).resolve()
            if not path.is_relative_to(root):
                raise ValueError('Native library search escapes the payload')
            return path
    if value.startswith(SYSTEM):
        return Path(value)
    # Even an absolute path currently inside the build folder breaks when the
    # installer moves it. Never accept a Homebrew/local path because it exists.
    raise ValueError('Native library uses a non-relocatable build-machine path: ' + value)


def audit_macos(root, *, python, target, inspect=subprocess.check_output):
    root, python = Path(root).resolve(), Path(python).resolve()
    architecture = {'darwin-aarch64': 'arm64', 'darwin-x86_64': 'x86_64'}[target]
    files = native_files(root / 'python')
    if python not in files:
        raise ValueError('Native library audit requires the private interpreter')
    objects = {path: commands(inspect(['/usr/bin/otool', '-arch', architecture, '-l', str(path)], text=True))
               for path in files}
    inherited = [expand(value, python, python, root) for value in objects[python]['rpaths']]
    # Python extensions are dlopened by libpython. Its own relocatable loader
    # paths participate in that stack as well as the interpreter's paths.
    for path, item in objects.items():
        if path.name.startswith('libpython3.13') and path.parent == root / 'python/lib':
            inherited.extend(expand(value, path, python, root) for value in item['rpaths'])
    rows = []
    for path, item in objects.items():
        search = [expand(value, path, python, root) for value in item['rpaths']] + inherited
        imports = []
        for name in item['imports']:
            if name.startswith(SYSTEM):
                imports.append({'name': name, 'kind': 'macos-system'})
                continue
            if name.startswith('@rpath/'):
                suffix = name[len('@rpath/'):]
                candidates = [(folder / suffix).resolve() for folder in search]
                found = next((candidate for candidate in candidates
                              if candidate.is_relative_to(root) and candidate in objects), None)
                if found is None:
                    raise ValueError(f'Native library is not resolved inside the payload: {path.relative_to(root)} -> {name}')
            else:
                try:
                    found = expand(name, path, python, root)
                except ValueError as error:
                    raise ValueError(f'{path.relative_to(root)}: {error}') from error
                if found not in objects:
                    raise ValueError('Native library dependency is missing from payload: ' + name)
            imports.append({'name': name, 'kind': 'payload', 'path': found.relative_to(root).as_posix()})
        rows.append({'path': path.relative_to(root).as_posix(), 'imports': imports})
    return {'schema_version': 1, 'kind': 'macos-load-commands', 'target': target, 'files': rows,
            'runtimeDynamicLoadsQualified': False}


def prepare_macos(root, *, python, target, inspect=subprocess.check_output, run=subprocess.run):
    """Remove distributor build paths, then prove every remaining import resolves.

    Pillow's bundled libjpeg carries its producer's absolute LC_RPATH despite
    importing only libSystem. Dropping that stale search location is an explicit
    release transformation before signing, not an exception to dependency proof.
    A real missing dependency still fails the complete audit after this change.
    """
    root, python = Path(root).resolve(), Path(python).resolve()
    architecture = {'darwin-aarch64': 'arm64', 'darwin-x86_64': 'x86_64'}[target]
    changes = []
    for path in native_files(root / 'python'):
        value = commands(inspect(['/usr/bin/otool', '-arch', architecture, '-l', str(path)], text=True))
        removed = [entry for entry in value['rpaths'] if entry.startswith('/') and not entry.startswith(SYSTEM)]
        if not removed:
            continue
        before = sha256(path)
        for entry in dict.fromkeys(removed):
            run(['/usr/bin/install_name_tool', '-delete_rpath', entry, str(path)], check=True)
        changes.append({'path': path.relative_to(root).as_posix(), 'removedRpaths': removed,
                        'beforeSha256': before, 'sha256': sha256(path)})
    result = audit_macos(root, python=python, target=target, inspect=inspect)
    result['relocation'] = changes
    result['updatedWheelRecords'] = update_records(root / 'python/lib/python3.13/site-packages',
                                                   {root / row['path'] for row in changes})
    return result
