import base64
import csv
import hashlib
import importlib.util
from pathlib import Path
import plistlib
import subprocess

import pytest

SPEC = importlib.util.spec_from_file_location('consumer_codesign', Path(__file__).parents[1] / 'scripts/consumer_codesign.py')
signing = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(signing)


def runtime(tmp_path):
    root = tmp_path / 'payload'
    python = root / 'python/bin/python3.13'
    library = root / 'python/lib/python3.13/site-packages/native/module.so'
    record = library.parent.parent / 'native-1.0.dist-info/RECORD'
    for path in (python, library, record):
        path.parent.mkdir(parents=True, exist_ok=True)
    python.write_bytes(bytes.fromhex('cffaedfe') + b'interpreter')
    library.write_bytes(bytes.fromhex('cffaedfe') + b'library')
    record.write_text('native/module.so,sha256=original,11\nnative-1.0.dist-info/RECORD,,\n')
    return root, python, library, record


def test_signing_precedes_inventory_and_updates_installed_record(tmp_path):
    root, python, library, record = runtime(tmp_path)
    source = root / 'runtime/sources/example/native-fixture'
    source.parent.mkdir(parents=True)
    source.write_bytes(bytes.fromhex('cffaedfe') + b'original Git input')
    calls = []
    def run(command, **kwargs):
        calls.append(command)
        if '--sign' in command:
            if Path(command[-1]) == python:
                entitlements = plistlib.loads(Path(command[command.index('--entitlements') + 1]).read_bytes())
                assert entitlements['com.apple.security.cs.disable-library-validation'] is True
            Path(command[-1]).write_bytes(Path(command[-1]).read_bytes() + b'signed')
    receipt = signing.sign_runtime(root, python=python, identity='-', run=run)
    signed = [call for call in calls if '--sign' in call]
    assert [Path(call[-1]) for call in signed] == [library, python]
    assert all('--deep' not in call and '--timestamp=none' in call for call in signed)
    assert receipt['adHoc'] and not receipt['notarized']
    assert all(row['beforeSha256'] != row['sha256'] for row in receipt['files'])
    rows = list(csv.reader(record.read_text().splitlines()))
    expected = base64.urlsafe_b64encode(hashlib.sha256(library.read_bytes()).digest()).decode().rstrip('=')
    assert rows[0][1:] == ['sha256=' + expected, str(library.stat().st_size)]
    assert rows[1] == ['native-1.0.dist-info/RECORD', '', '']
    assert source.read_bytes().endswith(b'original Git input')


def test_failed_verification_does_not_report_success(tmp_path):
    root, python, _, record = runtime(tmp_path)
    def run(command, **kwargs):
        if '--verify' in command:
            raise subprocess.CalledProcessError(1, command)
    with pytest.raises(subprocess.CalledProcessError):
        signing.sign_runtime(root, python=python, identity='Developer ID Application: Example (TEAM)', run=run)
    assert 'sha256=original' in record.read_text()


def test_signing_rejects_symlink_and_non_native_interpreter(tmp_path):
    root, python, _, _ = runtime(tmp_path)
    python.write_bytes(b'not an executable')
    with pytest.raises(ValueError, match='Mach-O'):
        signing.sign_runtime(root, python=python, identity='-')
    python.unlink()
    python.symlink_to(tmp_path / 'elsewhere')
    with pytest.raises(ValueError, match='ordinary'):
        signing.native_files(root)


def test_included_engine_signing_grants_hypervisor_only_to_qemu(tmp_path):
    root, python, _, _ = runtime(tmp_path)
    names = ['bin/qemu-system-aarch64', 'bin/qemu-img', 'bin/xorriso', 'lib/libglib.dylib']
    paths = [root / 'runtime/sandbox' / name for name in names]
    for path in paths:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(bytes.fromhex('cffaedfe') + b'engine')
    grants = {}
    def run(command, **kwargs):
        if '--sign' in command:
            grants[Path(command[-1])] = (plistlib.loads(Path(command[command.index('--entitlements') + 1]).read_bytes())
                                        if '--entitlements' in command else {})
    receipt = signing.sign_runtime(root, python=python, identity='-', run=run)
    assert grants[paths[0]] == {'com.apple.security.hypervisor': True}
    assert all(grants[path] == {} for path in paths[1:])
    assert 'com.apple.security.hypervisor' not in grants[python]
    assert {str(path.relative_to(root)) for path in paths} <= {row['path'] for row in receipt['files']}
