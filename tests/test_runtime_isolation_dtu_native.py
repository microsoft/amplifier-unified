"""Fixed runtime-isolation integration through the qualified hosted lifecycle."""
import asyncio
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import signal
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
            process = await asyncio.create_subprocess_exec(*args, stdout=log, stderr=subprocess.STDOUT,
                                                           start_new_session=True)
            try:
                code = await asyncio.wait_for(process.wait(), 1800)
            except BaseException:
                await cancel_hosted(process, output / 'hosted-native-custody.json')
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
            export_native_receipts(native_root, evidence)
        for name in ('native-namespace-preflight.json', 'native-namespace-proof.json'):
            shutil.copyfile(root / name, evidence / name)
    native = json.loads((output / 'hosted-native-result.json').read_bytes())
    assert code == 0 and native['passed'], native
    assert not list(evidence.rglob('*-custody.json')), 'UNKNOWN descendant custody prevents qualification'
    # A native pass does not erase source-test failure/skip evidence.
    assert comparison['passed'] and retired['passed'], comparison


async def cancel_hosted(process, receipt):
    """Cancel only the new qualifier group; escaped descendants stay UNKNOWN."""
    value = {'state': 'UNKNOWN', 'pid': process.pid, 'processGroup': process.pid,
             'descendantsSettled': False, 'signals': [],
             'custody': 'Retain this exact hosted allocation and raw results; no replay or unowned PID scan.'}
    receipt.write_text(json.dumps(value, indent=2) + '\n')
    for signum, seconds in ((signal.SIGTERM, 60), (signal.SIGKILL, 10)):
        if process.returncode is None:
            try:
                os.killpg(process.pid, signum)
                value['signals'].append(signal.Signals(signum).name)
            except ProcessLookupError:
                value['groupObservedAbsent'] = True
            except PermissionError:
                value['signalPermissionDenied'] = True
        try:
            await asyncio.wait_for(asyncio.shield(process.wait()), seconds)
            break
        except TimeoutError:
            continue
    value['directExitCode'] = process.returncode
    receipt.write_text(json.dumps(value, indent=2) + '\n')


def export_native_receipts(root, destination):
    """Evidence-only copies at exact relative paths; never copy a home or venv."""
    allowed = (
        'runtime-installed.json', 'runtime.toml', 'runtime.lock', 'runtime-project.json',
        'profiles-qualified.json', 'validated.json', 'runtime-base.toml', 'runtime-sources.json',
        'runtime-install-overrides.txt', 'runtime-install-policy.json', 'profile-attempt.json',
        'profiles.json', 'selected-source-declarations.json', 'foundation/profile-characteristics.json',
    )
    candidates = [root / 'collector' / name for name in ('pyproject.toml', 'uv.lock', 'resolution.json')]
    candidates += [root / 'home/updates/active.json']
    generations, expected = set(), {}
    for name in ('old-frozen.json', 'old-ready.json'):
        path = root / name
        if not path.is_file():
            continue
        assert not path.is_symlink() and path.stat().st_size <= 64 * 1024**2
        value = json.loads(path.read_bytes())
        generations.update(value[key] for key in ('parentGeneration', 'generation') if key in value)
        for folder, rows in value.get('receipts', {}).items():
            for relative, facts in rows.items():
                if 'sha256' in facts:
                    expected[str(Path(folder) / relative)] = facts
    assert len(generations) <= 2
    for generation in sorted(generations):
        assert re.fullmatch('[a-f0-9]{32}', generation)
        folder = root / 'home/updates/releases' / generation
        candidates += [folder / name for name in allowed]
    # Profile indexes and immutable-source binding receipts are original
    # evidence too. Bound their exact owner and count, not arbitrary home scans.
    profiles = list((root / 'home/updates/profiles').glob('*.json'))
    bindings = [path for generation in generations for path in
                (root / 'home/updates/releases' / generation / 'foundation/cache/.source-bindings').glob('*.json')]
    custody = list(root.glob('*-custody.json')) + list((root / 'cold-skill-inputs').glob('*-custody.json'))
    assert len(profiles) <= 16 and len(bindings) <= 256 and len(custody) <= 64
    candidates += profiles + bindings + custody
    rows, missing, total = {}, [], 0
    export = {'schema': 1, 'complete': False, 'files': rows, 'missing': missing,
              'meaning': 'original receipt bytes only; qualified homes/interpreters remain at final runner paths'}
    try:
        for path in dict.fromkeys(candidates):
            relative = path.relative_to(root).as_posix()
            if not path.exists():
                missing.append(relative)
                continue
            assert path.is_file() and not path.is_symlink() and path.resolve().is_relative_to(root.resolve())
            size = path.stat().st_size
            assert size <= 16 * 1024**2
            total += size
            assert total <= 64 * 1024**2
            raw = path.read_bytes()
            facts = {'sha256': hashlib.sha256(raw).hexdigest(), 'size': len(raw)}
            original = expected.get(str(path))
            if original is not None:
                assert facts == original, 'Original OLD receipt changed before evidence export'
            target = destination / 'receipts' / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            assert not target.exists()
            target.write_bytes(raw)
            assert hashlib.sha256(target.read_bytes()).hexdigest() == facts['sha256']
            assert path.read_bytes() == raw, 'Source receipt changed while exporting'
            rows[relative] = {**facts, 'originalSnapshotMatched': original is not None}
        # Missing optional/early-failure records are named, never fabricated.
        if (root / 'old-ready.json').exists():
            required = ('runtime-installed.json', 'runtime.toml', 'runtime.lock',
                        'runtime-project.json', 'profiles-qualified.json')
            assert all(f'home/updates/releases/{generation}/{name}' in rows
                       for generation in generations for name in required)
            assert all('collector/' + name in rows for name in ('pyproject.toml', 'uv.lock', 'resolution.json'))
        export['complete'] = True
    finally:
        export['bytes'] = total
        (destination / 'receipt-export.json').write_text(json.dumps(export, sort_keys=True, indent=2) + '\n')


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
