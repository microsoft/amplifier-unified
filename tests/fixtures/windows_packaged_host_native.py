"""Hosted native complete-host acceptance using the existing installation owner.

The runner assembles setup's already verified private layout, then executes the
installed audit, compiled command, ordinary runtime preparation and real task.
This is not a Windows 11 setup-window, browser, trust-dialog or model test.
Scoped firewall rules block external IPv4/IPv6 for the private Python/uv/Git
programs. No system-wide network, certificate trust or execution policy changes.
"""
from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import sys
import time
from urllib.parse import urlsplit
import uuid

ROOT = Path(__file__).resolve().parents[2]


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def call(argv, **options):
    result = subprocess.run(list(map(str, argv)), capture_output=True, text=True, encoding='utf-8',
                            errors='replace', timeout=options.pop('timeout', 180), **options)
    if result.returncode:
        raise RuntimeError(f'{Path(str(argv[0])).name} failed ({result.returncode}): {result.stdout[-5000:]} {result.stderr[-3000:]}')
    return result.stdout.strip()


def save(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, indent=2) + '\n', encoding='utf-8')


def firewall(operation, group, programs=()):
    value = json.dumps(dict(group=group, programs=list(map(str, programs))))
    script = "$ErrorActionPreference='Stop'; $v=$env:PACKAGED_FIREWALL_INPUT | ConvertFrom-Json; "
    if operation == 'add':
        # Deliberately exclude loopback; app readiness remains real pinned HTTPS.
        script += "foreach($p in $v.programs) { New-NetFirewallRule -DisplayName $v.group -Group $v.group -Direction Outbound -Action Block -Program $p -RemoteAddress '0.0.0.0-126.255.255.255','128.0.0.0-255.255.255.255','::2-ffff:ffff:ffff:ffff:ffff:ffff:ffff:ffff' -Enabled True | Out-Null }; @(Get-NetFirewallRule -Group $v.group).Count"
    else:
        script += "Get-NetFirewallRule -Group $v.group -ErrorAction SilentlyContinue | Remove-NetFirewallRule; if(Get-NetFirewallRule -Group $v.group -ErrorAction SilentlyContinue) {throw 'rules remain'}"
    return call(['powershell.exe', '-NoProfile', '-NonInteractive', '-Command', script],
                env={**os.environ, 'PACKAGED_FIREWALL_INPUT': value})


def health_evidence(value, *, source):
    """Keep the real installed CLI's private, authenticated Windows health proof."""
    assert re.fullmatch(r'[a-f0-9]{40}', source)
    assert all(value.get(key) is True for key in ('ok', 'responding', 'probeAttempted', 'processVerified')), value
    assert value.get('service') == 'running' and urlsplit(value.get('url', '')).scheme == 'https'
    assert type(value.get('pid')) is int and value['pid'] > 0 and value.get('created')
    return {'status': 'passed', 'source': source,
            **{key: value[key] for key in ('service', 'url', 'pid', 'created', 'probeAttempted', 'processVerified')},
            'publicUrlsVerified': value.get('publicUrlsVerified', False),
            'trustImported': False, 'browserAcceptance': False}


def installed_health(root, *, candidate_source):
    """Use the installed command after refresh, with the selected source bound."""
    from amplifier_web import windows_consumer_payload as native
    source = native.read(root)['revision']
    assert source == candidate_source
    result = json.loads(call([root / 'bin/amplifier-unified.exe', 'service', 'status', '--wait', '60', '--json'],
                             cwd=root))
    return health_evidence(result, source=source)


def maintenance_cleanup_source():
    """Use the exact cleanup program that the selected native Setup ships."""
    source = (ROOT / 'scripts/windows_bootstrap_native.cs').read_text(encoding='utf-8')
    matches = re.findall(r'internal const string MaintenanceCleanupCode=@"((?:[^"]|"")*)";', source)
    assert len(matches) == 1, 'The selected Setup must own one maintenance cleanup program'
    code = matches[0].replace('""', '"')
    compile(code, '<native-setup-cleanup>', 'exec')
    return code


def repair_current(root, args, group, output, helpers):
    """Repair this exact installed release from its original private payload."""
    from amplifier_web import windows_consumer_payload as native
    from amplifier_web.consumer_bundles import stage_archive
    from amplifier_web.deployment import write_private
    plan = json.loads((args.producer / 'windows-consumer-plan.json').read_bytes())
    receipt = native.read(root)
    assert (plan['version'], plan['source'], plan['delivery']) == (
        receipt['version'], receipt['revision'], receipt['delivery'])
    assert plan['delivery']['sha256'] == args.archive_sha256
    assert plan['delivery']['manifestSha256'] == args.manifest_sha256
    assert all(not (root / name).exists() for name in ('new', 'new.json', 'new.zip'))
    code = maintenance_cleanup_source()
    with helpers.token_user_default_owner():
        write_private(root / 'new.json', json.dumps(plan), owned_root=root)
        shutil.copyfile(args.archive, root / 'new.zip')
        stage_archive(root / 'new.zip', root / 'new',
                      expected_archive_sha256=args.archive_sha256,
                      expected_sha256=args.manifest_sha256, target='windows-x86_64')
    executables = sorted((root / 'new').rglob('*.exe'))
    assert executables and int(firewall('add', group, executables)) >= len(executables)
    subject = ROOT / 'tests/fixtures/windows_packaged_update_native.py'
    result = json.loads(call([root / 'new/python/python.exe', '-B', '-I', subject,
        '--root', root, '--evidence', output, '--phase', 'repair',
        '--firewall-group', group], cwd=root, timeout=900))
    assert result['ok'] and result['missingOldPython'] and result['priorFailurePreserved']
    # The staged interpreter has exited. Setup runs cleanup from the restored
    # stable interpreter, then offers a separate ordinary start to the person.
    stable_python = root / 'host/python/python.exe'
    with helpers.token_user_default_owner():
        cleaned = json.loads(call([stable_python, '-B', '-I', '-c', code, root,
            result['journalSha256'], result['selectionSha256']], cwd=root, timeout=180))
    assert cleaned == {'ok': True, 'cleaned': True, 'started': False}
    assert all(not (root / name).exists() for name in ('new', 'new.json', 'new.zip'))
    result.update(stagedCleanup=cleaned, stagedFilesRemoved=True,
                  cleanupProgramSha256=hashlib.sha256(code.encode()).hexdigest())
    save(output / 'repair-result.json', result)
    with helpers.token_user_default_owner():
        result['normalStart'] = json.loads(call([stable_python, '-B', '-I',
            ROOT / 'tests/fixtures/windows_consumer_entry_trace.py', '--root', root,
            '--output', output / 'repair-start-trace.json'], cwd=root / 'workspace', timeout=600))
    assert result['normalStart']['background'] is True
    result['installedHealth'] = installed_health(root, candidate_source=plan['source'])
    native.runtime(root)
    result.update(explicitStartReady=True, payloadUnchanged=True)
    save(output / 'repair-result.json', result)
    return result


def child(root, output, cleanup=False, firewall_group=None):
    assert sys.platform == 'win32' and Path(sys.prefix) == root / 'host/python'
    helper = load('packaged_helpers', ROOT / 'tests/fixtures/manual_app_handoff_native.py')
    helper.require_ci()
    from amplifier_web import windows_consumer as consumer, windows_consumer_payload as native
    from amplifier_web import windows_service, windows_uninstall
    from amplifier_web.deployment import write_private
    home = root / 'app'
    with helper.token_user_default_owner():
        if cleanup:
            from amplifier_web import windows_launcher_task
            # The normal owner refuses another installation's task.
            state, spec = windows_service._read(home)
            if spec is not None:
                from types import SimpleNamespace
                observer = load('packaged_cleanup_observer', ROOT / 'tests/fixtures/windows_packaged_update_native.py')
                try:
                    windows_service.uninstall(home)
                finally:
                    try:
                        save(output / 'task-cleanup-state.json', observer.task_snapshot(
                            SimpleNamespace(spec=spec, home=home, _service=windows_service), scheduler=True))
                    except Exception:
                        pass  # Never replace the real uninstall failure with diagnostics.
            state, spec = windows_service._read(home)
            assert spec is None and state['exists'] is False
            # Automatic acceptance can create only this owned helper. Never
            # remove the folder while an unsettled helper still owns it.
            assert windows_launcher_task.remove_task(home)
            assert windows_launcher_task.query(home)[0]['exists'] is False
            return {'taskRemoved': True, 'helperRemoved': True}
        os.environ.update(consumer.environment(root, consumer.installation(root)[1]))
        report = {'status': 'FAIL', 'stage': 'audit', 'externalModelRequests': 0, 'windows11UiAcceptance': False}
        try:
            assert not windows_service._read()[0]['exists'], 'A pre-existing task must remain untouched'
            report['audit'] = consumer.audit(root)
            assert report['audit']['ok'] is True
            write_private(root / windows_uninstall.COMPLETE, json.dumps({
                'schema': 1, 'version': native.read(root)['version'], 'packaged': True}), owned_root=root)
            command = root / 'bin/amplifier-unified.exe'
            report['stage'] = 'external network refusal'
            code = "import socket; s=socket.socket(); s.settimeout(3); r=s.connect_ex(('1.1.1.1',443)); s.close(); print(r); assert r != 0"
            report['blockedExternalConnect'] = int(call([sys.executable, '-B', '-I', '-c', code]))
            report['stage'] = 'first real task start'
            args = [sys.executable, '-B', '-I', ROOT / 'tests/fixtures/windows_consumer_entry_trace.py',
                    '--root', root, '--output', output / 'entry-trace.json']
            report['firstStart'] = json.loads(call(args, cwd=root / 'workspace', timeout=600))
            assert report['firstStart']['background'] is True
            def status():
                # Preserve an immediate observation before the owner's bounded
                # readiness wait. Early background initialization can briefly
                # delay HTTPS; a recovered wait is not an immediate-ready pass.
                observations = report.setdefault('statusObservations', [])
                started = time.monotonic()
                try:
                    value = json.loads(call([command, 'service', 'status', '--json'], cwd=root))
                    observations.append({'kind': 'immediate', 'seconds': time.monotonic() - started,
                                         'result': value})
                except RuntimeError as error:
                    observations.append({'kind': 'immediate', 'seconds': time.monotonic() - started,
                                         'error': str(error)[:4000]})
                    started = time.monotonic()
                    value = json.loads(call([command, 'service', 'status', '--wait', '60', '--json'], cwd=root))
                    observations.append({'kind': 'bounded-wait', 'seconds': time.monotonic() - started,
                                         'result': value})
                assert all(value.get(key) is True for key in ('ok', 'processVerified', 'responding')), value
                return value
            report['firstStatus'] = status()
            report['installedHealth'] = health_evidence(report['firstStatus'], source=native.read(root)['revision'])
            task = windows_service.task_state(home)
            assert task['instances'] == 1
            report['task'] = task
            marker = home / 'retained-data.txt'
            write_private(marker, b'consumer sealed payload data', owned_root=root)
            report['stage'] = 'runtime status through compiled command'
            report['runtime'] = json.loads(call([command, 'runtime', 'status', '--json'], cwd=root, timeout=300))
            assert report['runtime']['ok'] is True and report['runtime']['prepared'] is True
            report['stage'] = 'actual packaged Work first chat'
            first_chat = root / 'first-chat-proof'
            try:
                call([sys.executable, '-B', '-I', ROOT / 'tests/fixtures/consumer_first_chat.py',
                      '--payload', root / 'host', '--manifest-sha256', native.read(root)['delivery']['manifestSha256'],
                      '--output', first_chat, '--qualified-home', home,
                      '--windows-firewall-group', firewall_group], cwd=root, timeout=420)
            finally:
                chat_receipt = first_chat / 'first-chat-result.json'
                if chat_receipt.is_file():
                    chat = json.loads(chat_receipt.read_bytes())
                    report['firstChat'] = {key: value for key, value in chat.items() if key not in {'events', 'workerStderr'}}
                    save(output / 'first-chat-result.json', chat)
            assert chat['ok'] is True and chat['workersExited'] is True and chat['payloadUnchanged'] is True
            assert chat['completedGenerations'] == 1
            report['stage'] = 'repeat start'
            report['secondStart'] = json.loads(call(args, cwd=root / 'workspace', timeout=180))
            report['secondStatus'] = status()
            assert windows_service.task_state(home)['instances'] == 1
            assert marker.read_bytes() == b'consumer sealed payload data'
            report['stage'] = 'stop and resume'
            call([command, 'service', 'stop'], cwd=root)
            assert windows_service.task_state(home)['instances'] == 0
            report['thirdStart'] = json.loads(call(args, cwd=root / 'workspace', timeout=180))
            report['thirdStatus'] = status()
            assert marker.read_bytes() == b'consumer sealed payload data'
            # Full inventory proof after nested runtime/host processes execute.
            native.runtime(root)
            report.update(status='PASS', stage='complete', payloadUnchanged=True)
        finally:
            from amplifier_web import windows_task_runtime
            # Inventory differences are evidence, not permission to remove or
            # ignore new files. They identify a helper that mutated the payload.
            manifest = json.loads((root / 'host/bundle.json').read_bytes())
            expected_paths = {row['path'] for row in manifest['files']} | {'bundle.json'}
            unlisted = [str(path.relative_to(root / 'host')).replace('\\', '/')
                        for path in (root / 'host').rglob('*') if path.is_file()
                        and str(path.relative_to(root / 'host')).replace('\\', '/') not in expected_paths]
            save(output / 'payload-unlisted.json', {'count': len(unlisted), 'paths': sorted(unlisted)[:200]})
            service = {}
            try:
                task, spec = windows_service._read(home)
                service = {'task': {key: value for key, value in task.items() if key != 'xml'}}
                if spec is not None:
                    service['failure'] = windows_task_runtime.last_failure(spec)
                    try:
                        service['output'] = windows_task_runtime.read_log(spec)
                    except FileNotFoundError:
                        service['output'] = None
                    # A child can fail before PrivateLog opens. The supervisor
                    # owns this separate bounded stderr tail; retain it through
                    # the canonical private reader before removing fixture state.
                    from amplifier_web.windows_files import directory
                    with directory(home / 'config/services', owned_root=home, create=False) as private:
                        for name in ('task-launcher-output.log', 'task-launcher-error.json'):
                            try:
                                service[name] = private.read_private(name, limit=128 * 1024).decode('utf-8', 'replace')
                            except FileNotFoundError:
                                service[name] = None
                save(output / 'task-startup.json', service)
            except (OSError, ValueError, RuntimeError) as error:
                service['readError'] = {'errorType': type(error).__name__, 'detail': str(error)[:500]}
                save(output / 'task-startup.json', service)
            # Preserve finite preparation facts before the fixture removes its
            # synthetic app state. These canonical receipts contain phases and
            # sanitized failure classes, never account/configuration contents.
            preparation = []
            for name in ('install-progress.json', 'install-failure.json'):
                for path in sorted((home / 'updates').glob('**/' + name))[:8]:
                    if path.is_file() and path.stat().st_size <= 64 * 1024:
                        preparation.append({'path': str(path.relative_to(home)),
                                            'receipt': json.loads(path.read_bytes())})
            if preparation:
                save(output / 'preparation-receipts.json', preparation)
            save(output / 'result.json', report)
        return report


def run(args):
    assert sys.platform == 'win32' and os.environ.get('GITHUB_ACTIONS') == 'true'
    helpers = load('packaged_helpers', ROOT / 'tests/fixtures/manual_app_handoff_native.py')
    helpers.require_ci()
    sys.path.insert(0, str(ROOT))  # Controller staging only; subject uses installed isolated Python.
    from amplifier_web.consumer_bundles import stage_archive
    from amplifier_web.windows_files import directory
    from amplifier_web.deployment import write_private
    root = helpers.canonical_temp() / ('pkg-' + uuid.uuid4().hex[:8])
    group = 'AmplifierPackaged-' + uuid.uuid4().hex
    output = args.output.resolve()
    save(output / 'ownership.json', {'root': str(root), 'firewallGroup': group})
    report = {'status': 'FAIL', 'stage': 'preparation', 'root': str(root)}
    installed = False
    selected = args
    candidate = None
    if args.automatic_refresh and args.baseline_artifact is None:
        raise ValueError('Automatic refresh qualification requires an exact earlier payload.')
    if args.baseline_artifact is not None:
        # The nominated earlier workflow artifact is kept separate from this
        # run's exact candidate. Never alter either source/version to fake an upgrade.
        current_plan = json.loads((args.producer / 'windows-consumer-plan.json').read_bytes())
        baseline_producer = args.baseline_artifact / 'windows-setup'
        baseline_plan = json.loads((baseline_producer / 'windows-consumer-plan.json').read_bytes())
        assert baseline_plan['source'] != current_plan['source']
        assert baseline_plan['version'] != current_plan['version']
        selected = argparse.Namespace(**vars(args))
        selected.producer = args.baseline_producer or baseline_producer
        selected.producer_source = args.baseline_producer_source
        selected.current_verifier = args.baseline_current_verifier
        selected.archive = args.baseline_artifact / 'archive' / f"amplifier-unified-{baseline_plan['version']}-windows-x86_64.zip"
        selected.archive_sha256 = baseline_plan['delivery']['sha256']
        selected.manifest_sha256 = baseline_plan['delivery']['manifestSha256']
        candidate = {'source': current_plan['source'], 'version': current_plan['version'],
                     'delivery': current_plan['delivery'], 'archive': str(args.archive.resolve())}
        assert candidate['delivery']['sha256'] == args.archive_sha256
        assert candidate['delivery']['manifestSha256'] == args.manifest_sha256
        sys.path.insert(0, str(ROOT / 'scripts'))
        from package_consumer_desktop import verify_windows_setup
        for supplied, plan in ((selected, baseline_plan), (args, current_plan)):
            verify_windows_setup(supplied.producer, supplied.archive, plan,
                supplied.archive_sha256, supplied.manifest_sha256, supplied.producer_source,
                current_verifier=supplied.current_verifier)
        report['baselineSource'] = baseline_plan['source']
        report['candidateSource'] = current_plan['source']
    try:
        with helpers.token_user_default_owner():
            for name in ('', 'app', 'shared', 'ownership', 'capture', 'import', 's', 'workspace',
                         'cache', 'python', 'python-bin', 'tools', 'tool-bin', 'temp', 'uv', 'git', 'bin'):
                with directory(root / name, owned_root=root, create=True):
                    pass
            stage_archive(selected.archive, root / 'host', expected_archive_sha256=selected.archive_sha256,
                          expected_sha256=selected.manifest_sha256, target='windows-x86_64')
            plan = json.loads((selected.producer / 'windows-consumer-plan.json').read_bytes())
            assert plan['delivery']['sha256'] == selected.archive_sha256
            assert plan['delivery']['manifestSha256'] == selected.manifest_sha256
            assert plan['kind'] == 'windows-consumer-packaged'
            uv = shutil.which('uv')
            assert uv
            shutil.copyfile(uv, root / 'uv/uv.exe')
            exec_path = Path(call(['git', '--exec-path']))
            git_root = exec_path.parents[2]
            assert (git_root / 'cmd/git.exe').is_file()
            shutil.copytree(git_root, root / 'git', dirs_exist_ok=True)
            command = root / 'bin/amplifier-unified.exe'
            shutil.copyfile(selected.producer / 'amplifier-unified.exe', command)
            write_private(root / 'consumer-install.json', json.dumps({
                'schema': 2, 'kind': plan['kind'], 'version': plan['version'], 'revision': plan['source'],
                'delivery': plan['delivery'], 'launcherSha256': hashlib.sha256(command.read_bytes()).hexdigest(),
                'uv': str(root / 'uv/uv.exe'), 'git': str(root / 'git/cmd/git.exe')}), owned_root=root)
        installed = True
        programs = sorted(root.rglob('*.exe'))
        report['firewallRules'] = int(firewall('add', group, programs))
        assert report['firewallRules'] == len(programs)
        report['stage'] = 'installed subject'
        raw = call([root / 'host/python/python.exe', '-B', '-I', __file__, '--child', root, '--output', output,
                    '--windows-firewall-group', group],
                   cwd=root, timeout=1200)
        report['subject'] = json.loads(raw)
        assert report['subject']['status'] == 'PASS'
        if candidate is not None:
            report['stage'] = 'two-payload update and rollback'
            request = output / 'update-candidate.json'
            save(request, candidate)
            subject = ROOT / 'tests/fixtures/windows_packaged_update_native.py'
            staged = json.loads(call([root / 'host/python/python.exe', '-B', '-I', subject,
                '--root', root, '--evidence', output, '--phase', 'stage', '--candidate', request,
                '--firewall-group', group], cwd=root, timeout=600))
            # The baseline interpreter has exited before the real refresh can
            # move its directory. The candidate interpreter remains in its own
            # generation throughout both failed and successful transactions.
            report['update'] = json.loads(call([staged['python'], '-B', '-I', subject,
                '--root', root, '--evidence', output, '--phase', 'refresh',
                '--firewall-group', group, *(['--automatic-refresh'] if args.automatic_refresh else [])],
                cwd=root, timeout=1200 if args.automatic_refresh else 900))
            assert report['update']['ok'] is True
        if args.repair_current:
            report['stage'] = 'same-release repair with missing old Python'
            report['repair'] = repair_current(root, args, group, output, helpers)
        report.update(status='PASS', stage='complete')
    finally:
        cleanup = {'taskRemoved': not installed, 'rulesRemoved': False, 'folderRemoved': False}
        errors = []
        if installed:
            try:
                result = call([root / 'host/python/python.exe', '-B', '-I', __file__, '--cleanup-child', root, '--output', output],
                              cwd=root, timeout=180)
                cleanup['taskRemoved'] = json.loads(result)['taskRemoved']
            except Exception as error:
                errors.append(str(error)[-1000:])
        try:
            firewall('remove', group)
            cleanup['rulesRemoved'] = True
        except Exception as error:
            errors.append(str(error)[-1000:])
        try:
            if cleanup['taskRemoved'] and root.exists():
                def writable(function, path, error):
                    os.chmod(path, stat.S_IWRITE)
                    function(path)
                shutil.rmtree('\\\\?\\' + str(root), onexc=writable)
            cleanup['folderRemoved'] = not root.exists()
        finally:
            save(output / 'cleanup.json', {**cleanup, 'errors': errors})
            save(output / 'controller.json', report)
        assert all(cleanup.values()), cleanup
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--archive', type=Path)
    parser.add_argument('--archive-sha256')
    parser.add_argument('--manifest-sha256')
    parser.add_argument('--producer', type=Path)
    parser.add_argument('--producer-source', type=Path)
    parser.add_argument('--current-verifier', action='store_true')
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--baseline-artifact', type=Path,
                        help='Earlier nominated workflow artifact directory for distinct-payload update/rollback')
    parser.add_argument('--baseline-producer', type=Path)
    parser.add_argument('--baseline-producer-source', type=Path)
    parser.add_argument('--baseline-current-verifier', action='store_true')
    parser.add_argument('--automatic-refresh', action='store_true')
    parser.add_argument('--repair-current', action='store_true',
                        help='Qualify same-release repair, failed audit, explicit retry and Setup cleanup')
    parser.add_argument('--child', type=Path)
    parser.add_argument('--windows-firewall-group')
    parser.add_argument('--cleanup-child', type=Path)
    args = parser.parse_args()
    result = child(args.child or args.cleanup_child, args.output, cleanup=bool(args.cleanup_child),
                   firewall_group=args.windows_firewall_group) if (args.child or args.cleanup_child) else run(args)
    print(json.dumps(result))


if __name__ == '__main__':
    main()
