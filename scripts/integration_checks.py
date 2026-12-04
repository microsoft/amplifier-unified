"""Select owned integration checks and require execution, including collection.

The ordinary host suite may lack optional dependencies. Its designated integration
owner may not silently skip them. Integration preparation is separate and its
receipts accompany JUnit. Fast PR checks share prepared dependencies on one
runner and test concurrently; no check retries failed work.
"""
from __future__ import annotations

import argparse
import fnmatch
import hashlib
import json
import os
from pathlib import Path
import re
import selectors
import signal
import subprocess
import sys
import tempfile
import time
import tomllib
import xml.etree.ElementTree as ET

ROOT = Path(__file__).resolve().parents[1]
MANIFEST = ROOT / 'scripts/integration-coverage.json'


def manifest():
    return json.loads(MANIFEST.read_text())


def select_lanes(changed=None, coverage=None, *, include_manual=False):
    coverage = coverage or manifest()
    return [{'lane': name, 'os': lane['runner']} for name, lane in coverage['lanes'].items()
            if lane['mode'] in ({'automatic', 'manual'} if include_manual else {'automatic'}) and (changed is None or any(
                fnmatch.fnmatchcase(path, pattern)
                for path in changed for pattern in coverage['commonPaths'] + lane['paths']))]


def release_only_changes(changed, base, head):
    """Prove a version-only preparation, not a branch/label or evidence waiver.

    Fast checks still validate release identity and rebuild/compare every static
    asset. Compare all dependency/build metadata, ignoring only this app's version.
    """
    metadata = {'pyproject.toml', 'uv.lock', 'amplifier_web/__init__.py'}
    if not metadata <= set(changed) or any(
        path not in metadata and path != 'amplifier_web/release-notes.json'
        and not path.startswith(('amplifier_web/static/', 'docs/'))
        and not ('/' not in path and path.endswith('.md')) for path in changed
    ):
        return False

    def read(revision, path):
        return subprocess.check_output(['git', 'show', f'{revision}:{path}'], cwd=ROOT).decode()

    def normalized(revision):
        project = tomllib.loads(read(revision, 'pyproject.toml'))
        version = project['project'].pop('version')
        if project['project']['name'] != 'amplifier-unified' or not isinstance(version, str):
            raise ValueError('Not the application project')
        lock = tomllib.loads(read(revision, 'uv.lock'))
        local, = [row for row in lock['package'] if row['name'] == 'amplifier-unified']
        if local['source'] != {'editable': '.'} or local.pop('version') != version:
            raise ValueError('Not the matching local application lock record')
        init = read(revision, 'amplifier_web/__init__.py')
        init, count = re.subn(r'^__version__ = "' + re.escape(version) + r'"$',
                              '__version__ = "<release>"', init, flags=re.MULTILINE)
        if count != 1:
            raise ValueError('Not the matching application version declaration')
        return version, (project, lock, init)

    try:
        old_version, old = normalized(base)
        new_version, new = normalized(head)
        return old_version != new_version and old == new
    except (OSError, subprocess.CalledProcessError, ValueError, KeyError, TypeError):
        return False  # Missing/malformed comparison keeps the ordinary owners.


def revision_changes(base, head, *, merge_base=True):
    """Return a proven PR comparison, or None when it is unavailable."""
    if not all(re.fullmatch(r'[0-9a-f]{40}', value or '') for value in (base, head)):
        return None
    try:
        ancestor = (subprocess.check_output(['git', 'merge-base', base, head], cwd=ROOT, text=True).strip()
                    if merge_base else base)
        changed = subprocess.check_output(
            ['git', 'diff', '--no-renames', '--name-only', '-z', ancestor, head], cwd=ROOT).decode().split('\0')
        changed = [path for path in changed if path]
    except (OSError, subprocess.CalledProcessError, UnicodeError):
        return None
    return changed, ancestor


def select_revision_lanes(base, head, *, include_manual=False):
    """PR selection; absent/unavailable comparisons retain the full matrix."""
    comparison = revision_changes(base, head)
    if comparison is None:
        return select_lanes(include_manual=include_manual)
    changed, ancestor = comparison
    if release_only_changes(changed, ancestor, head):
        return []
    return select_lanes(changed, include_manual=include_manual)


def frontend_test_scope(base, head):
    # Exact trees suffice in a shallow PR merge checkout. A changed newer base
    # conservatively keeps full tests instead of requiring historical ancestry.
    comparison = revision_changes(base, head, merge_base=False)
    if comparison is not None and release_only_changes(*comparison, head):
        return 'release-smoke'
    return 'full'


def frontend_commands(scope):
    selected = ROOT / '.build/web-client'
    return ([(['node', '--test', 'tests/build-identity.test.mjs',
                   'tests/build-discovery.test.mjs', 'tests/update-release-summary.test.mjs'], selected)]
                if scope == 'release-smoke' else
                [(['npm', 'test', '--prefix', '.build/web-client'], ROOT),
                 (['npm', 'test', '--prefix', 'tests/web'], ROOT)])


def test_frontend(base, head, output=None):
    scope = frontend_test_scope(base, head)
    print('Frontend test scope: ' + scope, flush=True)
    for command, cwd in frontend_commands(scope):
        result = subprocess.run(command, cwd=cwd)
        if result.returncode:
            return result.returncode
    if output:
        with output.open('a') as stream:
            stream.write('scope=' + scope + '\n')
    return 0


def python_commands(scope):
    commands = []
    pytest = ['uv', 'run', '--no-sync', 'pytest', '-q']
    if scope == 'release-smoke':
        commands += [[sys.executable, 'scripts/release.py', 'plan'], pytest + [
            'tests/test_release_notes.py::test_packaged_history_has_current_release_and_retains_initial_changes']]
    else:
        # One pytest session imports the shared owners once. Keep every selector
        # and its order; report the slowest cases so hosted costs remain visible.
        commands += [pytest + ['--durations=15',
            'tests/test_release_automation.py', 'tests/test_consumer_release_assets.py',
            'tests/test_consumer_release_handoff.py', 'tests/test_platform_release.py',
            'tests/test_release_availability.py', 'tests/test_windows_release_handoff.py',
            'tests/test_consumer_runtime_delivery.py', 'tests/test_upgrade_probe_compat.py',
            'tests/test_windows_consumer_release.py', 'tests/test_historical_web_layout.py',
            'tests/test_release_qualification.py', 'tests/test_frontend_release_proof.py',
            'tests/test_frontend_build_artifact.py', 'tests/test_goal_peer_junit.py',
            'tests/test_post_release_checks.py', 'tests/test_composed_release_smoke.py',
            'tests/test_integration_checks.py',
            'tests/test_integration_clients.py', 'tests/test_browser_check_runner.py',
            'tests/test_chat_reference_qualification.py', 'tests/test_active_client_diagnostics.py',
            'tests/test_installer_script.py',
            'tests/test_access_mode.py', 'tests/test_configuration_authority.py',
            'tests/test_host_agent_definitions.py', 'tests/test_default_capability_policy.py',
            'tests/test_reset_retention.py', 'tests/test_execution_repair.py',
            # The nightly lanes run on no pull request; the code that decides them does.
            # The last item compares the case counts that qualify_default_installed.py
            # states for the two helper files above with those files: a new case
            # there needs the new count in the same pull request.
            'tests/test_nightly_results.py',
            'tests/test_default_installed_adapter.py'
            '::test_residual_helper_expected_counts_match_the_two_current_modules']]
    return [(command, ROOT) for command in commands]


def collection_command(scope):
    """Collect every test file and run no case.

    The commands above name their test files, and the nightly lanes run on no
    pull request. So a test file that pytest can no longer import, for example
    after a helper that it imports was removed, passed every check here.
    """
    if scope != 'full':
        return None  # A version-only preparation changes no Python file.
    # Lowest priority: it runs while both lanes test, and at normal priority it
    # took their processors (the frontend tests needed 156 s and not 84 s on
    # the hosted runner). No cache plugin: the tests own that folder meanwhile.
    return ['nice', '-n', '19', 'uv', 'run', '--no-sync', 'pytest', '-q', '--collect-only',
            '-p', 'no:cacheprovider', 'tests']


def run_fast_lane(name, scope):
    commands = python_commands(scope) if name == 'python' else frontend_commands(scope)
    collect = collection_command(scope) if name == 'python' else None
    if not collect:
        return run_commands(name, commands)
    # Beside the tests and not after them: the frontend lane ends first, and
    # the collection then has processors that nothing else uses. The output
    # waits in a file, so the two never mix. The process stays in this lane's
    # group, which the parent stops on cancellation; leaving the block waits
    # for it.
    print(f'[{name}] beside the tests: ' + ' '.join(collect), flush=True)
    with tempfile.TemporaryFile() as log, subprocess.Popen(
            collect, cwd=ROOT, stdout=log, stderr=subprocess.STDOUT) as collection:
        result = run_commands(name, commands)
        collected = collection.wait()
        log.seek(0)
        output = log.read()
    lines = output.splitlines(keepends=True)
    if collected:
        # pytest lists every collected case first. Its errors follow that list.
        lines = lines[next((at for at, line in enumerate(lines)
                            if line.startswith(b'=') and b' ERRORS ' in line), 0):]
    else:
        lines = lines[-1:]  # Only how many cases it found.
    print(f'[{name}] collection of every test file: ' + ('failed' if collected else 'complete'), flush=True)
    sys.stdout.buffer.write(b''.join(lines))
    sys.stdout.buffer.flush()
    return result or collected


def run_commands(name, commands):
    for command, cwd in commands:
        print(f'[{name}] ' + ' '.join(command), flush=True)
        result = subprocess.run(command, cwd=cwd)
        if result.returncode:
            return result.returncode
    return 0


def parallel_fast_checks(scope):
    return _parallel_commands({name: [sys.executable, str(Path(__file__).resolve()), 'fast-lane',
                                     '--lane', name, '--scope', scope]
                               for name in ('python', 'frontend')})


def _parallel_commands(commands):
    """Stream isolated lane pipes; cancellation cleans only their owned groups."""
    if os.name != 'posix':
        raise ValueError('Parallel checks require the configured POSIX runner')
    from array import array
    import fcntl
    import termios

    processes = {}

    def forward(fd, limit=65536):
        chunk = os.read(fd, limit)
        if chunk:
            sys.stdout.buffer.write(chunk)
            sys.stdout.buffer.flush()
        return len(chunk)

    def interrupt(signum, frame):
        raise KeyboardInterrupt
    previous = signal.signal(signal.SIGTERM, interrupt)
    output = selectors.DefaultSelector()
    try:
        for name, command in commands.items():
            processes[name] = subprocess.Popen(
                command, cwd=ROOT, start_new_session=True,
                stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
            output.register(processes[name].stdout, selectors.EVENT_READ)
        # Node makes its inherited pipe nonblocking while it runs. Separate
        # pipes keep that flag out of Python's stdout and this sole log writer.
        # Drain both while they run, in bounded chunks without line buffering.
        while output.get_map():
            for key, _ in output.select(timeout=.1):
                if not forward(key.fd):
                    output.unregister(key.fileobj)
                    key.fileobj.close()
            for process in processes.values():
                stream = process.stdout
                if stream.closed or os.waitid(os.P_PID, process.pid,
                        os.WEXITED | os.WNOWAIT | os.WNOHANG) is None:
                    continue
                # A descendant can keep the pipe open after its lane exits.
                # Drain only this snapshot, not an endless descendant stream.
                # Do not reap the leader before the existing group cleanup.
                pending = array('i', [0])
                fcntl.ioctl(stream.fileno(), termios.FIONREAD, pending, True)
                remaining = pending[0]
                while remaining:
                    consumed = forward(stream.fileno(), min(remaining, 65536))
                    if not consumed:
                        break
                    remaining -= consumed
                output.unregister(stream)
                stream.close()
        return {name: process.wait() for name, process in processes.items()}
    finally:
        # Stop interrupted lanes before reaping their leaders. A completed and
        # reaped process ID is never used to signal a possibly unrelated group.
        unfinished = [process for process in processes.values() if process.returncode is None]
        for process in unfinished:
            try:
                os.killpg(process.pid, signal.SIGTERM)
            except ProcessLookupError:
                pass
        deadline = time.monotonic() + 5
        for process in unfinished:
            # Observe exit without reaping: the leader keeps its PID reserved
            # while a descendant may still ignore TERM in this exact group.
            while (os.waitid(os.P_PID, process.pid, os.WEXITED | os.WNOWAIT | os.WNOHANG) is None
                   and time.monotonic() < deadline):
                time.sleep(.01)
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            process.wait()
        signal.signal(signal.SIGTERM, previous)
        output.close()
        for process in processes.values():
            process.stdout.close()


def fast_checks(base, head, output=None):
    # Repeat the cheap exact-tree selection after shared dependency setup. Only
    # the executed scope becomes proof; the later build must not race readers.
    scope = frontend_test_scope(base, head)
    print('Fast test scope: ' + scope, flush=True)
    results = parallel_fast_checks(scope)
    outcomes = {name: 'success' if code == 0 else 'failure' for name, code in results.items()}
    if output:
        with output.open('a') as stream:
            for name, value in {'scope': scope, **outcomes}.items():
                stream.write(f'{name}={value}\n')
    print(json.dumps({'scope': scope, 'exitCodes': results}), flush=True)
    return int(any(results.values()))


def release_runtime_commands(lane, python, output):
    """The same two fresh-runtime suites and their independent proof readers."""
    if lane == 'surface':
        tests = ['tests/test_app_guidance.py', 'tests/test_host_children.py',
                 'tests/test_child_image_policy.py', 'tests/test_child_resume_admission.py',
                 'tests/test_host_components.py', 'tests/test_runtime_module_cache.py',
                 'tests/test_steering_runtime.py', 'tests/test_worker_background_naming.py']
        validator = [sys.executable, 'scripts/integration_checks.py', 'check',
                     '--lane', 'release-runtime', '--junit', str(output / 'results.xml')]
    elif lane == 'goal-peer':
        tests = ['tests/test_goal_peer_continuation.py', 'tests/test_task_goal_runtime.py']
        validator = [sys.executable, 'scripts/check_goal_peer_junit.py', str(output / 'results.xml')]
    else:
        raise ValueError('Unknown release runtime lane')
    return [([python, '-m', 'pytest', *tests, '-q',
              '--junitxml=' + str(output / 'results.xml'),
              '--basetemp=' + str(output / 'tmp'), '-o', 'cache_dir=' + str(output / 'cache')], ROOT),
            (validator, ROOT)]


def run_release_runtime_lane(lane, python, output):
    # An interrupted attempt's JUnit or traces cannot become this run's proof.
    output.mkdir()
    os.environ['UNIFIED_RUNTIME_PYTHON'] = python
    if lane == 'goal-peer':
        os.environ['GOAL_PEER_EVIDENCE'] = str(output / 'traces')
    else:
        os.environ.pop('GOAL_PEER_EVIDENCE', None)
    return run_commands(lane, release_runtime_commands(lane, python, output))


def release_runtime_checks(python, output):
    # No environment installation or graph mutation occurs while these readers
    # run. The caller records the unchanged graph only after both have settled.
    output.mkdir()
    results = _parallel_commands({name: [sys.executable, str(Path(__file__).resolve()),
        '--root', str(ROOT), 'release-runtime-lane', '--lane', name,
        '--python', python, '--output', str(output / name)]
        for name in ('surface', 'goal-peer')})
    result = {'exitCodes': results, 'passed': not any(results.values())}
    (output / 'results.json').write_text(json.dumps(result, sort_keys=True) + '\n')
    print(json.dumps(result), flush=True)
    return int(not result['passed'])


def verify_junit(path, selectors):
    root = ET.parse(path).getroot()
    if any(n.tag in {'failure', 'error', 'skipped'} for n in root.iter()):
        raise ValueError('Integration results contain a failure, error, or unexpected skip')
    for suite in root.iter('testsuite'):
        if any(int(suite.get(key, '0')) for key in ('failures', 'errors', 'skipped')):
            raise ValueError('Integration suite counters report a failure, error, or skip')
    cases = list(root.iter('testcase'))
    if not cases:
        raise ValueError('Integration report contains no executed cases')
    identities = [(c.get('classname', ''), c.get('name', '')) for c in cases]
    for selector in selectors:
        file, _, function = selector.partition('::')
        module = file.removesuffix('.py').replace('/', '.')
        if not any((cls == module or cls.startswith(module + '.')) and
                   (not function or name == function or name.startswith(function + '['))
                   for cls, name in identities):
            raise ValueError('Required integration selector did not execute: ' + selector)
    return len(cases)


def source_identity(revision=None):
    # Include served assets and browser fixtures as well as Python. Hash all
    # file types in source directories so an image/WASM/HTML dependency cannot
    # silently escape provenance merely because it is not executable code.
    excluded = {'__pycache__', 'node_modules', '.pytest_cache', '.git', 'output'}
    directories = [*ROOT.glob('amplifier_*'), ROOT / 'scripts', ROOT / 'tests',
                   ROOT / '.github/workflows', ROOT / 'packages', ROOT / 'components']
    files = sorted({p for parent in directories if parent.is_dir() for p in parent.rglob('*')
                    if p.is_file() and not excluded.intersection(p.relative_to(ROOT).parts)} |
                   {ROOT / 'pyproject.toml', ROOT / 'uv.lock'} |
                   {p for p in (ROOT / 'bundle.yaml',) if p.is_file()})
    digest = hashlib.sha256()
    for path in files:
        digest.update(str(path.relative_to(ROOT)).encode() + b'\0' + path.read_bytes() + b'\0')
    if revision is None:
        result = subprocess.run(['git', 'rev-parse', 'HEAD'], cwd=ROOT, text=True, capture_output=True)
        revision = result.stdout.strip() if result.returncode == 0 else 'unversioned-archive'
    return {'baseRevision': revision, 'testedSourceDigest': digest.hexdigest()}


def run_lane(lane, python, output, environment=None, revision=None):
    spec = manifest()['lanes'][lane]
    if spec.get('command'):
        raise ValueError('This lane has an explicit qualification runner: ' + ' '.join(spec['command']))
    output.mkdir(parents=True, exist_ok=True)
    junit = output / 'junit.xml'
    # Never accept a stale successful report after an interrupted or empty run.
    junit.unlink(missing_ok=True)
    receipt = output / 'result.json'
    receipt.unlink(missing_ok=True)
    env = os.environ.copy()
    env.update(environment or {})
    command = [python, '-m', 'pytest', *spec['selectors'], '-q', '--tb=short',
               '--junitxml=' + str(junit)]
    result = {'lane': lane, 'selectors': spec['selectors'], 'exitCode': None,
              **source_identity(revision),
              'passed': False}
    try:
        completed = subprocess.run(command, cwd=ROOT, env=env)
        result['exitCode'] = completed.returncode
        after = source_identity(revision)
        result['sourceUnchanged'] = all(result[key] == value for key, value in after.items())
        if not result['sourceUnchanged']:
            result['sourceAfter'] = after
            raise ValueError('Integration source changed during test execution')
        result['tests'] = verify_junit(junit, spec['selectors'])
        if completed.returncode:
            raise ValueError('pytest exited unsuccessfully')
        result['passed'] = True
    except (OSError, ValueError, ET.ParseError) as error:
        result['error'] = str(error)
    receipt.write_text(json.dumps(result, indent=2) + '\n')
    print(json.dumps(result))
    return 0 if result['passed'] else 1


def main():
    global ROOT, MANIFEST
    # A historical publication keeps current scheduling in release-tools while
    # reading tests and validators from the explicitly selected checkout.
    selection = argparse.ArgumentParser(add_help=False)
    selection.add_argument('--root', type=Path)
    selected, _ = selection.parse_known_args()
    previous = ROOT, MANIFEST
    try:
        if selected.root is not None:
            ROOT = selected.root.resolve()
            MANIFEST = ROOT / 'scripts/integration-coverage.json'
        return _main(selection)
    finally:
        ROOT, MANIFEST = previous


def _main(selection):
    parser = argparse.ArgumentParser(description=__doc__, parents=[selection])
    commands = parser.add_subparsers(dest='command', required=True)
    plan = commands.add_parser('plan')
    plan.add_argument('--changed', type=Path, help='newline-separated changed paths; absent means all automated lanes')
    plan.add_argument('--base', help='Exact PR base SHA for content-aware release preparation selection')
    plan.add_argument('--head', help='Exact PR head SHA; unavailable comparisons retain ordinary coverage')
    plan.add_argument('--include-manual', action='store_true', help='Also report affected manual owners; does not execute them')
    scope = commands.add_parser('fast-scope', help='Prove version-only preparation before selecting unchanged Fast checks')
    scope.add_argument('--base')
    scope.add_argument('--head')
    scope.add_argument('--output', type=Path)
    fast = commands.add_parser('fast-check', help='Run both required Fast lanes on one runner')
    fast.add_argument('--base')
    fast.add_argument('--head')
    fast.add_argument('--output', type=Path)
    lane = commands.add_parser('fast-lane', help='Internal child of the combined Fast check')
    lane.add_argument('--lane', choices=('python', 'frontend'), required=True)
    lane.add_argument('--scope', choices=('full', 'release-smoke'), required=True)
    runtime = commands.add_parser('release-runtime-check', help='Run both fresh publisher runtime suites')
    runtime.add_argument('--python', required=True)
    runtime.add_argument('--output', type=Path, required=True)
    runtime_lane = commands.add_parser('release-runtime-lane', help='Internal publisher runtime child')
    runtime_lane.add_argument('--lane', choices=('surface', 'goal-peer'), required=True)
    runtime_lane.add_argument('--python', required=True)
    runtime_lane.add_argument('--output', type=Path, required=True)
    frontend = commands.add_parser('frontend-test')
    frontend.add_argument('--base', help='Exact PR base; absent means full frontend tests')
    frontend.add_argument('--head', help='Exact PR head; absent means full frontend tests')
    frontend.add_argument('--output', type=Path, help='Append successful test scope to GitHub outputs')
    run = commands.add_parser('run')
    run.add_argument('--lane', choices=manifest()['lanes'], required=True)
    run.add_argument('--python', default=sys.executable)
    run.add_argument('--output', type=Path, required=True)
    run.add_argument('--env-json', type=Path)
    run.add_argument('--source-revision', help='Base revision for an exported source tree; exact tested bytes are also hashed')
    check = commands.add_parser('check')
    check.add_argument('--lane', choices=manifest()['lanes'], required=True)
    check.add_argument('--junit', type=Path, required=True)
    args = parser.parse_args()
    if args.command == 'fast-check':
        return fast_checks(args.base, args.head, args.output)
    if args.command == 'fast-lane':
        return run_fast_lane(args.lane, args.scope)
    if args.command == 'release-runtime-check':
        return release_runtime_checks(args.python, args.output)
    if args.command == 'release-runtime-lane':
        return run_release_runtime_lane(args.lane, args.python, args.output)
    if args.command == 'fast-scope':
        scope = frontend_test_scope(args.base, args.head)
        if args.output:
            with args.output.open('a') as stream:
                stream.write('scope=' + scope + '\n')
        print(json.dumps({'scope': scope}))
        return 0
    if args.command == 'frontend-test':
        return test_frontend(args.base, args.head, args.output)
    if args.command == 'plan':
        lanes = (select_revision_lanes(args.base, args.head, include_manual=args.include_manual)
                 if args.base is not None or args.head is not None else
                 select_lanes(args.changed.read_text().splitlines() if args.changed else None,
                              include_manual=args.include_manual))
        print(json.dumps({'include': lanes}))
        return 0
    if args.command == 'check':
        print(f"{verify_junit(args.junit, manifest()['lanes'][args.lane]['selectors'])} passed; no skips")
        return 0
    return run_lane(args.lane, args.python, args.output.resolve(),
                    json.loads(args.env_json.read_text()) if args.env_json else None, args.source_revision)


if __name__ == '__main__':
    raise SystemExit(main())
