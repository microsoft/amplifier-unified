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


def candidate_health(root, evidence, fixture):
    """Retain immediate readiness before the installed owner's bounded wait."""
    observations = []
    command = root / 'bin/amplifier-unified.exe'
    for kind, options in (('immediate', []), ('bounded-wait', ['--wait', '60'])):
        row = {'kind': kind}
        observations.append(row)
        started = time.monotonic()
        try:
            value = json.loads(fixture.call([command, 'service', 'status', *options, '--json'], cwd=root))
            row['result'] = value
            assert all(value.get(key) is True for key in ('ok', 'processVerified', 'responding')), value
            return value
        except RuntimeError as error:
            row['error'] = str(error)[:4000]
            if kind == 'bounded-wait':
                raise
        finally:
            row['seconds'] = time.monotonic() - started
            try:
                fixture.save(evidence / 'candidate-health-observations.json', observations)
            except Exception:
                pass  # Observation storage cannot replace the real health result.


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
    observed = candidate_health(root, evidence, fixture)
    assert windows_service.task_state(home)['instances'] == 1
    result = {'stage': 'candidate-active', 'baseline': baseline, 'candidate': candidate,
              'generation': generation, 'python': str(generations.executable(selected)),
              'qualifiedPackages': len(qualified['componentGraph']), 'health': observed,
              'limits': ['A locally selected private candidate, not public release discovery.',
                         'Generation owner promotion occurs while the real task is stopped.']}
    fixture.save(evidence / 'update-stage.json', result)
    return result


async def wait_automatic(read, save, *, timeout=600, poll=5, clock=time.monotonic, sleep=asyncio.sleep):
    """Observe one real host request; never submit, retry or repair it."""
    deadline, identity, previous = clock() + timeout, None, None
    while True:
        facts = read()
        request, record = facts.get('request'), facts.get('record')
        if request:
            if identity is None:
                identity = request['id']
            assert request['id'] == identity, 'A different automatic request replaced this attempt'
            if request.get('status') == 'closed':
                save(facts)
                assert request.get('result') == 'refreshed', facts
                assert record and record.get('request') == identity, facts
                assert record.get('state') == 'settled' and record.get('result') == 'refreshed', facts
                assert record.get('stoppedApp') is True, facts
                return facts
        if facts != previous:
            save(facts)
            previous = facts
        remaining = deadline - clock()
        assert remaining > 0, 'Automatic sealed-payload refresh did not settle; no replay was attempted'
        await sleep(min(poll, remaining))


async def automatic_refresh(root, selected, baseline, evidence, group, fixture):
    """Let the actual host and scheduled helper complete one offline refresh.

    The fixture supplies the locally selected update's prepared/acknowledged
    boundary after real readiness, as the legacy native fixture does. It never
    writes a refresh request, host hold, helper record or scheduler definition.
    """
    from amplifier_web import application_generations as generations
    from amplifier_web import windows_app_recovery as recovery, windows_consumer_payload as native
    from amplifier_web import windows_launcher_refresh as owner, windows_launcher_task as task
    from amplifier_web import windows_task_runtime as runtime
    from amplifier_web.windows_installation import saved_port
    home = root / 'app'
    assert owner.read_json(home, owner.REQUEST) is None
    assert task.query(home)[0]['exists'] is False
    service = owner.TaskService(home)
    owner._task_environment(service, home)
    old_run = runtime.read(service.spec)
    assert old_run and old_run['phase'] == 'listening'
    original_port = saved_port(home)
    proof = native.record(home)
    bootstrap = generations.bootstrap_identity(root / 'host/python')
    target = {**{key: selected[key] for key in ('revision', 'generation')}, 'attemptId': uuid.uuid4().hex}
    await asyncio.to_thread(service.stop)
    # Capture the ordinary update confirmation boundary while stopped, never
    # pretend the real host has already acknowledged or granted a refresh hold.
    recovery.prepare(service.spec, {'schema': 1, 'run': old_run, 'target': target}, {
        'pointer': None, 'bootstrap': bootstrap, 'installation': bootstrap,
        'identity': {'version': baseline['version'], 'revision': baseline['revision'],
                     'instanceId': uuid.uuid4().hex},
        'graph': proof['componentGraph'], 'extras': proof['extras'], 'artifact': baseline['delivery']})
    assert recovery.read(service.spec)['status'] == 'prepared'
    await asyncio.to_thread(service.start)
    assert await service.ready(90)
    assert recovery.read(service.spec)['status'] == 'prepared'
    assert owner.read_json(home, owner.REQUEST) is None
    assert recovery.acknowledge(service.spec, target)
    fixture.save(evidence / 'automatic-confirmation.json', {
        'target': target, 'status': 'acknowledged-after-real-readiness',
        'hostRun': runtime.read(service.spec),
        'limits': 'Fixture-selected update confirmation; no public release discovery or app-generation rollback claim.'})
    observer = fixture.load('packaged_follow_observer', ROOT / 'tests/fixtures/windows_launcher_follow_native.py')
    def observation():
        return {'request': owner.read_json(home, owner.REQUEST),
                'record': owner.read_json(home, owner.RECORD),
                'appState': observer.app_state(home)}
    settled = await wait_automatic(observation,
        lambda value: fixture.save(evidence / 'automatic-observation.json', value))
    # Settled host receipt must be followed by real authenticated readiness and
    # helper retirement. A timeout is evidence, never a request to run it again.
    current = owner.TaskService(home)
    assert current.spec == service.spec and saved_port(home) == original_port
    assert await current.ready(90)
    deadline = time.monotonic() + 120
    while task.query(home)[0]['exists']:
        assert time.monotonic() < deadline, 'The automatic helper did not retire'
        await asyncio.sleep(5)
    assert owner.unfinished(home) is None
    assert native.read(root)['revision'] == selected['revision']
    assert generations.active(home) is None
    from amplifier_web.windows_service import _launch_python
    python, active = _launch_python(current.spec)
    assert Path(python) == root / 'host/python/pythonw.exe' and active is None
    # Query the active firewall with the newly installed private interpreter too.
    code = "import json,runpy,sys; print(json.dumps(runpy.run_path(sys.argv[1])['prove'](sys.argv[2],sys.argv[3])))"
    network = json.loads(fixture.call([root / 'host/python/python.exe', '-B', '-I', '-c', code,
        ROOT / 'tests/fixtures/consumer_windows_network.py', root / 'host', group], cwd=root))
    result = {'ok': True, 'state': 'refreshed', 'ready': True, 'running': True,
              'mode': 'actual-host-and-scheduled-helper', **settled,
              'networkBoundaryAfterRefresh': network, 'helperRetired': True,
              'stablePayloadSelected': True, 'port': original_port,
              'limits': ['Locally selected update with fixture confirmation after actual readiness.',
                         'No refresh request, hold, helper result or scheduler definition was forged.']}
    fixture.save(evidence / 'automatic-result.json', result)
    return result


def candidate_first_chat(root, evidence, group, fixture):
    """Qualify the final installed payload, even when its build stopped at scan."""
    from amplifier_web import windows_consumer_payload as native
    output = root / 'updated-first-chat-proof'
    chat = None
    try:
        fixture.call([root / 'host/python/python.exe', '-B', '-I',
            ROOT / 'tests/fixtures/consumer_first_chat.py', '--payload', root / 'host',
            '--manifest-sha256', native.read(root)['delivery']['manifestSha256'],
            '--output', output, '--qualified-home', root / 'app',
            '--windows-firewall-group', group], cwd=root, timeout=420)
    finally:
        path = output / 'first-chat-result.json'
        if path.is_file():
            chat = json.loads(path.read_bytes())
            fixture.save(evidence / 'updated-first-chat-result.json', chat)
    assert chat and all(chat.get(key) is True for key in ('ok', 'workersExited', 'payloadUnchanged'))
    assert chat['completedGenerations'] == 1
    assert chat['source'] == native.read(root)['revision']
    return {key: value for key, value in chat.items() if key not in {'events', 'workerStderr'}}


async def refresh(root, evidence, group, fixture, *, automatic=False):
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
    # Cover prospective executables in both the final host and pre-stop staging
    # sibling slots before either manual or automatic refresh can execute them.
    rel_exes = [path.relative_to(runtime.folder) for path in sorted(runtime.folder.rglob('*.exe'))]
    next_staging = owner._free_staging(home, root).name
    staging_slots = dict.fromkeys((next_staging, 'launcher-not-used', 'launcher-not-used-2', 'launcher-not-used-3'))
    slots = ('host', *staging_slots) if automatic else tuple(staging_slots)
    destinations = [root / slot / rel for slot in slots for rel in rel_exes]
    assert destinations and int(fixture.firewall('add', group, destinations)) >= len(destinations)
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
        if automatic:
            result['stage'] = 'automatic sealed-payload refresh'
            fixture.save(evidence / 'update-result.json', result)
            completed = await automatic_refresh(root, selected, baseline, evidence, group, fixture)
        else:
            with observe_payload_refresh(owner, evidence, fixture), observe_task_lifecycle(service, evidence, fixture):
                completed = await owner.refresh(service, home, wait=90)
        result['finalAttempt'] = completed
        assert completed['ok'] is True and completed['state'] == 'refreshed', completed
        assert completed['ready'] is True and completed['running'] is True
        assert native.read(root)['revision'] == staged['candidate']['source']
        assert native.runtime(root).manifest['source'] == staged['candidate']['source']
        assert generations.active(home) is None
        from amplifier_web.windows_service import _launch_python
        python, active = _launch_python(service.spec)
        assert Path(python) == root / 'host/python/pythonw.exe' and active is None
        assert marker.read_bytes() == original_data
        assert owner.unfinished(home) is None
        result['stage'] = 'installed candidate authenticated health'
        result['installedHealth'] = fixture.installed_health(
            root, candidate_source=staged['candidate']['source'])
        if automatic:
            result['stage'] = 'updated Work first chat'
            fixture.save(evidence / 'update-result.json', result)
            result['updatedFirstChat'] = candidate_first_chat(root, evidence, group, fixture)
        result.update(ok=True, stage='complete', refresh=completed, dataPreserved=True,
                      distinctSourcePayloads=True, realTask=True,
                      limits=['Readiness failure was injected; restoration and subsequent readiness are real.',
                              'No interactive setup, certificate prompt, browser pairing or public release claimed.'])
    finally:
        service.ready = original_ready
        fixture.save(evidence / 'update-result.json', result)
    return result



def preserved_repair_files(root):
    """Hash only this disposable installation's saved work and trust identity."""
    selected = []
    for folder in ('app/sessions', 'app/config/tls', 'shared'):
        base = root / folder
        if base.exists():
            selected.extend(path for path in base.rglob('*') if path.is_file())
    selected.extend(root / name for name in ('app/retained-data.txt', 'app/config/server.yaml',
        'app/config/settings.yaml', 'app/updates/active.json'))
    return {path.relative_to(root).as_posix(): hashlib.sha256(path.read_bytes()).hexdigest()
            for path in sorted(set(selected)) if path.is_file()}


async def repair(root, evidence, group, fixture):
    """Actual stopped same-release repair, failed audit and explicit retry."""
    from amplifier_web import application_generations as generations, updates
    from amplifier_web import windows_consumer as consumer, windows_consumer_payload as native
    from amplifier_web import windows_consumer_upgrade as upgrade, windows_launcher_refresh as owner
    from amplifier_web import windows_service
    from amplifier_web.consumer_runtime import load_runtime
    from amplifier_web.deployment import write_private
    home, stage, selection = root / 'app', root / 'new', root / 'new.json'
    assert Path(sys.prefix) == stage / 'python'
    selected = json.loads(selection.read_bytes())
    original = native.read(root)
    assert (selected['version'], selected['source'], selected['delivery']) == (
        original['version'], original['revision'], original['delivery'])
    runtime = load_runtime(stage, expected_sha256=original['delivery']['manifestSha256'])
    os.environ.update(consumer.environment(root, original))
    os.environ.update(runtime.environment())
    network = fixture.load('repair_network_proof', ROOT / 'tests/fixtures/consumer_windows_network.py')
    report = {'ok': False, 'stage': 'staged network boundary', 'sameRelease': True,
              'source': original['revision'], 'version': original['version']}
    try:
        report['networkBoundary'] = network.prove(stage, group)
        task, spec = windows_service._read(home)
        assert spec is not None
        registration, xml = spec.registration_id, task['xml']
        report['stage'] = 'ordinary owned stop'
        stopped = await upgrade.maintain(root, selection, stage, stop=True)
        assert stopped['stopped'] and stopped['stopPreserved']
        assert generations.active(home) is None
        # This is saved synthetic work, not a user chat or another provider call.
        state = home / 'sessions/repair-native-proof'
        write_private(state / 'configuration.json', json.dumps({'model': 'unchanged-test-model'}), owned_root=home)
        write_private(state / 'transcript.jsonl', b'{"role":"user","content":"retained"}\n', owned_root=home)
        write_private(state / 'control.json', json.dumps({'stopRevision': 1, 'queue': ['held']}), owned_root=home)
        preserved = preserved_repair_files(root)
        receipts = {name: (root / name).read_bytes() for name in owner.RECEIPTS}
        old_python = root / 'host/python/python.exe'
        old_python.unlink()  # The actual old interpreter is gone before repair.
        snapshot = native.repair_snapshot(root / 'host', expected_sha256=original['delivery']['manifestSha256'])
        report['stage'] = 'failed same-release replacement'
        injected = []
        async def fail_audit(*args, **options):
            if 'amplifier_web.windows_consumer' in map(str, args) and '--audit' in map(str, args):
                injected.append(True)
                raise RuntimeError('fixture: final audit refused')
            return await updates.process(*args, **options)
        failed = await upgrade.maintain(root, selection, stage, process=fail_audit)
        assert injected == [True] and not failed['ok'] and failed['rolledBack'] and failed['settled']
        assert not failed['running'] and not failed['ready'] and not old_python.exists()
        assert native.repair_snapshot(root / 'host', expected_sha256=original['delivery']['manifestSha256']) == snapshot
        assert preserved_repair_files(root) == preserved
        assert all((root / name).read_bytes() == raw for name, raw in receipts.items())
        original_terminal = (home / 'config/services' / owner.JOURNAL).read_bytes()
        report['rollback'] = failed
        fixture.save(evidence / 'repair-result.json', report)
        report['stage'] = 'explicit fresh repair using staged interpreter'
        diagnostic = root / ('upgrade-' + uuid.uuid4().hex + '-previous.json')
        result = await upgrade.maintain(root, selection, stage,
            retry_completed=hashlib.sha256(original_terminal).hexdigest(), retry_evidence=diagnostic)
        assert result['ok'] and result['committed'] and result['stopPreserved']
        assert not result['started'] and not result['running'] and not result['ready']
        assert diagnostic.read_bytes() == original_terminal
        assert native.runtime(root).manifest == runtime.manifest and generations.active(home) is None
        assert old_python.read_bytes() == (stage / 'python/python.exe').read_bytes()
        assert preserved_repair_files(root) == preserved
        after, observed = windows_service._read(home)
        assert observed.registration_id == registration and after['xml'] == xml and after['instances'] == 0
        journal = (home / 'config/services' / owner.JOURNAL).read_bytes()
        report.update(ok=True, stage='complete', repair=result, preservedFileCount=len(preserved),
            preservedFilesDigest=hashlib.sha256(json.dumps(preserved, sort_keys=True).encode()).hexdigest(),
            registrationPreserved=True, taskDefinitionPreserved=True, missingOldPython=True,
            priorFailurePreserved=True, stoppedUntilExplicitStart=True,
            journalSha256=hashlib.sha256(journal).hexdigest(),
            selectionSha256=hashlib.sha256(selection.read_bytes()).hexdigest(),
            limits=['One audit failure was injected; all file, qualification, rollback and retry effects are real.',
                    'Saved work is synthetic; no interactive Setup, real provider or public discovery is claimed.'])
        return report
    finally:
        fixture.save(evidence / 'repair-result.json', report)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--root', type=Path, required=True)
    parser.add_argument('--evidence', type=Path, required=True)
    parser.add_argument('--phase', choices=('stage', 'refresh', 'repair'), required=True)
    parser.add_argument('--candidate', type=Path)
    parser.add_argument('--firewall-group')
    parser.add_argument('--automatic-refresh', action='store_true')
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
        elif args.phase == 'repair':
            result = asyncio.run(repair(args.root, args.evidence, args.firewall_group, fixture))
        else:
            result = asyncio.run(refresh(args.root, args.evidence, args.firewall_group, fixture,
                                         automatic=args.automatic_refresh))
    print(json.dumps(result))


if __name__ == '__main__':
    main()
