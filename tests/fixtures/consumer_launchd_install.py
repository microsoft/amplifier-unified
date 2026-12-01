"""Real packaged host setup on a disposable macOS runner with PyPI unavailable.

The first-chat fixture separately proves kernel-enforced network isolation.
Here the runner's normal resolver denies the three standard PyPI hostnames to
the fixture and launchd children alike. This is not a general network sandbox.

Imported from 42c5fbdeb6dd1b6350863d8fa644d78a2e071f5c. The GUI fixture
imports only blocked_pypi; this standalone entry uses the current explicit
discover/prepare/activate/observe protocol instead of the older install request.
"""
import argparse
from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import socket
import subprocess
import sys
import time
import uuid


def run(command, *, timeout=180, check=True, input=None):
    return subprocess.run([str(part) for part in command], input=input,
                          capture_output=True, text=True, timeout=timeout, check=check)


def flush_dns():
    run(['/usr/bin/dscacheutil', '-flushcache'])
    run(['sudo', '-n', '/usr/bin/killall', '-HUP', 'mDNSResponder'])


@contextmanager
def blocked_pypi(report, *, owned_local_name=None):
    names = ('pypi.org', 'files.pythonhosted.org', 'pypi.python.org')
    if owned_local_name is not None and not re.fullmatch(r'amplifier-[a-f0-9]{32}\.local', owned_local_name):
        raise ValueError('Only this synthetic installation can receive a local fixture route')
    mapped = (*names, *([owned_local_name] if owned_local_name else []))
    marker = 'consumer-qualification-' + uuid.uuid4().hex
    block = ('\n# BEGIN ' + marker + '\n'
             + '127.0.0.1 ' + ' '.join(mapped) + '\n'
             + '::1 ' + ' '.join(mapped) + '\n# END ' + marker + '\n')
    # Use the system interpreter only for the privileged, fixed-path fixture
    # operation. Product installation and service execution use packaged Python.
    edit = """import fcntl,json,sys
value=json.load(sys.stdin)
with open('/etc/hosts','r+') as stream:
 fcntl.flock(stream,fcntl.LOCK_EX)
 before=stream.read(); block=value['block']
 if value['operation']=='add':
  if block in before: raise RuntimeError('Fixture block already exists')
  after=before+block
 else:
  if before.count(block)!=1: raise RuntimeError('Fixture block changed; preserve hosts file')
  after=before.replace(block,'',1)
 stream.seek(0);stream.write(after);stream.truncate();stream.flush()
"""
    command = ['sudo', '-n', '/usr/bin/python3', '-I', '-c', edit]
    for address in ('127.0.0.1', '::1'):
        try:
            with socket.create_connection((address, 443), timeout=1):
                raise RuntimeError('Loopback port 443 is occupied; leave it untouched')
        except ConnectionRefusedError:
            pass
    run(command, input=json.dumps({'operation': 'add', 'block': block}))
    try:
        flush_dns()
        observed = {}
        for name in names:
            addresses = {row[4][0] for row in socket.getaddrinfo(name, 443, type=socket.SOCK_STREAM)}
            if not addresses or not addresses <= {'127.0.0.1', '::1'}:
                raise RuntimeError('The normal resolver did not block ' + name)
            try:
                with socket.create_connection((name, 443), timeout=2):
                    raise RuntimeError('PyPI hostname still accepts a connection: ' + name)
            except ConnectionRefusedError:
                pass
            observed[name] = sorted(addresses)
        report['pypiBlocking'] = {'normalResolver': observed, 'httpsConnectionsRefused': True,
                                 'scope': 'Standard PyPI hostnames; other networking remains available'}
        yield
    finally:
        run(command, input=json.dumps({'operation': 'remove', 'block': block}))
        flush_dns()
        report['hostsFileFixtureRemoved'] = marker not in Path('/etc/hosts').read_text()


def install_selected(selection, invoke):
    """One canonical fresh operation; an unknown result never repeats effects."""
    found = invoke({'schemaVersion': 1, 'action': 'discover',
                    'destination': selection['destination']}, 'discover')
    if (found.get('kind') != 'fresh' or found.get('status') != 'available'
            or not isinstance(found.get('selection'), dict)):
        raise RuntimeError('The disposable account has no exact fresh setup selection')
    prepared = invoke({**selection, 'action': 'prepare', 'selection': found['selection']}, 'prepare')
    operation = prepared.get('operation')
    if (prepared.get('status') != 'prepared' or prepared.get('canActivate') is not True
            or not isinstance(operation, dict) or set(operation) != {'id', 'root'}
            or not re.fullmatch('[a-f0-9]{32}', operation.get('id', ''))
            or operation.get('root') != selection['destination']):
        raise RuntimeError('Inspect the original preparation before another setup action')
    activated = invoke({'schemaVersion': 1, 'action': 'activate', 'operation': operation}, 'activate')
    if activated.get('operation') != operation:
        raise RuntimeError('Activation did not identify the original setup operation')
    return activated


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--payload', type=Path, required=True)
    parser.add_argument('--manifest-sha256', required=True)
    parser.add_argument('--archive', type=Path, required=True)
    parser.add_argument('--archive-sha256', required=True)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--verify-user-trust', action='store_true')
    parser.add_argument('--trust-route', choices=('native-lan', 'isolated-certificate'), default='native-lan')
    args = parser.parse_args()
    if (sys.platform != 'darwin' or os.getuid() == 0
            or os.environ.get('GITHUB_ACTIONS') != 'true'
            or os.environ.get('RUNNER_ENVIRONMENT') != 'github-hosted'):
        raise RuntimeError('Use only the opted-in disposable hosted macOS runner')
    if any(os.environ.get(name) for name in ('HTTP_PROXY', 'HTTPS_PROXY', 'ALL_PROXY',
                                            'http_proxy', 'https_proxy', 'all_proxy')):
        raise RuntimeError('A proxy would bypass this fixture\'s hostname block')
    if args.verify_user_trust and not Path(__file__).with_name('consumer_macos_trust.py').is_file():
        raise RuntimeError('Select the maintained companion trust fixture before installation')
    temporary = Path(os.environ['RUNNER_TEMP']).resolve(strict=True)
    output = args.output.resolve()
    if not output.is_relative_to(temporary) or output == temporary:
        raise RuntimeError('Evidence and installation must stay in this runner\'s temporary folder')
    output.mkdir(mode=0o700, exist_ok=False)
    from amplifier_web.consumer_bundles import validate_bundle
    payload = args.payload.resolve(strict=True)
    bundle = validate_bundle(payload, expected_sha256=args.manifest_sha256)
    if Path(sys.executable).resolve() != (payload / bundle['python']).resolve():
        raise RuntimeError('Run with the selected payload\'s private Python')
    label = 'com.microsoft.amplifier-unified'
    plist = Path.home() / 'Library/LaunchAgents' / (label + '.plist')
    domain = f'gui/{os.getuid()}'
    if plist.exists() or run(['launchctl', 'print', domain + '/' + label], check=False).returncode == 0:
        raise RuntimeError('An existing Amplifier service belongs to another run')
    run(['launchctl', 'print', domain])
    # Keep a failed installation outside the finite evidence upload (it holds
    # private local keys and the full runtime). The disposable runner owns it.
    root = output.parent / (output.name + '-installation')
    if root.exists() or root.is_symlink():
        raise RuntimeError('The selected test installation already exists')
    launcher = root / 'bin/amplifier-unified'
    port = 18461
    start = time.monotonic()
    report = {'source': bundle['source'], 'version': bundle['version'], 'target': bundle['target'],
              'archiveSha256': args.archive_sha256, 'manifestSha256': args.manifest_sha256,
              'ok': False, 'limits': ['Hosted macOS service acceptance; no native setup GUI or browser trust import.',
                                     'No live provider or user state. Public update discovery is separate.']}

    def invoke(command, name):
        result = run(command, timeout=240, check=False)
        (output / (name + '.stdout')).write_text(result.stdout)
        (output / (name + '.stderr')).write_text(result.stderr)
        if result.returncode:
            raise RuntimeError(name + ' failed: ' + result.stdout[-3000:] + result.stderr[-2000:])
        value = json.loads(result.stdout)
        if value.get('ok') is not True:
            raise RuntimeError(name + ' was not ready: ' + json.dumps(value))
        return value

    def pid():
        text = run(['launchctl', 'print', domain + '/' + label]).stdout
        match = re.search(r'^\s*pid = (\d+)\s*$', text, re.MULTILINE)
        if not match:
            raise RuntimeError('launchd has not started the selected host')
        return int(match.group(1))

    try:
        with blocked_pypi(report):
            delivery = {'url': f'https://github.com/microsoft/amplifier-unified/releases/download/v{bundle["version"]}/'
                              + args.archive.name, 'sha256': args.archive_sha256,
                        'manifestSha256': args.manifest_sha256, 'target': bundle['target']}
            selection = {'schemaVersion': 1, 'archive': str(args.archive.resolve(strict=True)),
                         'destination': str(root), 'version': bundle['version'], 'revision': bundle['source'],
                         'target': bundle['target'], 'delivery': delivery, 'startup': True, 'port': port}
            request = output / 'setup-request.json'
            command = [sys.executable, '-B', '-I', '-m', 'amplifier_web.consumer_setup', '--request', request]
            def setup_action(value, name):
                request.write_text(json.dumps(value))
                return invoke(command, name)
            first = install_selected(selection, setup_action)
            assert first['status'] == 'ready' and first['service']['ready'] is True, 'First installation was not ready'
            assert first['service']['health']['responding'] is True, 'Installed service did not authenticate'
            initial_pid = pid()
            ca = root / 'app/config/tls/ca.crt'
            identity = hashlib.sha256(ca.read_bytes()).hexdigest()
            second = setup_action({'schemaVersion': 1, 'action': 'observe',
                                   'operation': first['operation']}, 'repeat-observe')
            assert second['status'] == 'ready' and pid() == initial_pid, 'Observation restarted or replaced the service'
            assert hashlib.sha256(ca.read_bytes()).hexdigest() == identity, 'Repeat installation changed TLS identity'
            health = invoke([launcher, 'service', 'status', '--json', '--wait', '30'], 'health')
            assert health['responding'] is True, 'Service status did not authenticate'
            # launchd retains ordinary networking. Wildcard listeners also
            # report the runner's LAN/interface addresses; require both local
            # families without pretending this is a loopback-only host.
            expected_local = {f'https://127.0.0.1:{port}', f'https://[::1]:{port}'}
            assert expected_local <= set(health['listenerUrls']), 'A local address family did not authenticate'
            assert set(health['configuredBinds']) == {'0.0.0.0', '::'}, 'Consumer wildcard listeners were not selected'
            restarted = invoke([launcher, 'service', 'restart', '--json'], 'restart')
            assert restarted['responding'] is True and pid() != initial_pid, 'Restart did not return a new authenticated process'
            assert hashlib.sha256(ca.read_bytes()).hexdigest() == identity, 'Restart changed TLS identity'
            if args.verify_user_trust:
                trust_command = [sys.executable, '-B', '-I',
                    Path(__file__).with_name('consumer_macos_trust.py'), '--home', root / 'app',
                    '--output', output / 'native-user-trust']
                report['trustRoute'] = args.trust_route
                if args.trust_route == 'isolated-certificate':
                    from amplifier_web.consumer_connection import export_connection
                    from urllib.parse import urlsplit
                    hostname = urlsplit(export_connection(root / 'app')['origin']).hostname
                    local_route = {'scope': 'Synthetic loopback route for OS certificate acceptance only; no LAN discovery claim'}
                    report['certificateFixtureRoute'] = local_route
                    with blocked_pypi(local_route, owned_local_name=hostname):
                        report['nativeUserTrust'] = invoke(trust_command, 'native-user-trust')
                else:
                    report['nativeUserTrust'] = invoke(trust_command, 'native-user-trust')
            validate_bundle(root / 'bootstrap', expected_sha256=args.manifest_sha256, target=bundle['target'])
            report.update(ok=True, firstInstall=first['status'], repeatInstall=second['status'],
                          authenticatedHealth=health, restart='new process; same TLS identity',
                          payloadUnchanged=True)
    except BaseException as error:
        report.update(errorType=type(error).__name__, error=str(error))
    finally:
        if not report['ok']:
            # This fresh synthetic host has no provider credentials or user
            # conversation. Keep bounded service diagnostics before disposal.
            for name in ('launchd.out.log', 'launchd.err.log'):
                log = root / 'app/logs' / name
                if log.is_file():
                    with log.open('rb') as stream:
                        stream.seek(max(0, log.stat().st_size - 16384))
                        (output / name).write_bytes(stream.read(16384))
        # Only this fresh, exact installer selection can have created the service.
        if launcher.is_file() and plist.exists():
            cleanup = run([launcher, 'service', 'uninstall'], check=False)
            report['serviceRemoved'] = (cleanup.returncode == 0 and not plist.exists()
                and run(['launchctl', 'print', domain + '/' + label], check=False).returncode != 0)
            (output / 'cleanup.log').write_text(cleanup.stdout + cleanup.stderr)
        else:
            report['serviceRemoved'] = not plist.exists()
        if report['serviceRemoved'] and report['ok']:
            shutil.rmtree(root)
            report['installationRemoved'] = True
        report['elapsedSeconds'] = round(time.monotonic() - start, 3)
        (output / 'result.json').write_text(json.dumps(report, indent=2) + '\n')
        print(json.dumps(report, indent=2))
    if not report['ok'] or not report['serviceRemoved'] or not report.get('hostsFileFixtureRemoved'):
        raise SystemExit(1)


if __name__ == '__main__':
    main()
