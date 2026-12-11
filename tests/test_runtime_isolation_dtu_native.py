"""Fixed runtime-isolation integration through the qualified hosted lifecycle."""
import asyncio
import hashlib
import io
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

pytestmark = pytest.mark.skipif(os.environ.get('CHECK_SUITE') != 'runtime-isolation-native',
                               reason='Manual runtime-isolation-native owns this hosted guest')


def native_location(root, run_id):
    """Choose a short FINAL path before qualification, not a relocated home."""
    assert re.fullmatch(r'[0-9]+', run_id)
    destination = root.parent / ('n' + run_id)
    endpoint = destination / 'tmp' / f'amplifier-handoff-{os.getuid()}' / 'h-12345678' / 'control.sock'
    assert len(os.fsencode(endpoint)) <= 103, 'Hosted final path exceeds Foundation socket budget'
    return destination


async def test_runtime_isolation_in_independent_prepared_guest(monkeypatch):
    root = Path(os.environ['CLEANUP_NATIVE_ROOT']).resolve()
    output = Path(os.environ['CLEANUP_NATIVE_OUTPUT']).resolve()
    source = Path(os.environ['NATIVE_SOURCE_ROOT']).resolve()
    native_root = native_location(root, os.environ['GITHUB_RUN_ID'])
    rebuilding = 'nativeRebuild' in json.loads((source / 'tests/fixtures/runtime_isolation_inputs.json').read_bytes())
    if rebuilding:
        comparison, retired, inputs = rebuilt_portable(root, output, source)
    else:
        comparison, retired, inputs = reused_portable(root, output, source)
    assert comparison['buildPassed'] is True
    assert comparison['native'] == 'unrun'
    preflight = json.loads((root / 'native-namespace-preflight.json').read_bytes())
    assert preflight['passed'] and preflight['uid'] == os.getuid()
    args = [sys.executable, '-B', '-I', str(source / 'tests/fixtures/runtime_isolation_packaged.py'),
        '--hosted-inputs', str(inputs), '--hosted-root', str(native_root),
        '--retirement', str(output / 'original/runtime-isolation-guest.json'),
        '--harness-source-witness', str(output / ('rebuild-delivery.json' if rebuilding else 'reuse-delivery.json')),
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
            if (root / name).is_file():
                shutil.copyfile(root / name, evidence / name)
    native = json.loads((output / 'hosted-native-result.json').read_bytes())
    assert code == 0 and native['passed'], native
    assert native['scope'] == ('qualification' if rebuilding else 'startup-diagnostic')
    assert native['fullQualification'] is rebuilding
    assert not list(evidence.rglob('*-custody.json')), 'UNKNOWN descendant custody prevents qualification'
    exported = json.loads((evidence / 'receipt-export.json').read_bytes())
    assert not any(name.endswith('-custody.json') for name in exported['files']), 'UNKNOWN descendant custody in receipt TAR'
    # A native pass does not erase source-test failure/skip evidence.
    assert comparison['passed'] and retired['passed'], comparison


def reused_portable(root, output, source):
    """Original retirement is a reuse witness, not a DTU on this allocation."""
    contract = json.loads((source / 'tests/fixtures/runtime_isolation_inputs.json').read_bytes())
    reuse = contract['nativeReuse']
    original = Path(os.environ['RUNNER_TEMP']).resolve() / 'runtime-isolation-original'
    raw = (output / 'original/runtime-isolation-guest.json').read_bytes()
    assert {'sha256': hashlib.sha256(raw).hexdigest(), 'size': len(raw)} == reuse['files']['runtime-isolation-guest.json']
    retired = json.loads(raw)
    assert retired['cleanupComplete'] and retired['absence']['observation']['absenceConfirmed']
    assert retired['absence']['observation']['admissionSettled']
    owner = retired['finalOwner']
    assert not owner.get('pendingRequest') and owner['status'] == 'retired' and owner['environmentState'] == 'removed'
    assert owner['preparationCleanup']['complete'] and owner['guestRemoval']['retention']['verified']
    assert owner['guestRemovalBinding']['snapshot']['source_head'] == reuse['applicationRevision']
    # Read this retirement before installing any application package. Importing
    # native_cleanup_fixture here would require a bootstrap app graph, needlessly
    # rebuilding Git wheels before the original wheelhouse can be extracted.
    dependencies = retired['dependencyAfter']
    assert dependencies['complete'] is True and not dependencies['candidates'] and not dependencies['protectedIds']
    artifact = retired['portableArchive']
    assert {k: artifact[k] for k in ('sha256', 'size')} == reuse['files']['runtime-isolation-artifacts.tar']
    archived, = [r for r in owner['guestRemoval']['archives'] if r['source'] == '/artifacts']
    assert archived['verified'] and archived['sha256'] == artifact['sha256'] and archived['bytes'] == artifact['size']
    inputs = root / 'portable-native-inputs'
    comparison = import_portable({**artifact, 'path': str(original / 'runtime-isolation-artifacts.tar')}, inputs,
                                 comparison_output=output / 'original/comparison.json')
    handoff_raw = (inputs / 'handoff.json').read_bytes()
    assert hashlib.sha256(handoff_raw).hexdigest() == reuse['handoffSha256']
    handoff = json.loads(handoff_raw)
    expected = {k: v for k, v in contract.items() if k not in {'nativeReuse', 'nativeRebuild'}}
    assert handoff['authored'] == {**expected, 'candidate': reuse['applicationRevision']}
    assert handoff['candidate'] == handoff['applications']['candidate']['revision'] == reuse['applicationRevision']
    assert handoff['applications']['baseline']['revision'] == contract['baseline']
    candidate = handoff['applications']['candidate']['wheel']
    assert handoff['files'][candidate] == reuse['files']['dist/' + Path(candidate).name]
    assert comparison['passed'] and comparison['buildPassed'] and retired['passed']
    # Preserve all original member bytes and labels. The separate current
    # witness is the only new harness binding; it is not app qualification.
    shutil.copyfile(inputs / 'handoff.json', output / 'original/handoff.json')
    return comparison, retired, inputs


def rebuilt_portable(root, output, source):
    """New producer binding is separate from the fixed original import."""
    sys.path.insert(0, str(source / 'tests/fixtures'))
    from runtime_isolation_rebuild import HARNESS, KIND, facts
    result = json.loads((output / 'rebuild-result.json').read_bytes())
    folder = output / 'new-candidate/portable'
    assert Path(result['inputs']) == folder and result['native'] == 'unrun' and not result['published']
    witness = json.loads((output / 'rebuild-delivery.json').read_bytes())
    current = subprocess.check_output(['git', '-C', str(source), 'rev-parse', 'HEAD'], text=True).strip()
    assert witness['schema'] == 1 and witness['kind'] == KIND and witness['purpose'] == 'qualification'
    assert witness['applicationRevision'] == witness['harnessRevision'] == current
    assert witness['newDtuCreated'] is False and witness['originalNativePassed'] is False
    assert witness['harness'] == {name: facts(source / name)['sha256'] for name in HARNESS}
    original = root / 'portable-native-inputs'
    assert facts(original / 'handoff.json')['sha256'] == witness['original']['handoffSha256']
    assert facts(folder / 'handoff.json')['sha256'] == witness['handoffSha256']
    handoff = json.loads((folder / 'handoff.json').read_bytes())
    old = json.loads((original / 'handoff.json').read_bytes())
    assert handoff['candidate'] == handoff['applications']['candidate']['revision'] == current
    assert handoff['applications']['baseline'] == old['applications']['baseline']
    assert handoff['newGraph'] == old['newGraph'] and handoff['wheels'] == old['wheels']
    producer = witness['producer']
    assert producer['path'] == 'evidence/new-candidate/producer.json'
    assert facts(folder / producer['path']) == {k: producer[k] for k in ('sha256', 'size')}
    for name, key in (('baseline-cache-results.json', 'baseline'), ('candidate-source-results.json', 'candidate'),
                      ('transport-results.json', 'transport')):
        path = folder / 'evidence/new-candidate' / name
        assert facts(path) == witness['sourceChecks'][key]
        assert json.loads(path.read_bytes())['accepted'] is True
    comparison = json.loads((output / 'original/comparison.json').read_bytes())
    retired_path = output / 'original/runtime-isolation-guest.json'
    assert facts(retired_path) == witness['original']['files']['runtime-isolation-guest.json']
    return comparison, json.loads(retired_path.read_bytes()), folder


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
    """Finite evidence TAR keeps dot-directory receipts through artifact upload."""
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
    archive_path = destination / 'receipts.tar'
    archive = tarfile.open(archive_path, 'x')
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
            member = tarfile.TarInfo(relative)
            member.size, member.mode = len(raw), 0o600
            archive.addfile(member, io.BytesIO(raw))
            assert path.read_bytes() == raw, 'Source receipt changed while exporting'
            rows[relative] = {**facts, 'originalSnapshotMatched': original is not None}
        # Missing optional/early-failure records are named, never fabricated.
        if (root / 'old-ready.json').exists():
            required = ('runtime-installed.json', 'runtime.toml', 'runtime.lock',
                        'runtime-project.json', 'profiles-qualified.json')
            assert all(f'home/updates/releases/{generation}/{name}' in rows
                       for generation in generations for name in required)
            assert all('collector/' + name in rows for name in ('pyproject.toml', 'uv.lock', 'resolution.json'))
        archive.close()
        with tarfile.open(archive_path) as saved:
            assert set(saved.getnames()) == set(rows)
            for member in saved.getmembers():
                raw = saved.extractfile(member).read()
                assert rows[member.name]['size'] == len(raw)
                assert rows[member.name]['sha256'] == hashlib.sha256(raw).hexdigest()
        export['complete'] = True
    finally:
        archive.close()
        with archive_path.open('rb') as stream:
            export['archive'] = {'name': archive_path.name, 'size': archive_path.stat().st_size,
                                 'sha256': hashlib.file_digest(stream, 'sha256').hexdigest()}
        export['bytes'] = total
        (destination / 'receipt-export.json').write_text(json.dumps(export, sort_keys=True, indent=2) + '\n')


def import_portable(artifact, destination, *, comparison_output=None):
    """Extract only an exact finite portable handoff, never a saved runtime home."""
    archive = Path(artifact['path'])
    with archive.open('rb') as stream:
        assert hashlib.file_digest(stream, 'sha256').hexdigest() == artifact['sha256']
    assert archive.stat().st_size == artifact['size'] and not destination.exists()
    with tarfile.open(archive) as source:
        members = source.getmembers()
        comparisons = [m for m in members if m.isfile() and m.name.endswith('/comparison.json')]
        assert len(comparisons) == 1 and comparisons[0].size < 1024**2
        comparison_raw = source.extractfile(comparisons[0]).read()
        comparison = json.loads(comparison_raw)
        if comparison_output is not None:
            comparison_output.write_bytes(comparison_raw)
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
