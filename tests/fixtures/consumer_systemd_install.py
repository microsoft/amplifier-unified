"""Actual systemd/HTTPS setup in one task account's private network namespace."""
import argparse
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import time

parser = argparse.ArgumentParser(description=__doc__)
parser.add_argument('--input', type=Path, required=True)
parser.add_argument('--output', type=Path, required=True)
parser.add_argument('--resource', type=Path, required=True)
parser.add_argument('--port', type=int, default=18461)
parser.add_argument('--installer', type=Path, help='Actual self-extracting installer entry instead of direct setup API')
args = parser.parse_args()
BASE = args.output.resolve()
INPUT = args.input.resolve()
ROOT = Path.home() / 'Amplifier Host'
PORT = args.port
if sys.platform != 'linux' or os.getuid() == 0:
    raise RuntimeError('Use an owned disposable Linux account with an isolated user service manager')
# Establish isolation before any output or service operation, including cleanup.
isolation = json.loads(args.resource.read_text())
if not (os.getuid() == isolation['uid'] and str(Path.home()) == isolation['home']
        and str(Path('/proc/self/ns/net').readlink()) == isolation['managerNamespace']
        and isolation['managerNamespace'] != isolation['initNamespace']
        and [name for _, name in socket.if_nameindex()] == ['lo']):
    raise RuntimeError('The task account and private service manager namespace must match the owned resource')
if ROOT.exists() or (Path.home() / '.config/systemd/user/amplifier-unified.service').exists():
    raise RuntimeError('Use a fresh owned account installation for this run')
BASE.mkdir(mode=0o700, exist_ok=False)
started = time.monotonic()
artifact = json.loads((INPUT / 'artifact.json').read_text())
report = {'source': artifact['revision'], 'archiveSha256': artifact['delivery']['sha256'],
          'manifestSha256': artifact['delivery']['manifestSha256'],
          'artifact': 'private draft candidate; no publication asserted',
          'uid': os.getuid(), 'home': str(Path.home()), 'port': PORT, 'phases': []}


def run(command, timeout=300):
    return subprocess.run([str(part) for part in command], capture_output=True,
                          text=True, timeout=timeout, check=False)


def systemctl(*args):
    result = run(['systemctl', '--user', *args], timeout=60)
    if result.returncode:
        raise RuntimeError('systemctl failed: ' + result.stderr[-2000:])
    return result.stdout.strip()


def read_result(result, label):
    (BASE / (label + '.stdout')).write_text(result.stdout)
    (BASE / (label + '.stderr')).write_text(result.stderr)
    if result.returncode:
        raise RuntimeError(label + ' failed: ' + result.stdout[-5000:] + result.stderr[-2000:])
    value = json.loads(result.stdout.splitlines()[-1])
    if value.get('ok') is not True:
        raise RuntimeError(label + ' was not ready: ' + json.dumps(value))
    return value


try:
    report['networkNamespace'] = {'verified': True, 'interfaces': ['lo'],
                                  'privateManager': isolation['managerNamespace']}
    try:
        socket.create_connection(('1.1.1.1', 443), timeout=.3)
    except OSError as error:
        assert error.errno == 101, error
    else:
        raise AssertionError('External network is not blocked')
    report['externalNetworking'] = 'blocked (ENETUNREACH)'
    with socket.socket() as check:
        check.bind(('127.0.0.1', PORT))
    module = importlib.util.spec_from_file_location('consumer_bundles', INPUT / 'consumer_bundles.py')
    bundles = importlib.util.module_from_spec(module)
    module.loader.exec_module(bundles)
    if args.installer is None:
        seed = INPUT / 'seed'
        staged = bundles.stage_archive(INPUT / 'host.zip', seed,
                                      expected_archive_sha256=artifact['delivery']['sha256'],
                                      expected_sha256=artifact['delivery']['manifestSha256'],
                                      target=artifact['delivery']['target'])
        report['phases'].append('canonical archive staged and fully verified')
    selected = {'schemaVersion': 1, 'action': 'prepare', 'archive': str(INPUT / 'host.zip'),
                'destination': str(ROOT), 'version': artifact['version'],
                'revision': artifact['revision'], 'target': artifact['delivery']['target'],
                'delivery': artifact['delivery'], 'startup': True, 'port': PORT}
    def action(value, label, timeout):
        request = BASE / (label + '-request.json')
        with request.open('x') as stream:
            json.dump(value, stream)
        request.chmod(0o600)
        command = [staged['python'], '-B', '-I', '-m', 'amplifier_web.consumer_setup', '--request', request]
        return read_result(run(command, timeout=timeout), label)
    def setup_run(label, timeout):
        if args.installer is None:
            found = action({'schemaVersion': 1, 'action': 'discover', 'destination': str(ROOT)}, label + '-discover', timeout)
            if found.get('operation'):
                return action({'schemaVersion': 1, 'action': 'observe', 'operation': found['operation']}, label + '-observe', timeout)
            assert found['kind'] == 'fresh' and isinstance(found['selection'], dict)
            prepared = action({**selected, 'selection': found['selection']}, label + '-prepare', timeout)
            assert prepared['status'] == 'prepared' and prepared['canActivate'] is True
            return action({'schemaVersion': 1, 'action': 'activate', 'operation': prepared['operation']}, label + '-activate', timeout)
        selected_result = BASE / (label + '.json')
        completed = run(['sh', args.installer.resolve(), '--headless', '--no-open',
                         '--destination', ROOT, '--port', str(PORT), '--result', selected_result], timeout=timeout)
        (BASE / (label + '.stdout')).write_text(completed.stdout)
        (BASE / (label + '.stderr')).write_text(completed.stderr)
        if completed.returncode:
            raise RuntimeError(label + ' installer failed: ' + completed.stdout[-5000:] + completed.stderr[-2000:])
        value = json.loads(selected_result.read_text())
        assert value['ok'] is True
        assert value['installer'] == 'linux-user-self-extracting'
        assert value['browserSetup']['trustChanged'] is False
        assert value['browserTrustVerified'] is False
        return value
    first = setup_run('first-setup', 600)
    assert first['status'] == 'ready'
    assert first['service']['registered'] is True and first['service']['ready'] is True
    assert first['service']['health']['service'] == 'running'
    assert first['service']['health']['responding'] is True
    assert set(first['service']['health']['listenerUrls']) == {
        f'https://127.0.0.1:{PORT}', f'https://[::1]:{PORT}'}
    assert first['network']['origin'] == f'https://localhost:{PORT}'
    assert first['browserTrustVerified'] is False
    report['firstSetup'] = first
    pid = systemctl('show', 'amplifier-unified.service', '--property=MainPID', '--value')
    invocation = systemctl('show', 'amplifier-unified.service', '--property=InvocationID', '--value')
    assert int(pid) > 0
    ca = Path(first['home']) / 'config/tls/ca.crt'
    ca_hash = hashlib.sha256(ca.read_bytes()).hexdigest()
    second = setup_run('repeat-setup', 420)
    assert second['status'] == 'ready' and second['operation'] == first['operation']
    assert systemctl('show', 'amplifier-unified.service', '--property=MainPID', '--value') == pid
    assert systemctl('show', 'amplifier-unified.service', '--property=InvocationID', '--value') == invocation
    assert hashlib.sha256(ca.read_bytes()).hexdigest() == ca_hash
    report['repeatSetup'] = 'observed ready; same operation, PID, InvocationID and TLS identity'
    launcher = ROOT / 'bin/amplifier-unified'
    health = read_result(run([launcher, 'service', 'status', '--json', '--wait', '30']), 'service-status')
    assert health['service'] == 'running' and health['responding'] is True
    report['authenticatedHealth'] = health
    restarted = read_result(run([launcher, 'service', 'restart', '--json'], timeout=180), 'service-restart')
    assert restarted['service'] == 'running' and restarted['responding'] is True
    assert systemctl('show', 'amplifier-unified.service', '--property=InvocationID', '--value') != invocation
    assert hashlib.sha256(ca.read_bytes()).hexdigest() == ca_hash
    report['normalServiceRestart'] = 'new invocation, authenticated HTTPS ready, same TLS identity'
    bundles.validate_bundle(ROOT / 'bootstrap', expected_sha256=artifact['delivery']['manifestSha256'],
                            target=artifact['delivery']['target'])
    report['immutablePayload'] = 'full inventory and hashes unchanged after real host start/restart'
    report['ok'] = True
except BaseException as error:
    report['ok'] = False
    report['error'] = type(error).__name__ + ': ' + str(error)
finally:
    unit = Path.home() / '.config/systemd/user/amplifier-unified.service'
    if unit.exists():
        stopped = run([ROOT / 'bin/amplifier-unified', 'service', 'stop', '--json'], timeout=90)
        report['serviceStopped'] = stopped.returncode == 0
    logs = run(['journalctl', '--user', '-u', 'amplifier-unified.service', '-n', '120', '--no-pager'], timeout=30)
    (BASE / 'service-journal.log').write_text(logs.stdout + logs.stderr)
    report['elapsedSeconds'] = round(time.monotonic() - started, 3)
    report['limits'] = ['Linux ARM64 private DTU, not native Mac/Windows/WSL acceptance.',
                        'No OS/browser trust import or graphical installer UI.',
                        'No model request, user credential, production state, or published artifact.']
    if args.installer:
        report['installerEntry'] = {'sha256': hashlib.sha256(args.installer.read_bytes()).hexdigest(),
                                    'kind': 'linux-user-self-extracting', 'actualEntryExercised': True}
    (BASE / 'result.json').write_text(json.dumps(report, indent=2) + '\n')
    print(json.dumps(report, indent=2))
sys.exit(0 if report['ok'] else 1)
