"""Fixed runtime-isolation integration through the qualified hosted lifecycle."""
import asyncio
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import shutil
import subprocess
import sys
import tarfile

import pytest

from test_gemini_media_dtu_native import run_in_independent_prepared_guest

pytestmark = pytest.mark.skipif(os.environ.get('CHECK_SUITE') != 'runtime-isolation-native',
                               reason='Manual runtime-isolation-native owns this hosted guest')


async def test_runtime_isolation_in_independent_prepared_guest(monkeypatch):
    retired = await run_in_independent_prepared_guest(monkeypatch, name='runtime-isolation',
        probe='python tests/fixtures/runtime_isolation_dtu_probe.py', portable_handoff=True)
    # No overlap: even a successful export cannot start native work until the
    # original guest admission/remove/absence/dependency owners all settled.
    assert retired['cleanupComplete'] and retired['absence']['observation']['absenceConfirmed']
    assert not retired['finalOwner'].get('pendingRequest')
    from native_cleanup_fixture import require_absent
    require_absent(retired['dependencyAfter'])
    root = Path(os.environ['CLEANUP_NATIVE_ROOT']).resolve()
    output = Path(os.environ['CLEANUP_NATIVE_OUTPUT']).resolve()
    source = Path(os.environ['NATIVE_SOURCE_ROOT']).resolve()
    inputs = root / 'portable-native-inputs'
    comparison = import_portable(retired['portableArchive'], inputs)
    assert comparison['buildPassed'] is True
    assert comparison['native'] == 'unrun'
    preflight = json.loads((root / 'native-namespace-preflight.json').read_bytes())
    assert preflight['passed'] and preflight['uid'] == os.getuid()
    args = [sys.executable, '-B', '-I', str(source / 'tests/fixtures/runtime_isolation_packaged.py'),
        '--hosted-inputs', str(inputs), '--hosted-root', str(root / 'native-final'),
        '--retirement', str(output / 'runtime-isolation-guest.json'),
        '--output', str(output / 'hosted-native-result.json')]
    try:
        with (output / 'hosted-native.log').open('x') as log:
            process = await asyncio.create_subprocess_exec(*args, stdout=log, stderr=subprocess.STDOUT)
            try:
                code = await asyncio.wait_for(process.wait(), 1800)
            except BaseException:
                if process.returncode is None:
                    process.terminate()
                    await asyncio.wait_for(process.wait(), 60)
                raise
    finally:
        native_root = root / 'native-final'
        evidence = output / 'hosted-native-evidence'
        evidence.mkdir(exist_ok=True)
        if native_root.is_dir():
            # No relocation or export of qualified homes/venvs. The original
            # final location stays owned by this disposable runner.
            for path in list(native_root.glob('*.json')) + list(native_root.glob('*.log')):
                if path.is_file() and not path.is_symlink():
                    shutil.copyfile(path, evidence / path.name)
        for name in ('native-namespace-preflight.json', 'native-namespace-proof.json'):
            shutil.copyfile(root / name, evidence / name)
    native = json.loads((output / 'hosted-native-result.json').read_bytes())
    assert code == 0 and native['passed'], native
    # A native pass does not erase source-test failure/skip evidence.
    assert comparison['passed'] and retired['passed'], comparison


def import_portable(artifact, destination):
    """Extract only an exact finite portable handoff, never a saved runtime home."""
    archive = Path(artifact['path'])
    with archive.open('rb') as stream:
        assert hashlib.file_digest(stream, 'sha256').hexdigest() == artifact['sha256']
    assert archive.stat().st_size == artifact['size'] and not destination.exists()
    with tarfile.open(archive) as source:
        members = source.getmembers()
        comparisons = [m for m in members if m.isfile() and m.name.endswith('/comparison.json')]
        assert len(comparisons) == 1 and comparisons[0].size < 1024**2
        comparison = json.load(source.extractfile(comparisons[0]))
        manifests = [m for m in members if m.isfile() and m.name.endswith('/native-handoff/handoff.json')]
        assert len(manifests) == 1 and manifests[0].size < 16 * 1024**2
        manifest = manifests[0]
        raw = source.extractfile(manifest).read()
        assert {'sha256': hashlib.sha256(raw).hexdigest(), 'size': len(raw)} == comparison['portableHandoff']
        value = json.loads(raw)
        assert value['schema'] == 1 and value['published'] is False and value['containsQualifiedHome'] is False
        prefix = manifest.name.removesuffix('handoff.json')
        selected = {m.name[len(prefix):]: m for m in members if m.name.startswith(prefix) and not m.isdir()}
        assert len(selected) == sum(m.name.startswith(prefix) and not m.isdir() for m in members)
        assert set(selected) == {'handoff.json', *value['files']}
        total = sum(m.size for m in selected.values())
        assert 0 < total < 4 * 1024**3 and shutil.disk_usage(destination.parent).free >= total + 8 * 1024**3
        destination.mkdir(mode=0o700)
        for name, member in selected.items():
            path = PurePosixPath(name)
            assert not path.is_absolute() and '..' not in path.parts and '\\' not in name
            assert member.isfile() and not member.issym() and not member.islnk()
            target = destination.joinpath(*path.parts)
            target.parent.mkdir(parents=True, exist_ok=True)
            with source.extractfile(member) as original, target.open('xb') as stream:
                shutil.copyfileobj(original, stream)
            target.chmod(0o600)
            if name != 'handoff.json':
                with target.open('rb') as stream:
                    assert hashlib.file_digest(stream, 'sha256').hexdigest() == value['files'][name]['sha256']
                assert target.stat().st_size == value['files'][name]['size']
    return comparison
