"""Sign private macOS runtime files before their immutable bundle inventory.

This is a native release-build step, never an installation operation. Ad-hoc
signing is useful for candidate execution but is not Developer ID publication.
The native outer installer is signed and notarized separately after composition.
"""
from __future__ import annotations

import base64
import csv
import hashlib
from pathlib import Path
import plistlib
import subprocess
import tempfile


MACHO = {bytes.fromhex(value) for value in (
    'feedface', 'feedfacf', 'cefaedfe', 'cffaedfe',
    'cafebabe', 'bebafeca', 'cafebabf', 'bfbafeca')}


def sha256(path):
    with path.open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def native_files(root):
    result = []
    for path in sorted(root.rglob('*')):
        if path.is_symlink():
            raise ValueError('Sign only captured ordinary payload files')
        if path.is_file():
            with path.open('rb') as stream:
                if stream.read(4) in MACHO:
                    result.append(path)
    return result


def update_records(site_packages, changed):
    """Bind transformed wheel members while preserving original input receipts."""
    rewritten = []
    for record in sorted(site_packages.glob('*.dist-info/RECORD')):
        rows = list(csv.reader(record.read_text(encoding='utf-8').splitlines()))
        touched = False
        for row in rows:
            if len(row) != 3:
                raise ValueError('Malformed installed wheel RECORD')
            path = (site_packages / row[0]).resolve()
            if path not in changed:
                continue
            # The bundle receipt separately records the original wheel hash and
            # each signed file's before/after hash. RECORD describes installed
            # bytes after the explicit release-build transformation.
            raw = bytes.fromhex(sha256(path))
            row[1:] = ['sha256=' + base64.urlsafe_b64encode(raw).decode().rstrip('='),
                       str(path.stat().st_size)]
            touched = True
        if touched:
            with record.open('w', encoding='utf-8', newline='') as stream:
                csv.writer(stream, lineterminator='\n').writerows(rows)
            rewritten.append(record.relative_to(site_packages).as_posix())
    return rewritten


def sign_runtime(root: Path, *, python: Path, identity: str, run=subprocess.run) -> dict:
    root, python = root.resolve(), python.resolve()
    if not identity or identity.startswith('--') or any(c in identity for c in '\r\n\0'):
        raise ValueError('An explicit macOS code-signing identity is required')
    # Git source snapshots are immutable author inputs. Only installed private
    # Python bytes are code-signing outputs; never transform a source snapshot.
    files = native_files(root / 'python')
    if python not in files:
        raise ValueError('Private interpreter is not a captured Mach-O executable')
    # Sign the interpreter last. Do not use --deep, which can silently rewrite
    # nested already-inventoried inputs during outer application signing.
    files = [path for path in files if path != python] + [python]
    transformed = []
    with tempfile.TemporaryDirectory(prefix='.consumer-sign-', dir=root.parent) as temporary:
        entitlements = Path(temporary) / 'python.plist'
        entitlements.write_bytes(plistlib.dumps({
            # The product intentionally supports user-installed native modules
            # and ctypes/cffi callbacks in its private extension environment.
            'com.apple.security.cs.disable-library-validation': True,
            'com.apple.security.cs.allow-unsigned-executable-memory': True,
        }))
        for path in files:
            before = sha256(path)
            command = ['/usr/bin/codesign', '--force', '--sign', identity, '--options', 'runtime']
            command += ['--timestamp=none'] if identity == '-' else ['--timestamp']
            if path == python:
                command += ['--entitlements', str(entitlements)]
            command.append(str(path))
            run(command, check=True)
            run(['/usr/bin/codesign', '--verify', '--strict', '--verbose=2', str(path)], check=True)
            transformed.append({'path': path.relative_to(root).as_posix(),
                                'beforeSha256': before, 'sha256': sha256(path)})
    records = update_records(root / 'python/lib/python3.13/site-packages',
                             {path.resolve() for path in files})
    return {'schema_version': 1, 'kind': 'macos-codesign', 'identity': identity,
            'adHoc': identity == '-', 'notarized': False,
            'files': transformed, 'updatedWheelRecords': records}
