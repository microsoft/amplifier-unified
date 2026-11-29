"""Two exact private payloads through the real Windows generation/refresh owners.

This subject is called only by windows_packaged_host_native.py inside its owned
hosted installation. It uses the ordinary file/graph qualification and real task,
not a service stand-in. The readiness failure is injected deliberately. Published
channel selection, interactive setup and a real provider remain separate checks.
"""
from __future__ import annotations

import argparse
import asyncio
from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import sys
import time
import traceback
import uuid

ROOT = Path(__file__).resolve().parents[2]


def task_snapshot(service, *, scheduler=False):
    """Read bounded native ownership evidence; never send a control request."""
    from amplifier_web import windows_task_runtime as runtime
    result = {'at': time.time()}
    def capture(name, read):
        try:
            result[name] = read()
        except Exception as error:
            result[name] = {'errorType': type(error).__name__}
    for name in (runtime.RECEIPT, runtime.STOP, runtime.RECOVERY_STOP):
        capture(name, lambda name=name: runtime.read(service.spec, name))
    record = result.get(runtime.RECEIPT)
    if isinstance(record, dict) and 'pid' in record:
        def observed_process():
            with runtime.process(record['pid']) as actual:
                return None if actual is None else {
                    **{key: actual[key] for key in ('pid', 'created', 'image')},
                    'matches': runtime.matches(record, actual), 'exited': actual['exited']()}
        capture('process', observed_process)
    if scheduler:
        capture('task', lambda: {key: value for key, value in
            service._service._read(service.home)[0].items()
            if key in {'state', 'instances', 'lastResult', 'exists'}})
        capture('failure', lambda: runtime.last_failure(service.spec))
        capture('output', lambda: runtime.read_log(service.spec)[-12000:])
    return result


@contextmanager
def observe_task_lifecycle(service, evidence, fixture, *, snapshot=task_snapshot):
    """Observe the installed start/stop outcome without changing or retrying it."""
    originals = {name: getattr(service, name) for name in ('start', 'stop')}
    observations = []
    path = evidence / ('task-lifecycle-diagnostics-' +
        str(len(list(evidence.glob('task-lifecycle-diagnostics-*.json'))) + 1) + '.json')
    def safe_snapshot(*, scheduler=False):
        try:
            return snapshot(service, scheduler=scheduler)
        except Exception as error:
            return {'errorType': type(error).__name__}
    def wrap(name, original):
        def observed(*args, **kwargs):
            row = {'operation': name, 'before': safe_snapshot()}
            observations.append(row)
            started = time.monotonic()
            try:
                return original(*args, **kwargs)
            except BaseException as error:
                row.update(errorType=type(error).__name__,
                           traceback=traceback.format_exc(limit=16)[-12000:])
                raise
            finally:
                row['seconds'] = time.monotonic() - started
                row['after'] = safe_snapshot(scheduler='errorType' in row)
                try:
                    fixture.save(path, observations)
                except Exception:
                    pass
        return observed
    for name, original in originals.items():
        setattr(service, name, wrap(name, original))
    try:
        yield
    finally:
        for name, original in originals.items():
            setattr(service, name, original)


@contextmanager
def observe_payload_refresh(owner, evidence, fixture):
    """Retain the original installed failure without altering its outcome."""
    original = owner._refresh_payload
    observations = []
    path = evidence / ('payload-refresh-diagnostics-' +
                       str(len(list(evidence.glob('payload-refresh-diagnostics-*.json'))) + 1) + '.json')

    async def observed(service, home, selected, previous, root, receipts,
                       process, stopped, state):
        observation = {
            'ownerFile': str(owner.__file__),
            'ownerSha256': hashlib.sha256(Path(owner.__file__).read_bytes()).hexdigest(),
            'home': str(home), 'root': None if root is None else str(root),
            'launcher': str(service.launcher),
            'receiptKeys': sorted(receipts),
            'receiptBytes': {key: None if value is None else len(value)
                             for key, value in receipts.items()},
        }
        observations.append(observation)
        try:
            return await original(service, home, selected, previous, root,
                                  receipts, process, stopped, state)
        except BaseException as error:
            observation.update(errorType=type(error).__name__,
                               traceback=traceback.format_exc(limit=16)[-12000:])
            raise
        finally:
            observation['step'] = state.get('step')
            try:
                fixture.save(path, observations)
            except Exception:
                pass  # Diagnostic storage must not replace the original outcome.

    owner._refresh_payload = observed
    try:
        yield
    finally:
        owner._refresh_payload = original


async def stage(root, candidate, group, evidence, fixture):
    from amplifier_web import application_generations as generations, consumer_updates
    from amplifier_web import windows_consumer as consumer, windows_consumer_payload as native, windows_service
    from amplifier_web.updates import process
    baseline = native.read(root)
    if baseline['revision'] == candidate['source']:
        raise ValueError('A real launcher refresh needs two different exact payload revisions.')
    home = root / 'app'
    os.environ.update(consumer.environment(root, consumer.installation(root)[1]))
    command = root / 'bin/amplifier-unified.exe'
    fixture.call([command, 'service', 'stop'], cwd=root)
    assert windows_service.task_state(home)['instances'] == 0
    assert generations.active(home) is None
    generation = uuid.uuid4().hex
    folder = generations.directory(home, candidate['source'], generation)
    blocked = False

    async def isolated_process(*arguments, **options):
        nonlocal blocked
        if not blocked:
            # stage_candidate has copied/validated all files before its first
            # probe. Block every new executable path before any can execute.
            executables = sorted((folder / 'payload').rglob('*.exe'))
            assert executables and Path(arguments[0]) in executables
            assert int(fixture.firewall('add', group, executables)) >= len(executables)
            blocked = True
        return await process(*arguments, **options)

    qualified = await consumer_updates.stage_candidate(home, Path(candidate['archive']),
        delivery=candidate['delivery'], revision=candidate['source'], version=candidate['version'],
        target='windows-x86_64', generation=generation, run=isolated_process)
    assert blocked
    selected = generations.promote(home, qualified, root / 'host/python')
    generations.verify_candidate(selected)
    fixture.call([command, 'service', 'start'], cwd=root)
    observed = json.loads(fixture.call([command, 'service', 'status', '--json'], cwd=root))
    assert all(observed.get(key) is True for key in ('ok', 'processVerified', 'responding'))
    assert windows_service.task_state(home)['instances'] == 1
    result = {'stage': 'candidate-active', 'baseline': baseline, 'candidate': candidate,
              'generation': generation, 'python': str(generations.executable(selected)),
              'qualifiedPackages': len(qualified['componentGraph']), 'health': observed,
              'limits': ['A locally selected private candidate, not public release discovery.',
                         'Generation owner promotion occurs while the real task is stopped.']}
    fixture.save(evidence / 'update-stage.json', result)
    return result


async def refresh(root, evidence, group, fixture):
    from amplifier_web import application_generations as generations
    from amplifier_web import consumer_updates, windows_consumer_payload as native, windows_launcher_refresh as owner
    home = root / 'app'
    selected = generations.active(home)
    assert Path(sys.prefix).resolve() == selected['prefix'].resolve()
    staged = json.loads((evidence / 'update-stage.json').read_bytes())
    assert selected['revision'] == staged['candidate']['source']
    baseline = native.read(root)
    assert baseline == staged['baseline']
    qualified = json.loads((selected['folder'] / 'validated.json').read_bytes())
    runtime = consumer_updates.selected_runtime(selected['folder'], qualified)
    network = fixture.load('update_network_proof', ROOT / 'tests/fixtures/consumer_windows_network.py')
    network_proof = network.prove(runtime.folder, group)
    os.environ.update(runtime.environment())
    service = owner.TaskService(home)
    owner._task_environment(service, home)
    original_ready = service.ready
    injected = []
    marker = home / 'retained-data.txt'
    original_data = marker.read_bytes()
    pointer = (home / 'updates/application-active.json').read_bytes()

    async def failed_candidate_readiness(wait):
        # Both readiness attempts fail only after the candidate actually became
        # the launcher. Restored baseline readiness still uses the real owner.
        if native.read(root)['revision'] == staged['candidate']['source']:
            injected.append(True)
            return False
        return await original_ready(wait)

    service.ready = failed_candidate_readiness
    result = {'ok': False, 'stage': 'injected readiness failure', 'candidate': staged['candidate'],
              'networkBoundary': network_proof}
    try:
        with observe_payload_refresh(owner, evidence, fixture), observe_task_lifecycle(service, evidence, fixture):
            failed = await owner.refresh(service, home, wait=90)
        result['initialAttempt'] = failed
        assert len(injected) == 2, failed
        assert failed['ok'] is False and failed['state'] == 'rolled-back', failed
        assert failed['settled'] is True and await original_ready(90)
        assert native.read(root) == baseline
        assert (home / 'updates/application-active.json').read_bytes() == pointer
        assert marker.read_bytes() == original_data
        native.runtime(root)  # restored complete inventory, not version text alone
        result['rollback'] = failed
        result['stage'] = 'successful refresh'
        service.ready = original_ready
        with observe_payload_refresh(owner, evidence, fixture), observe_task_lifecycle(service, evidence, fixture):
            completed = await owner.refresh(service, home, wait=90)
        result['finalAttempt'] = completed
        assert completed['ok'] is True and completed['state'] == 'refreshed', completed
        assert completed['ready'] is True and completed['running'] is True
        assert native.read(root)['revision'] == staged['candidate']['source']
        assert native.runtime(root).manifest['source'] == staged['candidate']['source']
        rebound = generations.active(home)
        assert rebound['revision'] == staged['candidate']['source']
        assert rebound['bootstrap'] == generations.bootstrap_identity(root / 'host/python')
        assert marker.read_bytes() == original_data
        assert owner.unfinished(home) is None
        result.update(ok=True, stage='complete', refresh=completed, dataPreserved=True,
                      distinctSourcePayloads=True, realTask=True,
                      limits=['Readiness failure was injected; restoration and subsequent readiness are real.',
                              'No interactive setup, certificate prompt, browser pairing or public release claimed.'])
    finally:
        service.ready = original_ready
        fixture.save(evidence / 'update-result.json', result)
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--root', type=Path, required=True)
    parser.add_argument('--evidence', type=Path, required=True)
    parser.add_argument('--phase', choices=('stage', 'refresh'), required=True)
    parser.add_argument('--candidate', type=Path)
    parser.add_argument('--firewall-group')
    args = parser.parse_args()
    assert sys.platform == 'win32' and os.environ.get('GITHUB_ACTIONS') == 'true'
    import importlib.util
    spec = importlib.util.spec_from_file_location('packaged_native_fixture', ROOT / 'tests/fixtures/windows_packaged_host_native.py')
    fixture = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(fixture)
    helpers = fixture.load('update_native_helpers', ROOT / 'tests/fixtures/manual_app_handoff_native.py')
    helpers.require_ci()
    assert args.root.parent == helpers.canonical_temp() and args.root.name.startswith('pkg-')
    with helpers.token_user_default_owner():
        if args.phase == 'stage':
            result = asyncio.run(stage(args.root, json.loads(args.candidate.read_bytes()),
                                       args.firewall_group, args.evidence, fixture))
        else:
            result = asyncio.run(refresh(args.root, args.evidence, args.firewall_group, fixture))
    print(json.dumps(result))


if __name__ == '__main__':
    main()
