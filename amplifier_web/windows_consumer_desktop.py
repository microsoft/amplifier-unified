"""Native Windows workspace inside the existing consumer installation.

Setup owns software files and the completion record; client settings remain in
its existing per-user directory. This adds no task, updater or uninstall owner.
"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re
import subprocess

from .consumer_bundles import _path, _object, _regular

FOLDER = 'bin/desktop'
MANIFEST = 'client-manifest.json'
MAX_BYTES = 1024 * 1024 * 1024
MAX_FILES = 4096


def _version(value):
    """Native SemVer order: previews precede final; build labels do not rank."""
    if not isinstance(value, str):
        return None
    match = re.fullmatch(r'(\d+)\.(\d+)\.(\d+)(?:-([A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*))?'
                         r'(?:\+[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*)?', value)
    if match is None:
        return None
    preview = match[4]
    parts = tuple((0, int(part)) if part.isdecimal() else (1, part)
                  for part in preview.split('.')) if preview is not None else ()
    return (*map(int, match.group(1, 2, 3)), preview is None, parts)


def inventory(raw, target):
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


def _digest(path):
    with Path(path).open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def source_info(path, checksum, target):
    path = Path(path)
    if path.is_symlink() or not path.is_dir() or not re.fullmatch('[a-f0-9]{64}', checksum):
        raise ValueError('The native app package is invalid.')
    manifest = path / MANIFEST
    if _regular(manifest).st_size > 2 * 1024 * 1024 or _digest(manifest) != checksum:
        raise ValueError('The native package differs from Setup’s selection.')
    raw = manifest.read_bytes()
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
            if row is None or _regular(member).st_size != row['size'] or _digest(member) != row['sha256']:
                raise ValueError('A native package file differs from its inventory.')
            seen.add(relative)
    if seen != wanted.keys() or _digest(manifest) != checksum:
        raise ValueError('The native package is incomplete or changed.')
    return selection(raw, value), raw, value


def installed(root):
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
    if selected is not None and (
            not isinstance(selected, dict) or set(selected) != {'source', 'version', 'target', 'manifestSha256', 'entrypoint'}
            or selected.get('target') not in {'windows-x86_64', 'windows-aarch64'}
            or selected.get('entrypoint') != 'Amplifier.exe'
            or not isinstance(selected.get('source'), str) or not re.fullmatch('[a-f0-9]{40}', selected['source'])
            or _version(selected.get('version')) is None
            or not isinstance(selected.get('manifestSha256'), str) or not re.fullmatch('[a-f0-9]{64}', selected['manifestSha256'])):
        raise ValueError('The installed native app selection is invalid. Its files were kept.')
    return selected


def verified(root, selected, *, contents=True):
    from .windows_files import directory
    root = Path(root)
    with directory(root / FOLDER, owned_root=root) as owner:
        raw = owner.read_private(MANIFEST, limit=2 * 1024 * 1024)
        value = inventory(raw, selected['target'])
        if selection(raw, value) != selected:
            raise ValueError('The installed native app no longer matches Setup’s record.')
    wanted = {row['path'] for row in value['files']}
    seen = set()
    for folder, directories, names in os.walk(root / FOLDER, followlinks=False):
        with directory(folder, owned_root=root):
            for name in directories:
                with directory(Path(folder) / name, owned_root=root):
                    pass
            for name in names:
                path = Path(folder) / name
                relative = path.relative_to(root / FOLDER).as_posix()
                if relative == MANIFEST:
                    continue
                if relative not in wanted:
                    raise ValueError('The native app folder contains an unrecognized file. Its files were kept.')
                seen.add(relative)
    if contents:
        if seen != wanted:
            raise ValueError('Run Amplifier Setup to restore its missing app files.')
        for row in value['files']:
            path = root / FOLDER / row['path']
            with directory(path.parent, owned_root=root) as owner:
                raw_file = owner.read_private(path.name, limit=row['size'] + 1)
            if len(raw_file) != row['size'] or hashlib.sha256(raw_file).hexdigest() != row['sha256']:
                raise ValueError('Run Amplifier Setup to restore its changed app files.')
    return value


def prepare(root, request):
    """Selection and live-process refusal happen before Setup starts an effect."""
    from .application_retention import process_references
    earlier = installed(root) if Path(root).exists() else None
    incoming = request.get('windowsDesktop')
    if incoming is None:
        return earlier
    if Path(incoming['directory']).resolve().is_relative_to(Path(root).resolve()):
        raise ValueError('Keep the selected native app outside the installation being repaired.')
    selected, _, _ = source_info(incoming['directory'], incoming['sha256'], request['target'])
    if earlier is not None:
        verified(root, earlier, contents=False)
        if _version(selected['version']) < _version(earlier['version']):
            raise ValueError('The installed native app is newer. Use its current installer.')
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


def install(root, request):
    """Part of the existing saved finish operation, never an untracked copy."""
    from .windows_files import directory
    from .windows_removal import folder
    incoming, selected = request.get('windowsDesktop'), request.get('desktopSelection')
    if incoming is None:
        return
    actual, raw, value = source_info(incoming['directory'], incoming['sha256'], request['target'])
    if actual != selected or prepare(root, request) != selected:
        raise ValueError('The native app selection changed before installation.')
    if installed(root) == selected:
        try:
            verified(root, selected)
            return
        except (OSError, ValueError):
            pass
    if os.path.lexists(Path(root) / FOLDER):
        with folder(Path(root) / "bin") as owned:
            result = owned.remove(["desktop"])
            if result['leftCount'] or "desktop" in owned.names():
                raise ValueError('The previous native app is still in use. Setup’s saved operation was kept.')
    with directory(Path(root) / FOLDER, owned_root=root, create=True):
        for row in value['files']:
            output = Path(root) / FOLDER / row['path']
            data = (Path(incoming['directory']) / row['path']).read_bytes()
            if len(data) != row['size'] or hashlib.sha256(data).hexdigest() != row['sha256']:
                raise ValueError('The native package changed during copying.')
            with directory(output.parent, owned_root=root, create=True) as owner:
                owner.publish_private(output.name, data)
        with directory(Path(root) / FOLDER, owned_root=root) as owner:
            owner.publish_private(MANIFEST, raw)
    verified(root, selected)


def launch(root, *, background=False):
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
            subprocess.Popen([str(executable), *arguments], **options)
        else:
            subprocess.run([str(executable), *arguments], check=True, timeout=65, **options)
            subprocess.Popen([str(executable)], **options)
    return True
