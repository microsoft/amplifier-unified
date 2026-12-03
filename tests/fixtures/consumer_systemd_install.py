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


def legacy_main():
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


# The public-update journey is deliberately separate from the older private
# archive/offline case above. Neither mode can reopen the other's operations.
CASE = 'installed-014142-to-014143'
BASELINE = ('0.141.42', '86235655997298b58e1073c6766adb7c4b33e038')
TASK = '37278512b4974cf1b3ad8f904844662a'
GUEST = 'a3578dcd-2d56-43f5-84af-e146d4b5472d'
FIXTURES = ('consumer_systemd_install.py', 'consumer_api_model.py',
            'consumer_wsl_service_update.py', 'consumer_script_migration.py')


COMMANDS = {'preferences': '26bc738d-8752-541e-815c-9bcc9f732ab6',
 'provider': '84c1b245-4e04-52b8-bd0d-95c19431d519',
 'work-chat': '01ea3d59-4e11-5c73-a6da-5be88098e32b',
 'held-chat': 'fccb3a1c-be47-5bd3-a97f-8b71f5077dc7',
 'held-stop': 'e9f3fd02-5bf1-5aed-bf28-8608348f7b7d',
 'held-input': '26b068b8-a417-5fec-b19f-d03ac413afbe',
 'draft': 'b0122782-2dbf-5aa8-936d-aac7cceb36a4',
 'work': '65d5b308-026d-53e3-a17e-70a5d7fd71e4',
 'check': 'e655bd92-c883-5529-9941-a6a14b8fb7e2',
 'app': 'd0628cf8-3dbf-5858-9204-d29c82712947',
 'wait-a': '1f6e73d9-135d-5104-a86f-58190aaea4e5',
 'cancel-a': 'a8004370-3c7b-5795-bf69-5356f0d6b958',
 'wait-b': '4e8a70cd-16b7-578c-9164-c3f5935109f1',
 'stale-cancel-a': 'afb981b0-87e2-5fd0-aab0-0498d0febff9',
 'refused-send-1': '90ac018b-4064-5a30-b5fc-4c5f74ebe456',
 'refused-send-2': '65dc5c84-b9ae-541a-beeb-4ecc7acef049',
 'refused-tool': '2eb73662-65eb-52fe-bb28-d77732feed1f',
 'provider-remove': 'dc3b6957-5595-5789-b049-f0c18c4dda4f',
 'archive-work': 'dab04f7e-f6dc-565c-bd6d-2990e2ae4823',
 'archive-held': '52b12c38-5080-5a87-ba35-8dcb6d9f303f'}


def command_id(step):
    import uuid
    return COMMANDS.get(step) or str(uuid.uuid5(uuid.NAMESPACE_URL, CASE + ":" + step))


def proof_api():
    # Only fixture companions are located here. Product imports remain from the
    # verified packaged interpreter, never a checkout or a source overlay.
    location = str(Path(__file__).resolve().parent)
    if location not in sys.path:
        sys.path.insert(0, location)
    import consumer_api_model
    return consumer_api_model


def closed(value, keys, label):
    if not isinstance(value, dict) or set(value) != set(keys):
        raise ValueError('Invalid closed ' + label)
    return value


def update_request(value):
    import re
    closed(value, ('schemaVersion', 'case', 'home', 'uid', 'root', 'output', 'inputs',
                   'controller', 'port', 'baseline', 'target', 'fixtureHashes'), 'installed update request')
    if (type(value['schemaVersion']) is not int or value['schemaVersion'] != 1
            or value['case'] != CASE or value['home'] != '/home/lifecycle42'
            or type(value['uid']) is not int or value['uid'] != 20073
            or type(value['port']) is not int or value['port'] != 18461):
        raise ValueError('This request is not the selected disposable installation')
    home = Path(value['home'])
    paths = {'root': 'Installed Amplifier 014142', 'output': CASE,
             'inputs': 'public-inputs-014142', 'controller': 'verified-seed-014142'}
    if any(value[key] != str(home / suffix) for key, suffix in paths.items()):
        raise ValueError('The installed update paths changed')
    for name, version in (('baseline', BASELINE[0]), ('target', '0.141.43')):
        selected = closed(value[name], ('version', 'source', 'recipe', 'recipeSha256',
                                       'publicGateSha256'), name)
        if (selected['version'] != version or not re.fullmatch('[a-f0-9]{40}', str(selected['source']))
                or any(not re.fullmatch('[a-f0-9]{64}', str(selected[key]))
                       for key in ('recipeSha256', 'publicGateSha256'))):
            raise ValueError('Both public release gates must be frozen before effects')
        from amplifier_web.consumer_composition import validate_recipe
        recipe = validate_recipe(selected['recipe'], target='linux-aarch64')
        if (recipe['version'] != version or recipe['revision'] != selected['source']
                or name == 'baseline' and selected['source'] != BASELINE[1]):
            raise ValueError('Release recipe differs from the selected application')
    hashes = closed(value['fixtureHashes'], FIXTURES, 'fixture sources')
    if any(not re.fullmatch('[a-f0-9]{64}', str(item)) for item in hashes.values()):
        raise ValueError('Every fixture companion needs an exact source digest')
    return value


def admitted(value, resource, phase):
    """No output, HTTP, subprocess or product effect precedes this guard."""
    import re
    value = update_request(value)
    closed(resource, ('schemaVersion', 'guestUuid', 'taskId', 'uid', 'home',
                      'managerNamespace', 'initNamespace', 'managerPid', 'managerBirth'), 'resource proof')
    if (sys.platform != 'linux' or os.getuid() != value['uid'] or str(Path.home()) != value['home']
            or type(resource['schemaVersion']) is not int or resource['schemaVersion'] != 1 or resource['guestUuid'] != GUEST
            or resource['taskId'] != TASK or resource['uid'] != value['uid']
            or resource['home'] != value['home'] or type(resource['managerPid']) is not int
            or resource['managerPid'] <= 1
            or not isinstance(resource['managerBirth'], str)
            or not re.fullmatch(r'[1-9][0-9]*', resource['managerBirth'])):
        raise ValueError('The exact owned account/resource is unavailable')
    if (phase not in ('install', 'journey')
            or any(not isinstance(resource[name], str)
                   or not re.fullmatch(r'net:\[[1-9][0-9]*\]', resource[name])
                   for name in ('managerNamespace', 'initNamespace'))):
        raise ValueError('The user-manager network phase differs from this request')
    def same_manager():
        if (process_birth(resource['managerPid']) != resource['managerBirth']
                or Path(f"/proc/{resource['managerPid']}").stat().st_uid != value['uid']):
            raise ValueError('The original user manager identity changed')
    same_manager()
    actual = os.readlink('/proc/self/ns/net')
    # Like consumer_linux_network.prove(host_namespace=...), retain the
    # privileged owner's original observation across the account boundary.
    # A same-UID systemd manager can deny reads of its namespace symlink.
    # The controller entered that witnessed namespace before dropping UID;
    # self namespace and the original manager's UID/birth still must match.
    isolated = resource['managerNamespace'] != resource['initNamespace']
    if (actual != resource['managerNamespace']
            or isolated != (phase == 'install')
            or isolated and [name for _, name in socket.if_nameindex()] != ['lo']):
        raise ValueError('The user-manager network phase differs from this request')
    for key in ('root', 'output', 'inputs', 'controller'):
        path = Path(value[key])
        if path.resolve() != path or path.parent.stat().st_uid != os.getuid():
            raise ValueError('The owned path has an alias or foreign parent')
    for name, expected in value['fixtureHashes'].items():
        if hashlib.sha256(proof_api().read(Path(__file__).with_name(name))).hexdigest() != expected:
            raise ValueError('A fixture companion changed after source qualification')
    from amplifier_web import consumer_runtime, consumer_composition, release_channels
    runtime = consumer_runtime.load_runtime(Path(value['controller']),
        expected_sha256=value['baseline']['recipe']['manifest']['sha256'])
    import amplifier_web
    if (Path(sys.executable).resolve() != runtime.python.resolve()
            or not Path(amplifier_web.__file__).resolve().is_relative_to(Path(value['controller']))
            or (runtime.manifest['version'], runtime.manifest['source']) != BASELINE):
        raise ValueError('Use the verified public42 controller, never checkout imports')
    folder = Path(value['inputs'])
    recipe_bytes = proof_api().read(folder / 'recipe.json')
    if (hashlib.sha256(recipe_bytes).hexdigest() != value['baseline']['recipeSha256']
            or release_channels.decode(recipe_bytes) != value['baseline']['recipe']):
        raise ValueError('The baseline recipe differs from the original public bytes')
    for key, filename in (('application', 'application.zip'), ('runtime', 'runtime.zip'), ('manifest', 'manifest.json')):
        consumer_composition.verify_artifact(folder / filename, value['baseline']['recipe'][key])
    same_manager()
    return value


def native(command, timeout=90):
    result = subprocess.run(list(map(str, command)), capture_output=True, text=True,
                            timeout=timeout, check=False)
    if result.returncode:
        raise RuntimeError('The original normal service/setup command failed: ' + str(result.returncode))
    return result.stdout


def service_state():
    text = native(['systemctl', '--user', 'show', 'amplifier-unified.service',
                   '--property=MainPID,ActiveState,InvocationID'])
    return dict(line.split('=', 1) for line in text.splitlines() if '=' in line)


def stopped(root):
    native([root / 'bin/amplifier-unified', 'service', 'stop', '--json'])
    deadline = time.monotonic() + 90
    while True:
        state = service_state()
        if state.get('MainPID') == '0' and state.get('ActiveState') == 'inactive':
            return state
        if time.monotonic() >= deadline:
            raise TimeoutError('The original normal service stop is unconfirmed')
        time.sleep(.5)


class InstalledJourney:
    def __init__(self, value, resource, phase, continuation=None):
        self.value = admitted(value, resource, 'journey' if phase == 'after-check' else phase)
        self.root, self.output = Path(value['root']), Path(value['output'])
        self.host = None
        if phase == 'install':
            if self.root.exists() or (Path.home() / '.config/systemd/user/amplifier-unified.service').exists():
                raise ValueError('A prior installation or registration must not be overwritten')
            self.output.mkdir(mode=0o700)
        elif phase == 'after-check':
            self.original, self.terminal = continuation_records(value, continuation)
            self.host = proof_api().Host(self.root / 'app')
            self.require_original()
        else:
            before = json.loads(proof_api().read(self.output / 'install.json', secret=True))
            if before.get('status') != 'complete' or before.get('requestDigest') != proof_api().digest(value):
                raise ValueError('No matching completed isolated installation exists')
            self.before_install = before
        self.path = self.output / (phase + '.json')
        if self.path.exists():
            raise ValueError('An original phase already exists; observe it without replay')
        self.record = {'schemaVersion': 1, 'case': CASE, 'phase': phase,
                       'requestDigest': proof_api().digest(value), 'status': 'started',
                       'actions': {}, 'effects': {}, 'cleanup': 'not attempted'}
        if phase == 'after-check':
            self.record['original'] = continuation
        self.save()

    def action_id(self, step):
        return continuation_id(step) if self.record.get('phase') == 'after-check' else command_id(step)

    def save(self):
        proof_api().write(self.path, self.record)

    def effect(self, name, function):
        if name in self.record['effects']:
            raise RuntimeError('Do not repeat an uncertain original effect')
        self.record['effects'][name] = {'status': 'issued'}
        self.save()
        result = function()
        self.record['effects'][name] = {'status': 'completed', 'result': result}
        self.save()
        return result

    def setup(self, request, label):
        def perform():
            path = self.output / (label + '-request.json')
            if path.exists():
                raise ValueError('A setup request already exists')
            proof_api().write(path, request)
            text = native([sys.executable, '-B', '-I', '-m', 'amplifier_web.consumer_setup',
                           '--request', path], timeout=600)
            result = json.loads(text.splitlines()[-1])
            if result.get('ok') is not True:
                raise RuntimeError('The original setup action did not succeed')
            return result
        return self.effect(label, perform)

    def journey_http(self, method, path, payload=None, **kwargs):
        return self.host.http(method, path, payload, **kwargs)

    def action(self, step, action, args, *, refused=False):
        identity = self.action_id(step)
        if self.host.command(identity)[0] or step in self.record['actions']:
            raise RuntimeError('The original action already exists; do not replay it')
        self.record['actions'][step] = {'id': identity, 'action': action, 'status': 'issued'}
        self.save()
        receipt = self.journey_http('POST', '/api/actions', {'id': identity, 'action': action, 'args': args},
                                 expected_status=409 if refused else 200)
        if refused:
            if self.host.command(identity)[0]:
                raise RuntimeError('A refused action acquired a durable command')
        else:
            proof_api().accepted(receipt)
        self.record['actions'][step].update(status='refused' if refused else 'accepted', receipt=receipt)
        self.save()
        return receipt

    def state(self):
        return self.journey_http('GET', '/api/state')

    def protected_state(self):
        return self.state()

    def observe_work_ready(self, directory):
        return self.observe(lambda state: (directory / 'ready.json').exists(), 'ordinary approved foreground work')

    def saved_record(self, kind, identity):
        from contextlib import closing
        from amplifier_web.cold_display import load
        with closing(self.host.database()) as db:
            row = db.execute('SELECT value FROM state_records WHERE kind=? AND id=?', (kind, identity)).fetchone()
            if row is None:
                return None
            value = json.loads(row[0])
            if isinstance(value, dict) and '$resource' in value:
                value = load(db, value)
            if kind == 'global':
                return value.get('value') if value.get('present') is True else None
            return value

    def management_done(self, step):
        identity = self.record['actions'][step]['id']
        def completed(state):
            result = state.get('managementResults', {}).get(identity)
            if result and result.get('phase') == 'error':
                raise RuntimeError('The original management action failed: ' + step)
            return result if result and result.get('phase') == 'ready' else None
        return self.observe(completed, step)

    def health(self, selected):
        health = self.host.http('GET', '/api/health')
        from amplifier_web.auth import data_identity
        if (health.get('ok') is not True or health.get('app') != 'amplifier-unified'
                or health.get('version') != selected['version'] or health.get('revision') != selected['source']
                or health.get('dataIdentity') != data_identity(self.host.home)):
            raise ValueError('The authenticated service differs from the selected installation')
        return health

    def observe(self, predicate, label, timeout=180):
        deadline = time.monotonic() + timeout
        while True:
            state = self.state()
            result = predicate(state)
            if result:
                return result
            if time.monotonic() >= deadline:
                raise TimeoutError('Unconfirmed original ' + label + '; no effect was retried')
            time.sleep(.5)

    def install(self):
        from amplifier_web import release_channels
        found = self.setup({'schemaVersion': 1, 'action': 'discover', 'destination': str(self.root)}, 'discover')
        if found.get('kind') != 'fresh' or not isinstance(found.get('selection'), dict):
            raise ValueError('The actual installation is not fresh')
        prepared = self.setup({'schemaVersion': 1, 'action': 'prepare', 'archive': self.value['inputs'],
            'destination': str(self.root), 'version': BASELINE[0], 'revision': BASELINE[1],
            'target': 'linux-aarch64', 'selection': found['selection'], 'startup': False,
            'port': self.value['port'], 'releaseChannel': 'recommended',
            'delivery': release_channels.delivery({'recipe': self.value['baseline']['recipe']})}, 'prepare')
        if prepared.get('status') != 'prepared' or prepared.get('canActivate') is not True:
            raise ValueError('The actual setup was not prepared')
        activated = self.setup({'schemaVersion': 1, 'action': 'activate',
                                'operation': prepared['operation']}, 'activate')
        if activated.get('status') != 'installed' or activated.get('canStart') is not True:
            raise ValueError('The no-start installation did not remain stopped')
        ready = self.setup({'schemaVersion': 1, 'action': 'start',
                            'operation': prepared['operation']}, 'start')
        if ready.get('status') != 'ready':
            raise ValueError('The original normal start is not ready')
        self.host = proof_api().Host(self.root / 'app')
        self.record['initialHealth'] = self.health(self.value['baseline'])
        self.action('preferences', 'settings.update', {'patch': {'updates': {'autoCheck': False, 'autoInstall': False}}})
        self.observe(lambda state: preferences_off(state) and no_pending(state['updates'])
                     and state['updates'].get('phase') not in {'checking', 'staging', 'installing'}, 'offline preferences')
        self.record['stopped'] = self.effect('stop-for-network-transition', lambda: stopped(self.root))
        self.record['operation'] = prepared['operation']
        self.record['status'] = 'complete'
        self.record['next'] = 'Owner restores only this user manager network, then invoke journey once'
        self.save()

    def protected(self, sid):
        from amplifier_web import auth
        state = self.protected_state()
        return {'session': self.host.session(sid), 'draft': state['view'].get('draft'),
                'preferences': state['settings']['updates'], 'tls': proof_api().tls_material(self.host.home),
                'server': proof_api().digest(proof_api().read(self.host.home / 'config/server.yaml')),
                'settings': proof_api().digest(proof_api().read(self.root / 'shared/settings.yaml')),
                'dataIdentity': auth.data_identity(self.host.home),
                'browserIdentity': proof_api().digest(proof_api().read(self.host.home / 'config/auth/session-secret', secret=True))}

    def protected_equal(self, before, after):
        return before == after

    def verify_protected(self, before, after, health):
        # Retain the actual observed value before refusing. A failed original
        # cannot later recover an unsaved instant from a newer host readback.
        raw = json.dumps(after, sort_keys=True, separators=(',', ':'), ensure_ascii=False).encode()
        bounded = len(raw) <= 1024 * 1024
        identity_equal = health['dataIdentity'] == self.record['beforeHealth']['dataIdentity']
        equal = None
        try:
            equal = bounded and self.protected_equal(before, after)
        finally:
            self.record['protectionComparison'] = {'beforeSha256': proof_api().digest(before),
                'afterSha256': proof_api().digest(raw), 'afterBytes': len(raw), 'after': after if bounded else None,
                'snapshotBoundExceeded': not bounded, 'protectedEqual': equal, 'dataIdentityEqual': identity_equal,
                'comparison': 'unknown' if equal is None else 'exact' if before == after else
                    'owned-work-marker-append' if equal else 'changed'}
            self.save()
        if not equal or not identity_equal:
            raise ValueError('The installed update changed protected data or identity')

    def chat_id(self, role):
        import uuid
        return ('5df78934-bd1c-5984-b104-a02c7f798b30' if role == 'work'
                else str(uuid.uuid5(uuid.NAMESPACE_URL, CASE + '/' + role)))

    def draft_args(self, held):
        return {'patch': {'draft': 'Keep this unsent installed-update draft.'}}

    def seed_chats(self):
        chats = {}
        for role in ('work', 'held'):
            wanted = self.chat_id(role)
            result = self.action(role + '-chat', 'session.create', {'id': wanted, 'title': 'Owned installed update ' + role,
                'bundle': 'work', 'location': {'kind': 'managed'}, 'select': False,
                'selection': {'instance': CASE, 'model': 'gpt-4.1-mini'}})
            sid = result.get('sessionId')
            if sid != wanted:
                raise ValueError('The created chat differs from the original requested identity')
            chats[role] = sid
            self.action(role + '-naming', 'session.naming', {'id': sid, 'automatic': False})
        held, work = chats['held'], chats['work']
        self.action('held-stop', 'conversation.stop', {'sessionId': held})
        self.action('held-input', 'conversation.send', {'sessionId': held, 'deliveryMode': 'after_turn',
            'text': 'Keep this original held input unsent.',
            'expectedInterruptionRevision': self.host.session(held)['interruptionRevision']})
        self.action('draft', 'view.update', self.draft_args(held))
        return chats

    def journey(self):
        ready = self.setup({'schemaVersion': 1, 'action': 'start',
                            'operation': self.before_install['operation']}, 'online-start')
        if ready.get('status') != 'ready':
            raise ValueError('The real installed baseline failed its normal start')
        self.host = proof_api().Host(self.root / 'app')
        self.record['beforeHealth'] = self.health(self.value['baseline'])
        self.record['beforeService'] = service_state()
        if not preferences_off(self.state()) or not no_pending(self.state()['updates']):
            raise ValueError('The baseline advanced or automatic preferences were not retained')
        with NoInference() as provider:
            self.action('provider', 'providers.save', {'id': CASE, 'module': 'provider-openai', 'scope': 'global',
                'apiKey': 'consumer-unused-synthetic-key', 'config': {'default_model': 'gpt-4.1-mini',
                    'base_url': provider.url, 'use_streaming': False, 'max_retries': 0}})
            self.management_done('provider')
            self.observe(lambda state: no_pending(state['updates'])
                         and state['updates'].get('phase') not in {'checking', 'staging', 'installing'},
                         'synthetic provider maintenance')
            chats = self.seed_chats()
            held, work = chats['held'], chats['work']
            before = self.protected(held)
            queue = before['session'].get('queuedMessages') or {}
            if queue.get('status') != 'held' or len(queue.get('items') or []) != 1:
                raise ValueError('The protected original input was not held')
            self.record.update(chats=chats, preservedBefore=before)
            self.save()
            self.exercise_update(provider, chats, before)
        self.complete()

    def require_original(self):
        """Read only this known failed observer; never replay its earlier actions."""
        original, terminal = self.original, self.terminal
        health = self.health(self.value['baseline'])
        if (any(health.get(key) != original['beforeHealth'].get(key)
                for key in ('instanceId', 'dataIdentity', 'version', 'revision'))
                or service_state() != original['beforeService']):
            raise ValueError('The original installed baseline or service instance changed')
        if (self.protected(original['chats']['held']) != original['preservedBefore']
                or work_preservation(self.host.session(original['chats']['work'])) != original['workPreservedBefore']):
            raise ValueError('The original chat, held input, draft or configuration changed')
        if checked_application(self.state(), self.value['target']) is None:
            raise ValueError('The original public check is no longer terminal')
        witness = original['workWitness']
        if process_birth(witness['pid']) == witness['birth']:
            raise ValueError('The original bounded work is still running')
        old_work = self.output / 'owned-work'
        if (old_work / 'release.json').exists() or (old_work / 'completed.json').exists():
            raise ValueError('The original work did not end at its recorded bound')
        runtime = self.saved_record('runtime', original['chats']['work']) or {}
        management = (self.saved_record('global', 'managementResults') or {}).get(original['actions']['work']['id'])
        if (runtime.get('tool.invoke') != terminal['toolResult']
                or management != terminal['management'] or management.get('phase') != 'ready'):
            raise ValueError('The original work operation is not the recorded terminal result')
        for step, action in original['actions'].items():
            present, receipt = self.host.command(action['id'])
            if not present or not isinstance(receipt, dict) or receipt != terminal['commandReceipts'][step]:
                raise ValueError('An original admitted command receipt changed')
        steps = ('work', 'app', 'wait-a', 'cancel-a', 'wait-b', 'stale-cancel-a',
                 'refused-send-1', 'refused-send-2', 'refused-tool', 'provider-remove',
                 'archive-work', 'archive-held')
        if (any(self.host.command(command_id(step))[0] for step in steps if step != 'work')
                or any(self.host.command(continuation_id(step))[0] for step in steps)):
            raise ValueError('An update or continuation action already exists; do not replay it')
        return continuation_port(terminal['provider'])

    def after_check(self):
        port = self.require_original()
        chats, before = self.original['chats'], self.original['preservedBefore']
        self.record.update(chats=chats, preservedBefore=before,
                           beforeHealth=self.original['beforeHealth'], beforeService=self.original['beforeService'],
                           originalCheck=self.original['actions']['check'],
                           previousToolCallId=self.terminal['toolResult']['callId'])
        self.save()
        # The first controller closed only its synthetic listener on failure.
        # Bind that exact loopback port or stop; do not change saved provider settings.
        with NoInference(port=port) as provider:
            self.exercise_update(provider, chats, before, already_checked=True)
        self.complete()

    def work_spec(self, already_checked):
        import uuid
        directory = self.output / ('owned-work-after-check' if already_checked else 'owned-work')
        return {'schemaVersion': 1, 'uid': os.getuid(), 'directory': str(directory),
            'nonce': uuid.uuid4().hex, 'seconds': 480,
            'python': str(self.root / 'bootstrap/python/bin/python3.13'),
            'fixtureSha256': self.value['fixtureHashes']['consumer_systemd_install.py']}

    def work_ready(self, witness, value):
        pass

    def settle(self, stage):
        from consumer_wsl_service_update import wait_for_settlement
        return wait_for_settlement(self.host, stage, self.host.home, self.record)

    def exercise_update(self, provider, chats, before, *, already_checked=False):
        import shlex
        from concurrent.futures import ThreadPoolExecutor
        held, work = chats['held'], chats['work']
        work_value = self.work_spec(already_checked)
        directory = Path(work_value['directory'])
        directory.mkdir(mode=0o700)
        request = directory / 'request.json'
        proof_api().write(request, work_value)
        command = shlex.join([work_value['python'], '-B', '-I', str(Path(__file__).resolve()), '--owned-work', str(request)])
        self.action('work', 'runtime.control', {'sessionId': work, 'operation': 'tool.invoke',
            'args': {'name': 'bash', 'arguments': {'command': command, 'timeout': 600}}})
        self.observe_work_ready(directory)
        witness = json.loads(proof_api().read(directory / 'ready.json', secret=True))
        require_work(witness, work_value)
        self.work_ready(witness, work_value)
        self.record['workWitness'] = witness
        work_before = work_preservation(self.host.session(work))
        self.record['workPreservedBefore'] = work_before
        self.save()
        if not already_checked:
            self.action('check', 'updates.check', {})
        target = self.value['target']
        application = self.observe(lambda state: checked_application(state, target), 'public ' + target['version'] + ' check')
        self.record['publicSelection'] = application
        self.action('app', 'updates.app', {})
        updates = self.observe(lambda state: staged_application(state, target, work),
                               'real public composition/qualification', timeout=360)
        offered = updates.get('updateAction') or {}
        if (offered.get('canWait') is not True or offered.get('canApply') is not False
                or offered.get('canSuspend') is not False
                or not any(row.get('kind') == 'runtime' and row.get('sessionId') == work
                           for row in updates.get('blockers', []))):
            raise ValueError('The actual ordinary command is not the offered runtime blocker')
        selected = offered['target']
        if selected['revision'] != target['source']:
            raise ValueError('The staged target changed')
        pending = updates['pendingApp']
        self.record['pendingApp'] = pending
        self.record['workDeadline'] = {'seconds': 480, 'policy': 'no extension or replay'}
        self.save()
        def preserved():
            require_work(witness, work_value)
            if self.protected(held) != before:
                raise RuntimeError('The original protected state changed during the wait')
            provider.require_no_inference()
        self.action('wait-a', 'updates.waitForIdle', selected)
        preserved()
        wait_a = self.record['actions']['wait-a']['id']
        waiting = self.state()['updates']
        if (waiting['drain'].get('waitForIdle') != {'requestId': wait_a}
                or self.host.command(wait_a)[1].get('requestId') != wait_a):
            raise RuntimeError('The original wait lacks its persisted intent and receipt')
        duplicate = self.journey_http('POST', '/api/actions', {'id': wait_a, 'action': 'updates.waitForIdle', 'args': selected})
        if duplicate.get('duplicate') is not True:
            raise RuntimeError('The original wait was not observed idempotently')
        # Effects are independent HTTP submissions; the server admission lock
        # decides. The parent writes the finite refusal record after joining.
        self.record['refusalIntents'] = [self.action_id('refused-send-' + str(index + 1)) for index in range(2)]
        self.save()
        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = [pool.submit(self.refuse_send, index, held) for index in range(2)]
            refusals = [future.result() for future in futures]
        self.record['concurrentRefusals'] = refusals
        refused = self.action('refused-tool', 'runtime.control', {'sessionId': work,
            'operation': 'tool.invoke', 'args': {'name': 'bash', 'arguments': {'command': 'true'}}}, refused=True)
        if refused.get('code') != 'update_waiting_for_idle':
            raise ValueError('The new tool was not refused by update admission')
        cancel = waiting['updateAction']['cancelTarget']
        self.action('cancel-a', 'updates.cancelWait', cancel)
        cancelled = self.state()['updates']
        expected = {key: selected[key] for key in ('revision', 'generation', 'attemptId')} | {'requestId': wait_a}
        if (cancelled['pendingApp'].get('cancelledWait') != expected
                or cancelled['drain'].get('result') != 'cancelled'
                or {k: v for k, v in cancelled['pendingApp'].items() if k != 'cancelledWait'} != pending):
            raise RuntimeError('Cancel did not preserve the exact candidate and decision')
        if (self.saved_record('global', 'updates') or {}).get('pendingApp', {}).get('cancelledWait') != expected:
            raise RuntimeError('The exact cancellation decision is not durable')
        preserved()
        self.action('wait-b', 'updates.waitForIdle', cancelled['updateAction']['target'])
        self.action('stale-cancel-a', 'updates.cancelWait', cancel, refused=True)
        latest = self.state()['updates']
        if (latest['drain'].get('waitForIdle') != {'requestId': self.record['actions']['wait-b']['id']}
                or 'cancelledWait' in latest['pendingApp']):
            raise RuntimeError('The stale cancellation changed the successor wait')
        preserved()
        self.effect('release-owned-command', lambda: release_work(work_value, witness))
        # The normal updater may already be restarting. Read the original
        # persisted runtime result and management command by their IDs,
        # without depending on a socket surviving the restart.
        deadline = time.monotonic() + 30
        while True:
            result = (self.saved_record('runtime', work) or {}).get('tool.invoke')
            completed = (self.saved_record('global', 'managementResults') or {}).get(
                self.record['actions']['work']['id'])
            if completed and completed.get('phase') == 'error':
                raise RuntimeError('The original foreground command failed')
            if result and completed and completed.get('phase') == 'ready':
                require_tool_result(result)
                if result.get('callId') == self.record.get('previousToolCallId'):
                    raise ValueError('The new command did not produce its own terminal result')
                self.record['toolResult'] = result
                break
            if time.monotonic() >= deadline:
                raise TimeoutError('The original tool result is unconfirmed; do not replay')
            time.sleep(.1)
        finished = json.loads(proof_api().read(directory / 'completed.json', secret=True))
        if finished != witness | {'released': True}:
            raise ValueError('The original child did not confirm normal completion')
        while process_birth(witness['pid']) == witness['birth']:
            if time.monotonic() >= deadline:
                raise ValueError('The original child still exists')
            time.sleep(.1)
        stage = {'source': target['source'], 'version': target['version'],
                 'attemptId': selected['attemptId'], 'generation': selected['generation']}
        health, final, operation, ack = self.settle(stage)
        if ack is None:
            raise ValueError('The first update restart acknowledgement was not observed')
        self.record.update(firstRestartAck=ack, finalHealth=health, finalUpdates=final, settlement=operation)
        after = self.protected(held)
        self.verify_protected(before, after, health)
        self.record['preservedAfter'] = after
        work_after = work_preservation(self.host.session(work))
        if work_after != work_before:
            raise ValueError('The installed update changed the work chat identity or input history')
        self.record['workPreservedAfter'] = work_after
        self.record['afterService'] = service_state()
        if (self.record['afterService'].get('InvocationID') == self.record['beforeService'].get('InvocationID')
                or self.record['afterService'].get('MainPID') == self.record['beforeService'].get('MainPID')):
            raise ValueError('No actual service restart was witnessed')
        self.verify_payloads()
        self.cleanup_chats(provider, chats, retain=already_checked)

    def verify_payloads(self):
        from amplifier_web import consumer_runtime
        target = self.value['target']
        consumer_runtime.load_runtime(self.root / 'bootstrap', expected_sha256=target['recipe']['manifest']['sha256'])
        consumer_runtime.load_runtime(Path(self.value['controller']),
            expected_sha256=self.value['baseline']['recipe']['manifest']['sha256'])
        self.record['payloadInventories'] = 'full target and original external42 unchanged'

    def cleanup_chats(self, provider, chats, *, retain):
        provider.require_no_inference()
        self.record['providerRequests'] = provider.requests
        self.action('provider-remove', 'providers.remove', {'id': CASE, 'scope': 'global'})
        self.management_done('provider-remove')
        for role, sid in chats.items():
            self.action('archive-' + role, 'session.archive', {'id': sid})
        self.observe(lambda state: all(self.host.archived(sid) for sid in chats.values()), 'owned chat archive')
        self.effect('stop', lambda: stopped(self.root))
        self.cleanup_registration(retain=retain)

    def cleanup_registration(self, *, retain):
        stopped_effect = self.record['effects'].get('stop') or {}
        if (stopped_effect.get('status') != 'completed'
                or (stopped_effect.get('result') or {}).get('MainPID') != '0'
                or (stopped_effect.get('result') or {}).get('ActiveState') != 'inactive'):
            raise ValueError('Normal service stop is not confirmed')
        unit = Path.home() / '.config/systemd/user/amplifier-unified.service'
        if retain:
            if not unit.is_file():
                raise ValueError('The stopped installation lost its retained service registration')
            self.record['cleanup'] = {'serviceStopped': True, 'serviceRegistrationRetained': True,
                'providerRemoved': True, 'ownedChatsArchived': True,
                'retentionReason': 'Same genuine public43 installation reserved for assigned public44 Reset/Repair',
                'guestAndManager': 'external owner must stop and verify'}
        else:
            self.effect('uninstall-service', lambda: native([self.root / 'bin/amplifier-unified', 'service', 'uninstall', '--json']))
            if unit.exists():
                raise ValueError('The original service registration remains')
            self.record['cleanup'] = {'serviceRegistrationRemoved': True, 'providerRemoved': True,
                                      'ownedChatsArchived': True, 'guestAndManager': 'external owner must stop and verify'}

    def complete(self):
        self.record['status'] = 'complete'
        self.record['scope'] = {'installedPublicUpdate': True, 'ordinaryServiceRestart': True,
            'stableSlotSettlement': True, 'modelInference': False, 'suspendResume': False,
            'graphicalUI': False, 'onlineInstallerUI': False}
        self.save()

    def refuse_send(self, index, sid):
        identity = self.action_id('refused-send-' + str(index + 1))
        if self.host.command(identity)[0]:
            raise RuntimeError('The refusal already belongs to an original command')
        result = self.journey_http('POST', '/api/actions', {'id': identity, 'action': 'conversation.send',
            'args': {'sessionId': sid, 'text': 'This new input must not be admitted.'}}, expected_status=409)
        if result.get('code') != 'update_waiting_for_idle' or self.host.command(identity)[0]:
            raise RuntimeError('The new send was not refused before command admission')
        return {'id': identity, 'code': result['code'], 'commandAbsent': True}


def preferences_off(state):
    value = state.get('settings', {}).get('updates', {})
    return value.get('autoCheck') is False and value.get('autoInstall') is False


def no_pending(updates):
    return not any(updates.get(key) for key in ('pendingApp', 'pendingRestart', 'pendingReplacement', 'pendingRelease'))


def continuation_id(step):
    import uuid
    return str(uuid.uuid5(uuid.NAMESPACE_URL, CASE + ':after-check:' + step))


def continuation_port(provider):
    from urllib.parse import urlsplit
    closed(provider, ('id', 'module', 'baseUrl'), 'original synthetic provider')
    address = urlsplit(provider['baseUrl'])
    if (provider['id'] != CASE or provider['module'] != 'provider-openai'
            or address.scheme != 'http' or address.hostname != '127.0.0.1'
            or not address.port or not 1024 < address.port < 65536
            or address.path != '/v1' or address.username or address.password
            or address.query or address.fragment):
        raise ValueError('The original synthetic listener is not the fixed loopback endpoint')
    return address.port


def continuation_records(value, descriptor):
    """One explicit after-check case, not restart/replay of an unknown journey."""
    import re
    closed(descriptor, ('schemaVersion', 'request', 'journey', 'terminal'), 'after-check observation')
    if type(descriptor['schemaVersion']) is not int or descriptor['schemaVersion'] != 1:
        raise ValueError('Invalid after-check schema')
    paths = {'request': Path(value['home']) / 'installed-update-fixtures-163bd/request.json',
             'journey': Path(value['output']) / 'journey.json',
             'terminal': Path(__file__).with_name('original-work-terminal.json').resolve()}
    records = {}
    for name, path in paths.items():
        item = closed(descriptor[name], ('path', 'sha256'), 'original ' + name)
        if item['path'] != str(path) or not re.fullmatch('[a-f0-9]{64}', str(item['sha256'])):
            raise ValueError('The original observation path or digest changed')
        raw = proof_api().read(path, secret=True)
        if hashlib.sha256(raw).hexdigest() != item['sha256']:
            raise ValueError('An original observation changed')
        records[name] = json.loads(raw)
    original_request, original, terminal = (records[key] for key in ('request', 'journey', 'terminal'))
    update_request(original_request)
    revised = {**original_request, 'fixtureHashes': {**original_request['fixtureHashes'],
        'consumer_systemd_install.py': value['fixtureHashes']['consumer_systemd_install.py']}}
    expected_actions = {'provider': 'providers.save', 'work-chat': 'session.create',
        'work-naming': 'session.naming', 'held-chat': 'session.create', 'held-naming': 'session.naming',
        'held-stop': 'conversation.stop', 'held-input': 'conversation.send', 'draft': 'view.update',
        'work': 'runtime.control', 'check': 'updates.check'}
    if (revised != value or original.get('case') != CASE or original.get('phase') != 'journey'
            or original.get('status') != 'failed-or-unknown' or original.get('errorType') != 'TimeoutError'
            or original.get('error') != 'Unconfirmed original public43 check; no effect was retried'
            or original.get('requestDigest') != proof_api().digest(original_request)
            or set(original.get('actions', {})) != set(expected_actions)
            or any(row.get('id') != command_id(step) or row.get('action') != expected_actions[step]
                   or row.get('status') != 'accepted' for step, row in original['actions'].items())
            or set(original.get('effects', {})) != {'online-start'}
            or original['effects']['online-start'].get('status') != 'completed'):
        raise ValueError('This is not the single completed check and failed observer')
    result = terminal.get('toolResult') or {}
    output = (result.get('result') or {}).get('output') or {}
    if (terminal.get('status') != 'original-owned-work-terminal-without-replay'
            or terminal.get('originalJourneySha256') != descriptor['journey']['sha256']
            or terminal.get('originalRequestSha256') != descriptor['request']['sha256']
            or (terminal.get('management') or {}).get('phase') != 'ready'
            or (result.get('result') or {}).get('success') is not False or output.get('returncode') != 1
            or 'The owned command reached its fixed bound without release' not in output.get('stderr', '')
            or not result.get('callId') or terminal.get('heldPreserved') is not True
            or terminal.get('workPreserved') is not True
            or any((terminal.get('child') or {}).get(key) != original['workWitness'][key]
                   for key in ('pid', 'birth'))
            or (terminal.get('child') or {}).get('currentBirth') is not None
            or (terminal.get('child') or {}).get('releasedFile') is not False
            or (terminal.get('child') or {}).get('completedFile') is not False
            or set(terminal.get('commandReceipts', {})) != set(expected_actions)
            or any(not isinstance(receipt, dict) for receipt in terminal['commandReceipts'].values())):
        raise ValueError('The original operation lacks its fixed-bound terminal proof')
    continuation_port(terminal['provider'])
    return original, terminal


def checked_application(state, target):
    updates = state['updates']
    if (updates.get('phase') in {'error', 'interrupted'} or updates.get('error')
            or not no_pending(updates)):
        raise RuntimeError('The original public update check failed or has pending effects')
    if updates.get('phase') == 'checking':
        return None
    application = updates.get('application') or {}
    if (updates.get('phase') != 'available' or updates.get('appAvailable') is not True
            or (updates.get('sequence') or {}).get('stage') != 'application'
            or application.get('status') != 'update' or application.get('canInstall') is False
            or application.get('waitingForSettlement')
            or application.get('revision') != target['source']
            or application.get('latest') != 'v' + target['version']
            or (application.get('consumerBundle') or {}).get('recipe') != target['recipe']
            or (application.get('releaseRecipe') or {}).get('sha256') != target['recipeSha256']):
        raise ValueError('The ordinary installed reader did not select the exact public update')
    return application


def completed_application_check(state, target, before):
    """Correlate this fixture's one admitted check, not its async receipt."""
    import math
    updates = state['updates']
    if (updates.get('phase') not in {'installed', 'checking', 'available', 'checked'} or updates.get('error')
            or not no_pending(updates) or updates.get('intentRevision') != before['intentRevision'] + 1):
        raise ValueError('The original check failed, was superseded or has pending effects')
    timing = updates.get('checkTiming')
    if timing == before['checkTiming']:
        return None  # Includes the valid queued interval before phase=checking.
    values = [timing.get(key) for key in ('startedAt', 'finishedAt')] if isinstance(timing, dict) else []
    values += [updates.get('lastAttempt'), updates.get('lastCheck')]
    if (len(values) != 4 or any(type(value) not in (int, float) or not math.isfinite(value) for value in values)
            or not values[0] <= values[2] <= values[3] <= values[1]):
        raise ValueError('The original check has no complete successful owner timing')
    return checked_application(state, target)


def staged_application(state, target, work):
    updates = state['updates']
    if (updates.get('phase') in {'error', 'interrupted', 'activating'} or updates.get('error')
            or any(updates.get(key) for key in ('pendingRestart', 'pendingReplacement', 'pendingRelease'))):
        raise RuntimeError('The original update preparation failed or began replacement')
    if updates.get('phase') in {'available', 'staging'}:
        return None
    pending, offered = updates.get('pendingApp') or {}, updates.get('updateAction') or {}
    selected = offered.get('target') or {}
    if (updates.get('phase') != 'app-staged' or pending.get('revision') != target['source']
            or (pending.get('consumerBundle') or {}).get('recipe') != target['recipe']
            or (pending.get('releaseRecipe') or {}).get('sha256') != target['recipeSha256']
            or any(not pending.get(key) or selected.get(key) != pending[key]
                   for key in ('revision', 'generation', 'attemptId'))):
        raise ValueError('The prepared public update target changed')
    # Staging publishes while its manager lock is still held. Wait for the
    # canonical offer after that operation settles, never infer it from phase.
    if offered.get('canWait') is not True:
        if offered.get('phase') == 'unavailable':
            return None
        raise ValueError('The ordinary command no longer owns the update wait')
    if (offered.get('phase') != 'ready' or offered.get('canApply') is not False
            or offered.get('canSuspend') is not False
            or not any(row.get('kind') == 'runtime' and row.get('sessionId') == work
                       for row in updates.get('blockers', []))):
        raise ValueError('The actual command is not the offered runtime blocker')
    return updates


def work_preservation(row):
    if not row or row.get('collaborationGeneration') or row.get('generations'):
        raise ValueError('The zero-inference work chat started a model generation')
    return {key: row.get(key) for key in ('id', 'workspace', 'runtimeSessionId', 'nativeProject',
        'selection', 'nextMessage', 'nextMessageRevision', 'interruptionRevision', 'queuedMessages', 'messages')}


def require_tool_result(value):
    body = value.get('result') or {}
    if (not value.get('callId') or body.get('success') is not True
            or (body.get('output') or {}).get('returncode') != 0):
        raise RuntimeError('The original ordinary command failed or was refused')
    return value


class NoInference:
    """List the synthetic model, but reject and count every inference attempt."""
    def __init__(self, *, port=0):
        self.port = port

    def __enter__(self):
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
        import threading
        self.requests = []
        owner = self
        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                owner.requests.append({'method': 'GET', 'path': self.path})
                status = 200 if self.path == '/v1/models' else 404
                raw = json.dumps({'object': 'list', 'data': [{'id': 'gpt-4.1-mini', 'object': 'model',
                    'created': 0, 'owned_by': 'fixture'}]}).encode()
                self.send_response(status); self.send_header('Content-Length', str(len(raw)))
                self.end_headers(); self.wfile.write(raw)
            def do_POST(self):
                owner.requests.append({'method': 'POST', 'path': self.path})
                self.send_response(503); self.send_header('Content-Length', '0'); self.end_headers()
            def log_message(self, *args):
                pass
        self.server = ThreadingHTTPServer(('127.0.0.1', self.port), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.url = f'http://127.0.0.1:{self.server.server_port}/v1'
        return self

    def require_no_inference(self):
        if any(row != {'method': 'GET', 'path': '/v1/models'} for row in self.requests):
            raise RuntimeError('The zero-inference journey observed an unexpected provider request')

    def __exit__(self, *_):
        self.server.shutdown(); self.server.server_close(); self.thread.join(5)
        if self.thread.is_alive():
            raise RuntimeError('The owned synthetic listener has not stopped')


def process_birth(pid):
    try:
        raw = Path(f'/proc/{pid}/stat').read_text()
    except FileNotFoundError:
        return None
    return raw[raw.rindex(')') + 2:].split()[19]


def work_request(value):
    import re
    closed(value, ('schemaVersion', 'uid', 'directory', 'nonce', 'seconds', 'python', 'fixtureSha256'), 'owned work')
    directory = Path(value['directory'])
    if (sys.platform != 'linux' or type(value['uid']) is not int or value['uid'] != os.getuid()
            or os.getuid() == 0 or type(value['schemaVersion']) is not int
            or value['schemaVersion'] != 1 or type(value['seconds']) is not int
            or not 1 <= value['seconds'] <= 480 or not re.fullmatch('[a-f0-9]{32}', str(value['nonce']))
            or directory.resolve() != directory or not directory.is_relative_to(Path.home())
            or hashlib.sha256(Path(__file__).read_bytes()).hexdigest() != value['fixtureSha256']
            or str(Path(sys.executable).resolve()) != str(Path(value['python']).resolve())):
        raise ValueError('The ordinary work request changed its owned source/account/path')
    return value


def private_directory(path):
    import stat
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    info = os.fstat(fd)
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        os.close(fd)
        raise ValueError('The fixture work directory is not private')
    return fd


def ipc_write(fd, name, value):
    raw = (json.dumps(value, sort_keys=True) + '\n').encode()
    output = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=fd)
    with os.fdopen(output, 'wb') as stream:
        stream.write(raw); stream.flush(); os.fsync(stream.fileno())


def ipc_read(fd, name):
    import stat
    source = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd)
    try:
        info = os.fstat(source)
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_nlink != 1
                or info.st_mode & 0o077 or info.st_size > 4096):
            raise ValueError('The fixture signal is not one private ordinary file')
        raw = os.read(source, 4097)
        after = os.fstat(source)
        if len(raw) > 4096 or any(getattr(info, key) != getattr(after, key)
                                 for key in ('st_dev', 'st_ino', 'st_size', 'st_mtime_ns', 'st_ctime_ns')):
            raise ValueError('The fixture signal changed during its read')
        return json.loads(raw)
    finally:
        os.close(source)


def owned_work(value):
    value = work_request(value)
    fd = private_directory(value['directory'])
    try:
        info = os.fstat(fd)
        witness = {'pid': os.getpid(), 'birth': process_birth(os.getpid()), 'nonce': value['nonce'],
                   'directoryDevice': info.st_dev, 'directoryInode': info.st_ino}
        ipc_write(fd, 'ready.json', witness)
        deadline = time.monotonic() + value['seconds']
        while True:
            try:
                signal = ipc_read(fd, 'release.json')
            except FileNotFoundError:
                signal = None
            if signal is not None:
                if signal != witness:
                    raise ValueError('The release does not belong to this original foreground command')
                ipc_write(fd, 'completed.json', witness | {'released': True})
                return
            if time.monotonic() >= deadline:
                raise TimeoutError('The owned command reached its fixed bound without release')
            time.sleep(.1)
    finally:
        os.close(fd)


def require_work(witness, value):
    if (witness.get('nonce') != value['nonce'] or type(witness.get('pid')) is not int
            or witness['pid'] <= 1 or process_birth(witness['pid']) != witness.get('birth')):
        raise ValueError('The original foreground process is absent or changed')
    fd = private_directory(value['directory'])
    try:
        info = os.fstat(fd)
        if (info.st_dev, info.st_ino) != (witness['directoryDevice'], witness['directoryInode']):
            raise ValueError('The foreground command directory changed')
    finally:
        os.close(fd)


def release_work(value, witness):
    require_work(witness, value)
    fd = private_directory(value['directory'])
    try:
        info = os.fstat(fd)
        if (info.st_dev, info.st_ino) != (witness['directoryDevice'], witness['directoryInode']):
            raise ValueError('The original release directory changed before writing')
        ipc_write(fd, 'release.json', witness)
    finally:
        os.close(fd)
    return {'signalWritten': True, 'pid': witness['pid'], 'birth': witness['birth']}


MAINTENANCE_CASE = 'installed-preference-maintenance-014144'
MAINTENANCE_SOURCE = '948574db553786ee5f9e544a221682c639d05a84'
STOPPED43_SHA = 'e4e33c77d6283c8187344e3b81d0b13412a100a405e6cd3b0bdd1a514431d99a'
ORIGINAL_CHATS = ('dbbe0191-456a-5fa3-90f5-513a5189d566', '5df78934-bd1c-5984-b104-a02c7f798b30')
MAINTENANCE_CONTINUATION = MAINTENANCE_CASE + '-after-lock-refusal'
COORDINATION_LOCKS = frozenset(('config/.shared-settings-migration.lock',
    'config/auth/session-secret.lock', 'config/auth/control-token.lock'))
MAINTENANCE_SEEDS = {'appearance-seed': 'appearance.preferences.update', 'held-chat': 'session.create',
    'held-draft': 'view.update', 'held-input': 'conversation.send', 'held-naming': 'session.naming',
    'held-stop': 'conversation.stop', 'notifications-seed': 'notifications.save',
    'read-before-seed': 'appearance.preferences.read', 'suggestions-seed': 'settings.update'}
MAINTENANCE_NEXT = ('read-seeded', 'preview-abandoned', 'read-abandoned', 'preview-stale',
    'change-after-preview', 'read-intentional-change', 'stale-apply', 'read-refused', 'preview-fresh',
    'apply-once', 'read-defaults', 'read-restarted-defaults', 'repair-info', 'read-repaired-defaults',
    'clear-owned-draft', 'archive-owned-chat')
MAINTENANCE_ORIGINAL_HASHES = {
    'request': '7b98f732d8b97f0cc9fe502b2865f6be74f05e78e1346660cad2bd4a5ab43889',
    'original': '1ae808d450f4c7d793715aef4aa128a013278b7077d12286e29fe71236ee00aa',
    'terminal': 'f36129176c7515c62484b41a142feeedf3bb4a7bdfdc6324299fbafa71403594',
    'observation': '61408396a0565c6838f75df463b739737c041d6009f5ee5e5c648602488915d2',
    'appearance': 'a9cd4692549a53ffbe99c39320bee35869fbddbae4299131cb80c25ca794cc76'}


def maintenance_id(step):
    import uuid
    return str(uuid.uuid5(uuid.NAMESPACE_URL, MAINTENANCE_CASE + ':' + step))


def maintenance_next_id(step):
    import uuid
    return str(uuid.uuid5(uuid.NAMESPACE_URL, MAINTENANCE_CONTINUATION + ':' + step))


def maintenance_receipt_matches(saved, delivered, host_instance):
    """The compact HTTP route adds these two fields after owner persistence."""
    return (isinstance(saved, dict) and isinstance(delivered, dict)
            and not {'hostInstanceId', 'stateRevision'}.intersection(saved)
            and type(delivered.get('stateRevision')) is int and delivered['stateRevision'] >= 0
            and delivered == {**saved, 'hostInstanceId': host_instance,
                              'stateRevision': delivered['stateRevision']})


def coordination_lock(home, relative):
    """These three FileLock entries coordinate access; they contain no data."""
    from contextlib import ExitStack
    import stat
    if relative not in COORDINATION_LOCKS:
        raise ValueError('Not a named canonical coordination lock')
    path = home / relative
    if path.resolve() != path:
        raise ValueError('A coordination lock path became an alias')
    before = path.lstat()
    fields = ('st_dev', 'st_ino', 'st_mode', 'st_uid', 'st_nlink', 'st_size')
    with ExitStack() as stack:
        parents, directory, parent_fd = [], home, None
        for segment in (None, *Path(relative).parts[:-1]):
            directory = directory / segment if segment else directory
            fd = os.open(segment or directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC,
                         **({'dir_fd': parent_fd} if parent_fd is not None else {}))
            stack.callback(os.close, fd)
            held = os.fstat(fd)
            if not stat.S_ISDIR(held.st_mode) or held.st_uid != os.getuid() or held.st_mode & 0o022:
                raise ValueError('A coordination lock parent is not private and owned')
            parents.append((directory, held))
            parent_fd = fd
        fd = os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC, dir_fd=parent_fd)
        stack.callback(os.close, fd)
        held, after = os.fstat(fd), path.lstat()
        if (not stat.S_ISREG(held.st_mode) or held.st_uid != os.getuid()
                or held.st_nlink != 1 or held.st_size != 0
                or any(getattr(before, key) != getattr(held, key) or
                       getattr(after, key) != getattr(held, key) for key in fields)):
            raise ValueError('A coordination lock is not the same empty owned ordinary file')
        for directory, pinned in parents:
            current = directory.lstat()
            if any(getattr(current, key) != getattr(pinned, key) for key in fields[:4]):
                raise ValueError('A private coordination lock parent changed')
        return {**dict(zip(('device', 'inode', 'mode', 'uid', 'links', 'size'),
                           (getattr(held, key) for key in fields))),
                'parents': {str(directory.relative_to(home)): [getattr(pinned, key) for key in fields[:4]]
                            for directory, pinned in parents}}


def maintenance_continuation_records(value, descriptor):
    """Admit only the retained failed-before-snapshot original, never replay it."""
    import re
    closed(descriptor, ('schemaVersion', 'case', 'output', 'fixtureHashes', 'request',
                       'original', 'terminal', 'observation', 'appearance'), 'maintenance continuation')
    if (type(descriptor['schemaVersion']) is not int or descriptor['schemaVersion'] != 1
            or descriptor['case'] != MAINTENANCE_CONTINUATION
            or descriptor['output'] != value['home'] + '/' + MAINTENANCE_CONTINUATION):
        raise ValueError('Not the distinct after-lock-refusal case')
    paths = {
        'request': Path(value['home']) / 'maintenance-014144-fixtures/maintenance-request.json',
        'original': Path(value['output']) / 'maintenance.json',
        'terminal': Path(__file__).with_name('maintenance-run-terminal.json').resolve(),
        'observation': Path(__file__).with_name('maintenance-resume-readonly.json').resolve(),
        'appearance': Path(__file__).with_name('maintenance-appearance-seed-shell-command.json').resolve()}
    records = {}
    for name, path in paths.items():
        expected = MAINTENANCE_ORIGINAL_HASHES[name]
        item = closed(descriptor[name], ('path', 'sha256'), 'original ' + name)
        if item != {'path': str(path), 'sha256': expected}:
            raise ValueError('The exact original observation binding changed')
        raw = proof_api().read(path, secret=True)
        if hashlib.sha256(raw).hexdigest() != expected:
            raise ValueError('An original observation changed')
        records[name] = json.loads(raw)
    original, observed = records['original'], records['observation']
    hashes = closed(descriptor['fixtureHashes'], FIXTURES, 'corrected fixture sources')
    if (records['request'] != value or any(not re.fullmatch('[a-f0-9]{64}', str(v)) for v in hashes.values())
            or any(hashes[name] != value['fixtureHashes'][name] for name in FIXTURES
                   if name != 'consumer_systemd_install.py')
            or original.get('requestDigest') != proof_api().digest(value)
            or original.get('case') != MAINTENANCE_CASE or original.get('status') != 'failed-or-unknown'
            or original.get('errorType') != 'ValueError'
            or original.get('error') != 'An owned proof or identity file is not private and ordinary.'
            or 'protected' in original or 'beforeHealth' in original
            or set(original.get('actions', {})) != set(MAINTENANCE_SEEDS)
            or any(row.get('id') != maintenance_id(step) or row.get('action') != MAINTENANCE_SEEDS[step]
                   or row.get('status') != 'accepted' or row.get('receipt', {}).get('accepted') is not True
                   for step, row in original['actions'].items())
            or original['actions']['notifications-seed'].get('terminal') != {'phase': 'ready', 'error': None}
            or set(original.get('effects', {})) != {'attach-client'}
            or original['effects']['attach-client'].get('status') != 'completed'
            or records['terminal'].get('exitCode') != 1 or records['terminal'].get('stdoutBytes') != 0
            or observed.get('originalRecord') != original or observed.get('activeMaintenanceProcesses') != []
            or observed.get('recoveryStateExists') is not False or observed.get('maintenance') is not None):
        raise ValueError('The original is not the completed seed and terminal lock-reader failure')
    return records


def require_no_maintenance_observer(port):
    """Only inspect same-account fixture processes and reserve the old listener port."""
    for number, entry in enumerate(Path('/proc').iterdir()):
        if number >= 4096:
            raise ValueError('The process observation exceeded the bounded owned trial')
        if not entry.name.isdigit() or int(entry.name) == os.getpid():
            continue
        try:
            if entry.stat().st_uid != os.getuid():
                continue
            args = (entry / 'cmdline').read_bytes().split(b'\0')
            if any(Path(os.fsdecode(arg)).name == 'consumer_systemd_install.py' for arg in args if arg):
                raise ValueError('An original maintenance observer still runs')
        except FileNotFoundError:
            continue
    with socket.socket() as listener:
        listener.bind(('127.0.0.1', port))


def maintenance_request(value):
    import re
    closed(value, ('schemaVersion', 'case', 'home', 'uid', 'root', 'output', 'port',
                   'release', 'provider', 'priorStoppedSha256', 'settingsSha256', 'fixtureHashes'),
           'installed maintenance request')
    if (type(value['schemaVersion']) is not int or value['schemaVersion'] != 1
            or value['case'] != MAINTENANCE_CASE or value['uid'] != 20073
            or value['home'] != '/home/lifecycle42' or value['port'] != 18461
            or value['root'] != value['home'] + '/Installed Amplifier 014142'
            or value['output'] != value['home'] + '/' + MAINTENANCE_CASE
            or value['priorStoppedSha256'] != STOPPED43_SHA):
        raise ValueError('This is not the stopped original guest and distinct maintenance case')
    release = closed(value['release'], ('version', 'source', 'manifestSha256',
                                        'publicGateSha256', 'adoptionReceiptSha256'), 'installed44 release')
    if (release['version'] != '0.141.44' or release['source'] != MAINTENANCE_SOURCE
            or any(not re.fullmatch('[a-f0-9]{64}', str(release[key]))
                   for key in ('manifestSha256', 'publicGateSha256', 'adoptionReceiptSha256'))
            or not re.fullmatch('[a-f0-9]{64}', str(value['settingsSha256']))):
        raise ValueError('Bind actual public44 and completed installed44 adoption before this case')
    continuation_port(value['provider'])  # Reuse only the original synthetic listener, never its input.
    hashes = closed(value['fixtureHashes'], FIXTURES, 'fixture sources')
    if any(not re.fullmatch('[a-f0-9]{64}', str(item)) for item in hashes.values()):
        raise ValueError('Every fixture companion needs its exact tested source')
    return value


def maintenance_admitted(value, resource):
    """Fresh identity proof; no boot, service command, HTTP or output before it."""
    value = maintenance_request(value)
    return installed44_admitted(value, resource, value['release'], value['settingsSha256'])


def installed44_admitted(value, resource, release, settings_sha256):
    import re
    closed(resource, ('schemaVersion', 'guestUuid', 'taskId', 'uid', 'home',
                      'managerNamespace', 'initNamespace', 'managerPid', 'managerBirth'), 'resource proof')
    if (sys.platform != 'linux' or os.getuid() != 20073 or str(Path.home()) != value['home']
            or type(resource['schemaVersion']) is not int or resource['schemaVersion'] != 1
            or resource['guestUuid'] != GUEST or resource['taskId'] != TASK
            or resource['uid'] != 20073 or resource['home'] != value['home']
            or type(resource['managerPid']) is not int or resource['managerPid'] <= 1
            or not re.fullmatch('[1-9][0-9]*', str(resource['managerBirth']))
            or not re.fullmatch(r'net:\[[1-9][0-9]*\]', str(resource['managerNamespace']))
            or resource['managerNamespace'] != resource['initNamespace']
            or os.readlink('/proc/self/ns/net') != resource['managerNamespace']
            or process_birth(resource['managerPid']) != resource['managerBirth']
            or Path(f"/proc/{resource['managerPid']}").stat().st_uid != 20073):
        raise ValueError('The fresh owned guest/user-manager identity is not confirmed')
    for key in ('root', 'output'):
        path = Path(value[key])
        if path.resolve() != path or path.parent.stat().st_uid != 20073:
            raise ValueError('The maintenance path changed or belongs to another account')
    for name, expected in value['fixtureHashes'].items():
        if hashlib.sha256(proof_api().read(Path(__file__).with_name(name))).hexdigest() != expected:
            raise ValueError('A maintained fixture companion changed')
    from amplifier_web import consumer_installation as owner, deployment_service as service
    import amplifier_web
    root = Path(value['root'])
    installed = owner.installed_target(root / 'app')
    runtime = owner.baseline_runtime(root / 'app')
    locations = owner.paths(root, installed['record'])
    if (str(locations['home']) != str(root / 'app') or locations['shared'] != root / 'shared'
            or Path(sys.executable).resolve() != runtime.python.resolve()
            or not Path(amplifier_web.__file__).resolve().is_relative_to(root / 'bootstrap')
            or (runtime.manifest['version'], runtime.manifest['source']) != (release['version'], release['source'])
            or runtime.sha256 != release.get('manifestSha256', (release.get('recipe') or {}).get('manifest', {}).get('sha256'))
            or hashlib.sha256(proof_api().read(root / 'shared/settings.yaml')).hexdigest() != settings_sha256):
        raise ValueError('Use the actual stable selected interpreter, payload and retained settings')
    registration = service.registration(root / 'app')
    if not service.registration_targets(registration[1], home=root / 'app', launcher=root / 'bin/amplifier-unified',
            workspace=locations['workspace'], ownership=locations['ownership']):
        raise ValueError('The original owned service registration changed')
    if process_birth(resource['managerPid']) != resource['managerBirth']:
        raise ValueError('The admitted user manager changed while checking the installation')
    return value


def maintenance_result(value, *, no_effect=False):
    if (not isinstance(value, dict) or (no_effect and
            (value.get('phase'), value.get('preferenceEffect')) != ('error', 'none'))
            or not no_effect and (value.get('phase') != 'ready' or value.get('error') is not None)):
        raise ValueError('The original maintenance outcome is failed or unknown')
    return value


def maintenance_detail(value):
    if (value.get('type') != 'object' or value.get('nextOffset') is not None
            or not isinstance(value.get('items'), list) or value.get('total') != len(value['items'])
            or len(value['items']) not in (2, 3)):
        raise ValueError('The original result detail is incomplete')
    result = {row['key']: row['value'] for row in value['items']}
    if len(result) != len(value['items']):
        raise ValueError('The original result detail contains repeated fields')
    return result


def repair_offer(frame):
    import re
    closed(frame, ('schemaVersion', 'event', 'token', 'action', 'channel', 'version',
                  'installedVersion', 'canConfirm', 'requiresPrivateFolder', 'message'), 'Repair plan frame')
    if (type(frame['schemaVersion']) is not int or frame['schemaVersion'] != 1 or frame['event'] != 'plan'
            or not re.fullmatch('[a-f0-9]{32}', str(frame['token']))
            or frame['action'] != 'repair' or frame['channel'] != 'recommended'
            or frame['version'] != '0.141.44' or frame['installedVersion'] != '0.141.44'
            or frame['canConfirm'] is not True or frame['requiresPrivateFolder'] is not False):
        raise ValueError('The real Repair offer changed; do not confirm or substitute a release')
    return frame['token']


def repair_outcome(mode, code, frame, saved):
    closed(frame, ('schemaVersion', 'event', 'result'), 'Repair result frame')
    if frame['schemaVersion'] != 1 or frame['event'] != 'result' or frame['result'] != saved:
        raise ValueError('Repair result frame and its private original disagree')
    if mode == 'cancel':
        valid = code == 2 and saved.get('ok') is True and saved.get('status') == 'cancelled'
    elif mode == 'stale':
        valid = (code == 1 and saved.get('ok') is False and saved.get('status') == 'failed'
                 and saved.get('failurePhase') == 'confirm')
    elif mode == 'confirm':
        valid = (code == 0 and saved.get('ok') is True and saved.get('status') == 'installed'
                 and saved.get('canStart') is True and saved.get('channel') == 'recommended'
                 and (saved.get('release') or {}).get('version') == '0.141.44'
                 and (saved.get('release') or {}).get('revision') == MAINTENANCE_SOURCE)
    else:
        valid = False
    if not valid:
        raise ValueError('The original Repair did not reach its selected terminal outcome')
    return saved


class InstalledMaintenance(InstalledJourney):
    """One scoped Reset and intact same-version external Repair, never replay."""
    def __init__(self, value, resource, continuation=None):
        self.continuation = maintenance_continuation_records(value, continuation) if continuation else None
        self.value = maintenance_admitted({**value, 'fixtureHashes': continuation['fixtureHashes']}
                                         if continuation else value, resource)
        self.root = Path(value['root'])
        self.output = Path(continuation['output'] if continuation else value['output'])
        self.client = maintenance_id('client')
        self.host = proof_api().Host(self.root / 'app')
        self.health(value['release'])
        self.require_idle()
        if self.continuation:
            self.require_continuation()
        if self.output.exists():
            raise ValueError('The original maintenance already exists; observe without replay')
        if self.output.resolve() != self.output or self.output.parent.stat().st_uid != os.getuid():
            raise ValueError('The distinct maintenance output is not owned')
        self.output.mkdir(mode=0o700)
        self.path = self.output / 'maintenance.json'
        self.record = {'schemaVersion': 1, 'case': MAINTENANCE_CONTINUATION if continuation else MAINTENANCE_CASE,
                       'requestDigest': proof_api().digest(value),
                       'status': 'started', 'actions': {}, 'effects': {}, 'cleanup': 'not attempted'}
        if continuation:
            self.record['original'] = continuation
        self.save()

    def action_id(self, step):
        return maintenance_next_id(step) if self.record.get('case') == MAINTENANCE_CONTINUATION else maintenance_id(step)

    def shell_command(self, identity):
        from contextlib import closing
        with closing(self.host.database()) as db:
            row = db.execute("SELECT value FROM shell_records WHERE kind='command' AND id=?", (identity,)).fetchone()
            return (True, json.loads(row[0])) if row else (False, None)

    def require_continuation(self):
        from contextlib import closing
        from amplifier_web import application_generations, consumer_installation, consumer_setup_operations
        from amplifier_web.notifications import Notifications
        original, seen, appearance = (self.continuation[key] for key in ('original', 'observation', 'appearance'))
        attached = original['effects']['attach-client']['result']
        health = self.health(self.value['release'])
        if (any(health.get(key) != seen['health'].get(key) for key in ('instanceId', 'dataIdentity', 'version', 'revision'))
                or attached.get('clientId') != self.client or attached.get('hostIdentity') != health['dataIdentity']
                or service_state() != seen['service']
                or consumer_installation.record(self.host.home) != seen['installed']
                or consumer_setup_operations.read(self.root / consumer_setup_operations.RECORD) != seen['operation']
                or self.retention() is not None
                or application_generations.binding_bytes(self.host.home) is not None):
            raise ValueError('The original running installation or maintenance boundary changed')
        for step, row in original['actions'].items():
            if step == 'appearance-seed':
                present, cached = self.shell_command(row['id'])
                if (not present or cached != appearance['record']
                        or not maintenance_receipt_matches(cached['receipt'], row['receipt'], attached['hostInstanceId'])
                        or self.host.command(row['id'])[0]):
                    raise ValueError('The original shell-owned appearance receipt changed')
            elif step == 'read-before-seed':
                # This read has no durable receipt by design. Its original HTTP
                # result and current seeded profile are independently retained.
                if self.host.command(row['id'])[0] or self.shell_command(row['id'])[0]:
                    raise ValueError('A nondurable original read acquired another command')
            else:
                expected = seen['originalCommandReceipts'][step]
                if (list(self.host.command(row['id'])) != expected or expected[0] is not True
                        or not maintenance_receipt_matches(expected[1], row['receipt'], attached['hostInstanceId'])):
                    raise ValueError('An original seed command receipt changed')
        for step in MAINTENANCE_NEXT:
            for identity in (maintenance_id(step), maintenance_next_id(step)):
                if self.host.command(identity)[0] or self.shell_command(identity)[0]:
                    raise ValueError('A later maintenance command already exists; never replay')
        for identity, receipt in seen['newCommands'].items():
            if list(self.host.command(identity)) != receipt:
                raise ValueError('An existing original command changed')
        for key in ('management', 'maintenance'):
            if self.saved_record('global', key) != seen[key]:
                raise ValueError('The saved maintenance controls changed')
        current_state = self.host.http('GET', '/api/state')
        if (current_state.get('managementResults') != seen['managementResults']
                or {key: current_state.get('updates', {}).get(key) for key in seen['updates']} != seen['updates']):
            raise ValueError('The authenticated maintenance controls changed')
        if (self.saved_record('global', 'settings') != seen['currentSettings']
                or Notifications(self.host.home).read() != seen['notificationPreferences']
                or proof_api().tls_material(self.host.home) != seen['tls']
                or proof_api().digest(proof_api().read(self.host.home / 'config/server.yaml')) != seen['serverSha256']
                or proof_api().digest(proof_api().read(self.host.home / 'config/auth/session-secret')) != seen['browserIdentity']):
            raise ValueError('A retained preference, configuration or browser identity changed')
        for sid, expected in seen['sessions'].items():
            current = self.host.session(sid)
            work_preservation(current)
            if current != expected:
                raise ValueError('A retained chat, held input or execution changed')
        with closing(self.host.database()) as db:
            client = db.execute('SELECT value FROM client_views WHERE id=?', (self.client,)).fetchone()
            profile = db.execute("SELECT value FROM shell_records WHERE kind='preferences' AND id='shared-reference-v2'").fetchone()
        if (client is None or json.loads(client[0]) != seen['ownedClientView']
                or profile is None or json.loads(profile[0]) != seen['ownedAppearance'][0]['value']):
            raise ValueError('The original attached client, draft or seeded profile changed')
        for path, expected in seen['oldLedgers'].items():
            if proof_api().digest(proof_api().read(Path(path), secret=True)) != expected:
                raise ValueError('An earlier original ledger changed')
        original_output = Path(self.continuation['request']['output'])
        if proof_api().digest(proof_api().read(original_output / 'maintenance.json', secret=True)) != MAINTENANCE_ORIGINAL_HASHES['original']:
            raise ValueError('The original failed ledger changed before continuation')
        if any((original_output / (step + '-result.json')).exists()
               for step in ('repair-cancel', 'repair-stale-decision', 'repair-once')):
            raise ValueError('An original external Repair result already exists')
        require_no_maintenance_observer(continuation_port(self.value['provider']))
        self.require_idle()
        if (self.health(self.value['release']).get('instanceId') != health['instanceId']
                or service_state() != seen['service']):
            raise ValueError('The original running host changed during admission')

    def api(self, method, path, payload=None):
        return self.host.http(method, path + ('&' if '?' in path else '?') + 'clientId=' + self.client, payload)

    def action(self, step, action, args):
        identity = self.action_id(step)
        if (self.host.command(identity)[0] or step in self.record['actions']
                or self.record.get('case') == MAINTENANCE_CONTINUATION and self.shell_command(identity)[0]):
            raise RuntimeError('An original maintenance action already exists; never replay')
        self.record['actions'][step] = {'id': identity, 'action': action, 'status': 'issued'}
        self.save()
        receipt = proof_api().accepted(self.api('POST', '/api/actions', {'id': identity, 'action': action, 'args': args}))
        self.record['actions'][step].update(status='accepted', receipt=receipt)
        self.save()
        return receipt

    def state(self):
        return self.api('GET', '/api/state')

    def require_idle(self):
        updates = self.saved_record('global', 'updates') or {}
        if (not no_pending(updates) or updates.get('phase') in {'checking', 'staging', 'installing', 'awaiting_restart'}
                or (self.saved_record('global', 'management') or {}).get('phase') in {'working', 'queued'}):
            raise ValueError('Existing maintenance is not terminal; no new effect is permitted')
        for sid in ORIGINAL_CHATS:
            row = self.host.session(sid)
            work_preservation(row)
            if row.get('status') == 'running':
                raise ValueError('Original work is still active')

    def terminal(self, step, *, no_effect=False):
        identity = self.record['actions'][step]['id']
        deadline = time.monotonic() + 180
        while True:
            result = (self.saved_record('global', 'managementResults') or {}).get(identity)
            if result and result.get('phase') in {'ready', 'error'}:
                maintenance_result(result, no_effect=no_effect)
                self.record['actions'][step]['terminal'] = result
                self.save()
                return result
            if time.monotonic() >= deadline:
                raise TimeoutError('The original maintenance result remains unknown; no replay')
            time.sleep(.5)

    def attach(self, step, *, resume=None):
        result = self.effect(step, lambda: self.host.http('POST', '/api/clients/attach', {
            'clientId': self.client, 'kind': 'web', 'protocolVersion': 1, 'includeState': False,
            **({'resumeClientId': resume} if resume else {})}))
        if result.get('clientId') != self.client or not result.get('hostInstanceId') or not result.get('historyScope'):
            raise ValueError('The authenticated client scope was not confirmed')
        return result

    def preferences(self, step):
        result = self.action(step, 'appearance.preferences.read', {})['result']
        settings = self.saved_record('global', 'settings')
        from amplifier_web.notifications import Notifications
        return {'appearance': result['shared'], 'suggestedMessages': settings['suggestedMessages'],
                'suggestedMessagesRevision': settings['suggestedMessagesRevision'],
                'notifications': Notifications(self.host.home).read()}

    def retention(self):
        path = self.host.home / 'reset-recovery/state.json'
        return json.loads(proof_api().read(path, secret=True)) if path.exists() else None

    def protected_maintenance(self):
        from contextlib import closing
        from amplifier_web import deployment_service
        state = self.saved_record('global', 'settings').copy()
        for key in ('suggestedMessages', 'suggestedMessagesRevision'):
            state.pop(key, None)
        files, locks = {}, {}
        for number, path in enumerate((self.host.home / 'config').rglob('*')):
            if number >= 256:
                raise ValueError('The disposable configuration exceeds its bounded proof')
            if path.is_symlink():
                raise ValueError('An independent private configuration became a link')
            relative = str(path.relative_to(self.host.home))
            if relative in COORDINATION_LOCKS:
                locks[relative] = coordination_lock(self.host.home, relative)
            elif path.is_file() and path != self.host.home / 'config/notifications.json':
                files[relative] = proof_api().digest(proof_api().read(path))
        from amplifier_web.notifications import Notifications, PRESENTATION_DEFAULTS
        notification = Notifications(self.host.home).read()
        notification = {key: item for key, item in notification.items() if key not in PRESENTATION_DEFAULTS}
        with closing(self.host.database()) as db:
            client_rows = db.execute('SELECT id,value FROM client_views LIMIT 101').fetchall()
            shell_rows = db.execute("SELECT kind,id,value FROM shell_records WHERE kind NOT IN ('change','command') LIMIT 1001").fetchall()
            if len(client_rows) > 100 or len(shell_rows) > 1000:
                raise ValueError('The disposable profile evidence exceeds its bounded proof')
            clients = {key: proof_api().digest(json.loads(raw)) for key, raw in client_rows
                       if key not in {maintenance_id('client'), maintenance_id('resumed-client')}}
            shell = {kind + ':' + identity: proof_api().digest(json.loads(raw)) for kind, identity, raw in shell_rows
                if (kind, identity) != ('preferences', 'shared-reference-v2')
                and identity not in {maintenance_id('client'), maintenance_id('resumed-client')}}
            own = db.execute('SELECT value FROM client_views WHERE id=?', (self.client,)).fetchone()
            own = json.loads(own[0]) if own else {}
        chats = {sid: proof_api().digest(work_preservation(self.host.session(sid)))
                 for sid in (*ORIGINAL_CHATS, maintenance_id('held-chat')) if self.host.session(sid)}
        registration, contents = deployment_service.registration(self.host.home)
        return {'chats': chats, 'settings': proof_api().digest(state), 'config': files, 'coordinationLocks': locks,
                'serviceRegistration': {'path': str(registration), 'sha256': proof_api().digest(contents)},
                'connections': proof_api().digest(proof_api().read(self.root / 'shared/settings.yaml')),
                'notificationDelivery': proof_api().digest(notification), 'otherClients': clients, 'otherAppearance': shell,
                'ownedDraft': (own.get('drafts') or {}).get(maintenance_id('held-chat')),
                'selectedSessionId': own.get('selectedSessionId')}

    def preview(self, step):
        self.action(step, 'maintenance.reset', {'parts': ['preferences']})
        self.terminal(step)
        result = (self.saved_record('global', 'maintenance') or {}).get('resetPreview') or {}
        if (result.get('parts') != ['preferences'] or result.get('changes') !=
                ['Global appearance', 'Suggested messages', 'Notification presentation']
                or len(result.get('confirmationToken', '')) != 32):
            raise ValueError('The actual preference preview differs from its explicit scope')
        return result['confirmationToken']

    def apply_preferences(self, step, token, *, no_effect=False):
        self.action(step, 'maintenance.reset', {'parts': ['preferences'], 'apply': True,
                    'confirmation': 'RESET', 'confirmationToken': token})
        # The live terminal publication is deliberately not read. Completion
        # is confirmed from the exact durable command before normal restart.
        return self.terminal(step, no_effect=no_effect)

    def seed(self):
        sid = maintenance_id('held-chat')
        if self.host.session(sid):
            raise ValueError('The new diagnostic chat already exists; never repeat its seed')
        result = self.action('held-chat', 'session.create', {'id': sid,
            'title': 'Owned preference maintenance', 'bundle': 'work', 'location': {'kind': 'managed'},
            'select': False, 'selection': {'instance': CASE, 'model': 'gpt-4.1-mini'}})
        if result.get('sessionId') != sid:
            raise ValueError('The new chat did not retain its requested identity')
        self.action('held-naming', 'session.naming', {'id': sid, 'automatic': False})
        self.action('held-stop', 'conversation.stop', {'sessionId': sid})
        self.action('held-input', 'conversation.send', {'sessionId': sid, 'deliveryMode': 'after_turn',
            'text': 'Keep this new maintenance input held.',
            'expectedInterruptionRevision': self.host.session(sid)['interruptionRevision']})
        self.action('held-draft', 'view.update', {'sessionId': sid,
            'patch': {'draft': 'Keep this private maintenance draft unsent.'}})
        row = self.host.session(sid)
        work_preservation(row)
        queue = row.get('queuedMessages') or {}
        if queue.get('status') != 'held' or len(queue.get('items') or []) != 1:
            raise ValueError('The new diagnostic input is not held')
        before = self.preferences('read-before-seed')
        if before['notifications'].get('enabled') is not False:
            raise ValueError('Notification delivery must already be disabled in this owned trial')
        self.action('appearance-seed', 'appearance.preferences.update', {'scope': 'shared',
            'expectedRevision': before['appearance']['revision'],
            'patch': {'scheme': 'dark', 'density': 'compact', 'accent': '#123456'}})
        self.action('suggestions-seed', 'settings.update', {'patch': {'suggestedMessages': True},
            'expectedSuggestedMessagesRevision': before['suggestedMessagesRevision']})
        # Presentation only. Never seed, remove or copy a delivery credential.
        self.action('notifications-seed', 'notifications.save', {'patch': {
            'desktop': False, 'preview': True, 'completionBadge': True, 'needsInput': True}})
        self.terminal('notifications-seed')
        return sid

    def require_preserved(self, before, label):
        current = self.protected_maintenance()
        compared = current
        setup_consumption = None
        if label == 'external-repair':
            setup_consumption = self.repair_setup_consumption(before, current)
            compared = {**current, 'settings': setup_consumption['previousSettingsSha256']}
        if compared != before:
            changed = sorted(key for key in before if before[key] != compared.get(key))
            self.record['preservationFailure'] = {'phase': label, 'changedOwners': changed}
            self.save()
            raise ValueError('Independent state changed during ' + label + ': ' + ', '.join(changed))
        self.record.setdefault('preservation', []).append({'phase': label, 'sha256': proof_api().digest(current),
            **({'setupChannelConsumption': setup_consumption} if setup_consumption else {})})
        self.save()

    def repair_setup_consumption(self, before, current):
        """Only normal Start's consumption of this exact completed Repair may differ."""
        import re
        from amplifier_web import consumer_installation, consumer_setup_operations, release_channel_settings
        effect = self.record['effects'].get('repair-once') or {}
        result = effect.get('result') or {}
        selected = result.get('operation') or {}
        previous = self.record.get('repairChannelSetupBefore')
        if (effect.get('status') != 'completed' or effect.get('terminal') is not True
                or effect.get('exitCode') != 0 or result.get('ok') is not True
                or result.get('status') != 'installed' or result.get('canStart') is not True
                or selected != self.record.get('repairOperation') or selected.get('root') != str(self.root)
                or not re.fullmatch('[a-f0-9]{32}', str(selected.get('id')))
                or not re.fullmatch('[a-f0-9]{32}', str(previous)) or previous == selected['id']
                or result.get('root') != str(self.root) or result.get('home') != str(self.host.home)
                or result.get('channel') != 'recommended'
                or result.get('version') != '0.141.44' or result.get('revision') != MAINTENANCE_SOURCE
                or (result.get('release') or {}).get('version') != '0.141.44'
                or (result.get('release') or {}).get('revision') != MAINTENANCE_SOURCE
                or effect.get('resultFile') != str(self.output / 'repair-once-result.json')):
            raise ValueError('No exact completed original Repair authorizes a setup consumption')
        if json.loads(proof_api().read(Path(effect['resultFile']), secret=True)) != result:
            raise ValueError('The private original Repair result changed')
        installed = consumer_installation.record(self.host.home)
        choice = release_channel_settings._setup_choice(self.host.home)
        operation = consumer_setup_operations.read(self.root / consumer_setup_operations.RECORD)
        expected = {'operation': selected['id'], 'channel': 'recommended',
                    'version': '0.141.44', 'revision': MAINTENANCE_SOURCE}
        if (installed.get('root') != str(self.root) or installed.get('home') != str(self.host.home)
                or choice != expected or operation.get('id') != selected['id']
                or operation.get('phase') not in {'installed', 'ready'}):
            raise ValueError('The private installed setup choice differs from the original Repair')
        settings = self.saved_record('global', 'settings').copy()
        for key in ('suggestedMessages', 'suggestedMessagesRevision'):
            settings.pop(key, None)
        updates = settings.get('updates') or {}
        if (proof_api().digest(settings) != current['settings'] or updates.get('channel') != 'recommended'
                or updates.get('channelSetupOperation') != selected['id']):
            raise ValueError('Startup did not consume the exact completed Repair channel choice')
        restored = {**settings, 'updates': {**updates, 'channelSetupOperation': previous}}
        restored_hash = proof_api().digest(restored)
        if restored_hash != before['settings']:
            raise ValueError('A setting other than the exact Repair consumption changed')
        return {'previous': previous, 'current': selected['id'], 'channel': 'recommended',
                'previousSettingsSha256': restored_hash, 'currentSettingsSha256': current['settings']}

    def defaults(self, step, before):
        from amplifier_web.appearance_preferences import DEFAULTS
        from amplifier_web.notifications import PRESENTATION_DEFAULTS
        after = self.preferences(step)
        expected = {**DEFAULTS, 'executionVisibility': {'step': True, 'turn': True, 'conversation': True}}
        if (after['appearance']['values'] != expected or after['suggestedMessages'] is not False
                or after['suggestedMessagesRevision'] != before['suggestedMessagesRevision'] + 1
                or any(after['notifications'].get(key) != value for key, value in PRESENTATION_DEFAULTS.items())):
            raise ValueError('The three named preference owners did not reach their actual defaults')
        return after

    def committed_reset(self, before):
        deadline = time.monotonic() + 90
        while True:
            # The SQLite outcome commits before the existing retention owner
            # finishes its atomic file replacements. Its later publication is
            # the boundary for reading that still-strict private snapshot.
            maintenance = self.saved_record('global', 'maintenance') or {}
            if not isinstance(maintenance.get('resetRetention'), dict):
                if time.monotonic() >= deadline:
                    raise TimeoutError('The original Reset retention owner has not settled')
                time.sleep(.25)
                continue
            state = self.retention()
            added = set((state or {}).get('operations', {})) - set((before or {}).get('operations', {}))
            if len(added) > 1:
                raise ValueError('More than one Reset recovery operation was created')
            if added:
                identity = next(iter(added))
                row = state['operations'][identity]
                if row.get('state') == 'successful' and row.get('preferenceEffect') == 'committed':
                    if row.get('coverage') != 'preferences':
                        raise ValueError('The recovery record covers a different operation')
                    return identity, state
                if row.get('state') == 'unresolved':
                    raise ValueError('The original Reset retains an unresolved recovery record')
            if time.monotonic() >= deadline:
                raise TimeoutError('The original Reset recovery record has not settled')
            time.sleep(.25)

    def archive(self, identity):
        import io
        import tarfile
        from amplifier_web.notifications import PRESENTATION_DEFAULTS
        raw = proof_api().read(self.host.home / 'backups' / identity / 'private-state.tar.gz', secret=True)
        with tarfile.open(fileobj=io.BytesIO(raw), mode='r:gz') as archive:
            members = archive.getmembers()
            if len(members) != 1 or members[0].name != 'preferences.json' or not members[0].isfile() or members[0].size > 2*1024*1024:
                raise ValueError('The Reset archive contains unrelated private state')
            value = json.loads(archive.extractfile(members[0]).read())
        closed(value, ('version', 'scope', 'operationId', 'before'), 'preference preimage')
        closed(value['before'], ('home', 'appearance', 'suggestions', 'notifications'), 'preference participants')
        notification = closed(value['before']['notifications'], ('present', 'parent', 'identity', 'sha256', 'presentation'),
                              'notification presentation preimage')
        if (value['version'] != 1 or value['scope'] != 'preferences' or value['operationId'] != identity
                or set(notification['presentation']) != set(PRESENTATION_DEFAULTS)):
            raise ValueError('The Reset archive is not bound to the three scoped owners')
        return {'sha256': proof_api().digest(raw), 'members': ['preferences.json'],
                'operationId': identity, 'notificationDeliveryCopied': False}

    def result_after_restart(self, step):
        identity = self.record['actions'][step]['id']
        detail = self.api('GET', '/api/state/detail?path=/managementResults/' + identity + '&limit=3')
        result = maintenance_detail(detail)
        if result != self.record['actions'][step]['terminal']:
            raise ValueError('The original durable outcome changed across restart')
        return result

    def start(self, step):
        def start_once():
            native([self.root / 'bin/amplifier-unified', 'service', 'start', '--json'], timeout=180)
            self.host = proof_api().Host(self.root / 'app')
            return self.health(self.value['release'])
        return self.effect(step, start_once)

    def repair(self, step, mode, *, stale_token=None, preserved):
        """Drive only the actual installer's closed pipe; never force/kill/retry."""
        import selectors
        result_path = self.output / (step + '-result.json')
        if step in self.record['effects'] or result_path.exists():
            raise ValueError('The original external Repair already exists')
        self.record['effects'][step] = {'status': 'issued', 'resultFile': str(result_path)}
        self.save()
        command = [sys.executable, '-B', '-I', '-m', 'amplifier_web.consumer_online', '--repair',
            '--adopt-existing', '--existing-home', str(self.host.home), '--confirm-pipe', '--no-open',
            '--no-start', '--result-file', str(result_path)]
        process = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        original = self.record['effects'][step]
        original.update(pid=process.pid, birth=process_birth(process.pid))
        self.save()
        buffers, frames, stderr = {process.stdout: b''}, [], bytearray()
        deadline = time.monotonic() + 600
        rejected = None
        with selectors.DefaultSelector() as selector:
            selector.register(process.stdout, selectors.EVENT_READ)
            selector.register(process.stderr, selectors.EVENT_READ)
            while selector.get_map() or process.poll() is None:
                if time.monotonic() >= deadline:
                    original.update(status='unknown', processMayStillRun=process.poll() is None)
                    self.save()
                    raise TimeoutError('Original Repair exceeded its bound; observe its saved result, never repeat')
                for key, _ in selector.select(.2):
                    chunk = os.read(key.fileobj.fileno(), 8192)
                    if not chunk:
                        selector.unregister(key.fileobj)
                        continue
                    if key.fileobj is process.stderr:
                        stderr.extend(chunk)
                        if len(stderr) > 32768:
                            raise ValueError('Repair diagnostics exceeded the fixed bound')
                        continue
                    buffers[process.stdout] += chunk
                    if len(buffers[process.stdout]) > 128*1024:
                        raise ValueError('Repair frame exceeded the fixed bound')
                    while b'\n' in buffers[process.stdout]:
                        line, buffers[process.stdout] = buffers[process.stdout].split(b'\n', 1)
                        frame = json.loads(line)
                        frames.append(frame)
                        if len(frames) == 1:
                            try:
                                token = repair_offer(frame)
                                self.require_preserved(preserved, step + '-before-decision')
                                self.require_idle()
                            except (ValueError, RuntimeError) as error:
                                # EOF is the supported pre-effect Cancel. Keep
                                # the actual resulting original before refusal.
                                rejected = error
                                process.stdin.close()
                                continue
                            original['plan'] = frame
                            decision = {'schemaVersion': 1, 'token': stale_token if mode == 'stale' else token,
                                        'decision': 'cancel' if mode == 'cancel' else 'confirm'}
                            original['decisionIssued'] = decision
                            self.save()
                            process.stdin.write((json.dumps(decision) + '\n').encode())
                            process.stdin.flush()
                            process.stdin.close()
                        elif len(frames) != 2 or frame.get('event') != 'result':
                            raise ValueError('Unexpected additional Repair frame')
        code = process.wait(timeout=1)
        process.stdout.close(); process.stderr.close()
        if not process.stdin.closed:
            process.stdin.close()
        original.update(exitCode=code, terminal=True, stderrBytes=len(stderr), stderrSha256=proof_api().digest(bytes(stderr)))
        self.save()
        if rejected:
            original.update(status='refused-offer', result=frames[-1] if frames else None)
            self.save()
            raise rejected
        if len(frames) != 2 or buffers[process.stdout]:
            raise ValueError('Original Repair did not return its closed terminal frames')
        saved = json.loads(proof_api().read(result_path, secret=True))
        outcome = repair_outcome(mode, code, frames[1], saved)
        original.update(status='completed', result=outcome)
        self.save()
        return original['plan']['token'], outcome

    def run(self):
        from amplifier_web import consumer_installation, consumer_setup_operations
        if self.continuation:
            # A second fresh observation immediately precedes the first snapshot;
            # no attach, seed, old action ID or service Start is repeated.
            self.require_continuation()
        with NoInference(port=continuation_port(self.value['provider'])) as provider:
            first_client = (self.continuation['original']['effects']['attach-client']['result']
                            if self.continuation else self.attach('attach-client'))
            before_health = self.health(self.value['release'])
            originals = {sid: proof_api().digest(work_preservation(self.host.session(sid))) for sid in ORIGINAL_CHATS}
            sid = maintenance_id('held-chat') if self.continuation else self.seed()
            provider.require_no_inference()
            protected = self.protected_maintenance()
            if (any(protected['chats'][key] != value for key, value in originals.items())
                    or protected['ownedDraft'] != 'Keep this private maintenance draft unsent.'):
                raise ValueError('Seeding changed an original chat or did not save the private draft')
            self.record.update(protected=protected, beforeHealth=before_health, clientScope=first_client)
            self.save()
            journal_before = self.retention()
            seeded = self.preferences('read-seeded')
            self.preview('preview-abandoned')
            self.require_preserved(protected, 'abandoned-preview')
            if self.retention() != journal_before or self.preferences('read-abandoned') != seeded:
                raise ValueError('A preview changed preferences or created a recovery operation')
            token = self.preview('preview-stale')
            self.action('change-after-preview', 'appearance.preferences.update', {'scope': 'shared',
                'expectedRevision': seeded['appearance']['revision'], 'patch': {'scheme': 'light'}})
            intentional = self.preferences('read-intentional-change')
            self.apply_preferences('stale-apply', token, no_effect=True)
            if self.retention() != journal_before or self.preferences('read-refused') != intentional:
                raise ValueError('The explicitly refused Reset changed preferences or recovery state')
            self.require_preserved(protected, 'stale-no-effect')
            token = self.preview('preview-fresh')
            self.apply_preferences('apply-once', token)
            identity, journal_after = self.committed_reset(journal_before)
            if (self.saved_record('global', 'maintenance') or {}).get('operationId') != identity:
                raise ValueError('The durable Reset result and recovery operation differ')
            self.record.update(resetOperation=identity, recoveryArchive=self.archive(identity))
            self.defaults('read-defaults', intentional)
            self.require_preserved(protected, 'reset-completed')
            provider.require_no_inference()
            self.effect('normal-stop-after-reset', lambda: stopped(self.root))
            restarted = self.start('normal-start-after-reset')
            if restarted.get('instanceId') == before_health.get('instanceId'):
                raise ValueError('Normal restart did not produce an authenticated successor')
            previous = self.client
            self.client = maintenance_id('resumed-client')
            resumed = self.attach('attach-resumed-client', resume=previous)
            if resumed['historyScope'] != first_client['historyScope']:
                raise ValueError('Restart changed the authenticated history scope')
            self.result_after_restart('apply-once')
            self.result_after_restart('stale-apply')
            if self.retention() != journal_after:
                raise ValueError('Observing an original result changed the recovery ledger')
            self.defaults('read-restarted-defaults', intentional)
            self.require_preserved(protected, 'normal-restart-result')
            self.action('repair-info', 'maintenance.repairInfo', {})
            self.terminal('repair-info')
            info = (self.saved_record('global', 'maintenance') or {}).get('repairInfo') or {}
            if (info.get('status') != 'available' or info.get('platform') != 'linux'
                    or info.get('channel') != 'recommended'
                    or (info.get('installation') or {}).get('root') != str(self.root)
                    or (info.get('installation') or {}).get('home') != str(self.host.home)):
                raise ValueError('The serving app did not assess this exact external Repair target')
            binding = consumer_installation.record(self.host.home)
            old_operation = consumer_setup_operations.read(self.root / consumer_setup_operations.RECORD)
            self.record['repairChannelSetupBefore'] = self.saved_record('global', 'settings')['updates'].get('channelSetupOperation')
            self.save()
            service = service_state()
            cancelled, _ = self.repair('repair-cancel', 'cancel', preserved=protected)
            if consumer_installation.record(self.host.home) != binding or service_state() != service:
                raise ValueError('Cancelled Repair changed software or its service')
            self.repair('repair-stale-decision', 'stale', stale_token=cancelled, preserved=protected)
            if consumer_installation.record(self.host.home) != binding or service_state() != service:
                raise ValueError('Stale Repair confirmation changed software or its service')
            _, repaired = self.repair('repair-once', 'confirm', preserved=protected)
            if service_state().get('MainPID') != '0' or service_state().get('ActiveState') != 'inactive':
                raise ValueError('No-start Repair did not preserve the stopped outcome')
            runtime = consumer_installation.baseline_runtime(self.host.home)
            if runtime.sha256 != self.value['release']['manifestSha256']:
                raise ValueError('Repair did not validate the exact public44 payload')
            operation = repaired.get('operation') or {}
            saved = consumer_setup_operations.read(self.root / consumer_setup_operations.RECORD)
            if (operation.get('root') != str(self.root) or not operation.get('id')
                    or operation['id'] == old_operation['id'] or saved['id'] != operation['id']
                    or saved.get('phase') != 'installed' or saved.get('revision') != MAINTENANCE_SOURCE):
                raise ValueError('Repair did not retain a new exact completed no-start operation')
            self.record['repairOperation'] = operation
            self.start('normal-start-after-repair')
            self.attach('reattach-after-repair')
            self.result_after_restart('apply-once')
            if self.retention() != journal_after:
                raise ValueError('Repair changed the retained Reset recovery record')
            self.defaults('read-repaired-defaults', intentional)
            self.require_preserved(protected, 'external-repair')
            provider.require_no_inference()
            # Only this case's draft/chat are cleaned through their owners.
            self.action('clear-owned-draft', 'view.update', {'sessionId': sid, 'patch': {'draft': ''}})
            self.action('archive-owned-chat', 'session.archive', {'id': sid})
            if not self.host.archived(sid) or self.protected_maintenance()['ownedDraft'] not in (None, ''):
                raise ValueError('The owned draft/chat cleanup is not confirmed')
            work_preservation(self.host.session(sid))
            held = self.host.session(sid).get('queuedMessages') or {}
            if held.get('status') != 'held' or len(held.get('items') or []) != 1:
                raise ValueError('Archiving drained the new held input')
            for original, expected in originals.items():
                if proof_api().digest(work_preservation(self.host.session(original))) != expected:
                    raise ValueError('Cleanup changed an original chat')
            provider.require_no_inference()
            self.record['providerRequests'] = provider.requests
            self.effect('normal-stop-after-maintenance', lambda: stopped(self.root))
        self.record.update(status='complete', cleanup='new draft cleared; new chat archived; listener closed; service stopped',
            limits=['Linux ARM installed API/systemd only; no graphical, Mac or Windows qualification.',
                    'Normal restart and missed terminal publication, not crash/unknown-write recovery.',
                    'Intact same-version external Repair; no damaged-file claim.',
                    'Original chats, held inputs, synthetic provider and recovery journals retained.',
                    'No model inference, real API key, new trust or device grant.'])
        self.save()


RETAINED_UPDATE = 'installed-014144-to-014145-wait-cancel'
RETAINED_QUALIFICATION = '53f9c3a75ebf08d58b3c6e94c23be8b6b4f512eea0155df72785347457f61be0'
RETAINED_STOPPED = 'cbf0329fcc7e5a5338b7c904d98a257ca84ece64b0a05fce7220c2774f6a3992'
RETAINED_STEPS = ('work-chat', 'held-chat', 'work-naming', 'held-naming', 'held-stop', 'held-input',
    'draft', 'check', 'work', 'app', 'wait-a', 'cancel-a', 'wait-b', 'stale-cancel-a',
    'refused-send-1', 'refused-send-2', 'refused-tool', 'clear-owned-draft', 'archive-work', 'archive-held')
RETAINED_CHECK_ORIGINALS = {
    'request': ('request-idle-guard.json', '3cf68b640d0999f4370c70f4ad7db5485b2bfcdc5c86682120e6a017f91e48c9'),
    'journey': ('journey.json', '18631073b5bd159c101f92f6a0464a0dd5b5a933955bfef489bd1b32ce06d904'),
    'check': ('check-refusal-readonly.json', '7c3a2e2bb5f68a59333ebb5538f681a3e168641256c92a4ab9e5cea65d311722'),
    'protected': ('post-check-protected-readonly.json', '59e259b493bc64360cd3245455de6ad65b3d1519c087ddaea359fb9506ad1ac8'),
}
RETAINED_WORK_ORIGINALS = {
    'request': ('inputs', 'request-after-check-detail.json', '40776845b64cf5e6ff58b769a9e8c3412987173f945caf3c367be9e2ef844b25'),
    'journey': ('output', 'after-check.json', 'bb4a7341e67da0d8152bd4fa54262d83cc82d5c1ab8bd48a3bddaf92d6a97a8d'),
    'work': ('work', 'request.json', 'ea9d600b74c4cbe1ddbce38476de408ba5074efdaf509c4ab092f7d318e73327'),
    'ready': ('work', 'ready.json', '11f3edab6be08d28e5e9a39ebcfb2eb41113e92d1a9ffdcb6b903660fc0d9d65'),
    'controller': ('inputs', 'work-observer-controller-terminal.json', '8d2222c37f883c3249370b26d14a2e9dfd8aeb24bced0e7569f80ee41d30af7f'),
    'terminal': ('inputs', 'work-observer-natural-terminal.json', 'aa0a4428897122d7ecdc94f533d568497e536bd2cc0deb4012a5cd130f919412'),
}
RETAINED_NEXT_WORK = '7c70cb16-389e-5e99-85b1-1a22363c7197'
RETAINED_OLD_CALL = '7c2e3fdd-1526-4719-a9be-79f905209ce1'
RETAINED_MARKER = 'config/shared-settings-861666da4bc17215.json'
RETAINED_MARKER_BEFORE = 'ddd6e92f65673695cb23725a4ef416e6b91e5ffadcb62db0d3154b63280e78d6'


def retained_id(step):
    import uuid
    return str(uuid.uuid5(uuid.NAMESPACE_URL, RETAINED_UPDATE + ':' + step))


def retained_request(value):
    import re
    from amplifier_web.consumer_composition import validate_recipe
    closed(value, ('schemaVersion', 'case', 'home', 'uid', 'root', 'output', 'port', 'baseline',
                   'target', 'provider', 'fixtureHashes', 'evidence'), 'retained update request')
    if (type(value['schemaVersion']) is not int or value['schemaVersion'] != 1
            or value['case'] != RETAINED_UPDATE or type(value['uid']) is not int or value['uid'] != 20073
            or value['home'] != '/home/lifecycle42' or type(value['port']) is not int or value['port'] != 18461
            or value['root'] != value['home'] + '/Installed Amplifier 014142'
            or value['output'] != value['home'] + '/' + RETAINED_UPDATE):
        raise ValueError('Only the distinct retained44 update case is admitted')
    baseline = closed(value['baseline'], ('version', 'source', 'manifestSha256', 'recipeSha256',
        'publicGateSha256', 'completedRepairOperation'), 'genuine installed44 baseline')
    target = closed(value['target'], ('version', 'source', 'recipe', 'recipeSha256', 'publicGateSha256'), 'public45 target')
    if (baseline['version'] != '0.141.44' or baseline['source'] != MAINTENANCE_SOURCE
            or baseline['manifestSha256'] != 'f40e9d333ba127e9679c80347dfca5f75d735cd2c5cc117e47c8d4b7e4208cea'
            or baseline['recipeSha256'] != '274feafd98987dbe9a82e389dffe252898e08736d960179e2874e12e48c76888'
            or baseline['completedRepairOperation'] != 'dbaef7c553754e638daae5ea551af329'
            or target['version'] != '0.141.45' or target['source'] != '02f52f24395a27398085f73973ee18126867f76f'
            or any(not re.fullmatch('[a-f0-9]{64}', str(selected[key])) for selected in (baseline, target)
                   for key in ('recipeSha256', 'publicGateSha256'))):
        raise ValueError('Both actual release identities must be bound before effects')
    recipe = validate_recipe(target['recipe'], target='linux-aarch64')
    if (recipe['version'], recipe['revision'], recipe['sequence']) != (target['version'], target['source'], 44):
        raise ValueError('The final public45 recipe differs from its selected source')
    if value['provider'] != {'id': CASE, 'module': 'provider-openai', 'baseUrl': 'http://127.0.0.1:44051/v1'}:
        raise ValueError('The saved synthetic provider must remain unchanged')
    hashes = closed(value['fixtureHashes'], FIXTURES, 'maintained sources')
    if any(not re.fullmatch('[a-f0-9]{64}', str(item)) for item in hashes.values()):
        raise ValueError('Every maintained source needs its tested digest')
    evidence = closed(value['evidence'], ('qualification', 'stopped', 'targetGate'), 'original evidence')
    for name, sha in (('qualification', RETAINED_QUALIFICATION), ('stopped', RETAINED_STOPPED),
                      ('targetGate', target['publicGateSha256'])):
        row = closed(evidence[name], ('path', 'sha256'), name)
        path = Path(row['path'])
        if row['sha256'] != sha or path.parent != Path(value['home']) / (RETAINED_UPDATE + '-inputs') or path.name != name + '.json':
            raise ValueError('The exact original evidence or its owned input path changed')
    return value


def retained_evidence(value):
    found = {}
    for name, row in value['evidence'].items():
        path = Path(row['path'])
        if path.resolve() != path or path.parent.stat().st_uid != os.getuid():
            raise ValueError('An original evidence path is aliased or foreign')
        raw = proof_api().read(path, secret=True)
        if hashlib.sha256(raw).hexdigest() != row['sha256']:
            raise ValueError('An original evidence file changed')
        found[name] = json.loads(raw)
    baseline, target = value['baseline'], value['target']
    qualification, seen, gate = (found[name] for name in ('qualification', 'stopped', 'targetGate'))
    if (qualification.get('status') != 'completed-with-preserved-fixture-failures'
            or qualification['final']['guest']['status'] != 'Stopped'
            or qualification['final']['guest']['guestUuid'] != GUEST
            or qualification['final']['guest']['taskId'] != TASK
            or qualification['final']['service']['MainPID'] != '0'
            or qualification['final']['service']['ActiveState'] != 'inactive'
            or qualification['final']['ownedCleanupComplete'] is not True
            or qualification['final']['threeChatWitnesses'] != seen['preservation']
            or set(seen['preservation']) != {*ORIGINAL_CHATS, maintenance_id('held-chat')}
            or seen['activeAppRepairFixtureProcesses'] or seen['pointer'] is not None
            or seen['syntheticListenerClosed'] is not True or not no_pending(seen['updates'])
            or seen['service']['MainPID'] != '0' or seen['service']['ActiveState'] != 'inactive'
            or (seen['manifest']['version'], seen['manifest']['source'], seen['manifest']['sha256']) !=
                (baseline['version'], baseline['source'], baseline['manifestSha256'])
            or seen['operation']['id'] != baseline['completedRepairOperation']
            or seen['operation']['phase'] != 'installed'
            or gate.get('version') != target['version'] or gate.get('source') != target['source']
            or gate.get('status') != 'public-application-and-all-six-native-package-checks-and-all-channels-passed'
            or gate.get('normalSelections') != 18 or gate.get('sourceChecks', {}).get('failed') != 0):
        raise ValueError('Original stopped baseline or full public45 gate is incomplete')
    return seen


def retained_check_original(value, descriptor):
    """Read only the one failed pre-work observer and its later owner proof."""
    closed(descriptor, RETAINED_CHECK_ORIGINALS, 'original retained check')
    found = {}
    for name, (filename, sha) in RETAINED_CHECK_ORIGINALS.items():
        item = closed(descriptor[name], ('path', 'sha256'), 'original ' + name)
        parent = Path(value['output']) if name == 'journey' else Path(value['home']) / (RETAINED_UPDATE + '-inputs')
        path = parent / filename
        if item != {'path': str(path), 'sha256': sha}:
            raise ValueError('The exact failed check observation changed')
        raw = proof_api().read(path, secret=True)
        if proof_api().digest(raw) != sha:
            raise ValueError('An original check input changed')
        found[name] = json.loads(raw)
    request, prior = found['request'], found['journey']
    revised = {**request, 'fixtureHashes': {**request['fixtureHashes'],
        'consumer_systemd_install.py': value['fixtureHashes']['consumer_systemd_install.py'],
        'consumer_api_model.py': value['fixtureHashes']['consumer_api_model.py']}}
    if revised != value or prior.get('requestDigest') != proof_api().digest(request):
        raise ValueError('Continuation may change only its two tested observation fixtures')
    expected = {'work-chat': 'session.create', 'work-naming': 'session.naming',
        'held-chat': 'session.create', 'held-naming': 'session.naming', 'held-stop': 'conversation.stop',
        'held-input': 'conversation.send', 'draft': 'view.update', 'check': 'updates.check'}
    if (prior.get('case') != RETAINED_UPDATE or prior.get('phase') != 'journey'
            or prior.get('status') != 'failed-or-unknown' or prior.get('errorType') != 'ValueError'
            or prior.get('error') != 'The ordinary installed reader did not select the exact public update'
            or set(prior.get('actions', {})) != set(expected)
            or any(row.get('id') != retained_id(step) or row.get('action') != expected[step]
                   or row.get('status') != 'accepted' for step, row in prior['actions'].items())
            or set(prior.get('effects', {})) != {'attach-client'}
            or prior['effects']['attach-client'].get('status') != 'completed'):
        raise ValueError('This is not the single seeded check before work')
    check, protected = found['check']['result'], found['protected']['result']
    if (found['check'].get('exitCode') != 0 or found['protected'].get('exitCode') != 0
            or check.get('readOnly') is not True or protected.get('readOnly') is not True
            or check.get('originalSha256') != descriptor['journey']['sha256']
            or check.get('originalControllerExited') is not True or check.get('workDirectoryAbsent') is not True
            or protected.get('allSeededProtectedStateEqual') is not True
            or protected.get('independentProfilesEqual') is not True
            or protected.get('loopbackOriginalListenerClosed') is not True
            or protected.get('snapshot') != prior['preservedBefore']
            or protected.get('independentProfiles') != prior['originalProfiles']):
        raise ValueError('The original check lacks terminal and preserved-state proof')
    return prior, check, protected


def retained_work_original(value, descriptor):
    """The one failed observer and its naturally expired work, never a retry."""
    closed(descriptor, RETAINED_WORK_ORIGINALS, 'original work observer')
    parents = {'inputs': Path(value['home']) / (RETAINED_UPDATE + '-inputs'),
               'output': Path(value['output']), 'work': Path(value['output']) / 'owned-work'}
    found = {}
    for name, (location, filename, sha) in RETAINED_WORK_ORIGINALS.items():
        path = parents[location] / filename
        if descriptor[name] != {'path': str(path), 'sha256': sha} or path.resolve() != path:
            raise ValueError('The exact original work observer identity changed')
        raw = proof_api().read(path, secret=True)
        if proof_api().digest(raw) != sha:
            raise ValueError('An immutable original work observer input changed')
        found[name] = json.loads(raw)
    request, prior, work, witness = (found[key] for key in ('request', 'journey', 'work', 'ready'))
    revised = {**request, 'fixtureHashes': {**request['fixtureHashes'],
        **{key: value['fixtureHashes'][key] for key in ('consumer_systemd_install.py', 'consumer_api_model.py')}}}
    checked = retained_check_original(value, prior.get('originalCheck'))
    seed, check, protected = checked
    terminal = found['terminal'].get('result') or {}
    if (revised != value or prior.get('requestDigest') != proof_api().digest(request)
            or prior.get('case') != RETAINED_UPDATE or prior.get('phase') != 'after-check'
            or prior.get('status') != 'failed-or-unknown' or prior.get('errorType') != 'RuntimeError'
            or prior.get('error') != 'The app did not return a bounded successful response.'
            or prior.get('effects') != {} or found['controller'].get('exitCode') != 1
            or set(prior.get('actions', {})) != set(RETAINED_STEPS[:9])
            or any(prior.get(key) != seed[key] for key in
                   ('beforeHealth', 'beforeService', 'chats', 'preservedBefore', 'originalProfiles'))
            or any(prior['actions'][key] != seed['actions'][key] for key in RETAINED_STEPS[:8])
            or prior['actions']['work'].get('id') != retained_id('work')
            or prior['actions']['work'].get('action') != 'runtime.control'
            or prior['actions']['work'].get('status') != 'accepted'):
        raise ValueError('This is not the original bounded work observer failure')
    if (work != {'schemaVersion': 1, 'uid': value['uid'], 'directory': str(parents['work']),
                 'nonce': '0420135844dd42b7b22a47225101a9d6', 'seconds': 480,
                 'python': str(Path(value['root']) / 'bootstrap/python/bin/python3.13'),
                 'fixtureSha256': request['fixtureHashes']['consumer_systemd_install.py']}
            or witness.get('nonce') != work['nonce'] or terminal.get('workWitness') != witness
            or found['terminal'].get('exitCode') != 0 or found['terminal'].get('stderr') != ''
            or terminal.get('originalJourneySha256') != descriptor['journey']['sha256']
            or any(terminal.get(key) is not True for key in ('readOnly', 'controllerExited', 'workProcessExited',
                'listenerClosed', 'remainingElevenAbsent', 'originalsEqual', 'protectedEqual', 'independentProfilesEqual'))
            or terminal.get('releaseExists') is not False or terminal.get('completedExists') is not False
            or terminal.get('health') != prior['beforeHealth'] or terminal.get('service') != prior['beforeService']
            or terminal.get('workManagement') != {'phase': 'ready', 'error': None}
            or terminal.get('originalCheckIntent') != check['updates']['intentRevision']
            or terminal.get('originalCheckTiming') != check['updates']['checkTiming']
            or terminal.get('ownerPhase') != 'available' or not no_pending(terminal.get('ownerPending', {}))):
        raise ValueError('The original work has no exact natural-terminal proof')
    result = terminal.get('workRuntimeResult') or {}
    body, output = result.get('result') or {}, (result.get('result') or {}).get('output') or {}
    if (result.get('callId') != RETAINED_OLD_CALL or body.get('success') is not False or body.get('error') is not None
            or type(output.get('returncode')) is not int or output['returncode'] != 1 or output.get('stdout') != ''
            or not output.get('stderr', '').endswith('TimeoutError: The owned command reached its fixed bound without release\n')
            or terminal.get('workRuntimeRow') != {'tool.invoke': result}
            or work_preservation(terminal.get('workSession')) != work_preservation(protected['newChats']['work'])):
        raise ValueError('The original timed-out work result or protected chat changed')
    for step in RETAINED_STEPS:
        expected = [False, None]
        if step in prior['actions']:
            expected = [True, {key: item for key, item in prior['actions'][step]['receipt'].items()
                               if key not in ('hostInstanceId', 'stateRevision')}]
        if terminal.get('commandReceipts', {}).get(step) != expected:
            raise ValueError('The original nine receipts or eleven unused actions changed')
    return {**found, 'checked': checked, 'terminal': terminal}


class RetainedUpdatesDetail:
    """Only the authenticated update fields used by this retained journey.

    The attached chat deliberately does not open Settings. Its normal snapshot
    omits update decisions, and detail pages contain references, not full nested
    values. Read those decisions at one revision, without hydrating release
    notes, diagnostic history, worker maps or unrelated state. This is fixture
    observation, never a replacement state owner.
    """
    FIELDS = {
        'phase', 'error', 'appAvailable', 'application', 'pendingApp', 'pendingRelease',
        'pendingRestart', 'pendingReplacement', 'sequence', 'intentRevision',
        'lastCheck', 'lastAttempt', 'checkTiming', 'blockers', 'drain',
        'updateAction', 'applicationResult',
    }
    SELECT = {
        '/updates': FIELDS,
        '/updates/drain': {'phase', 'result', 'waitForIdle', 'target', 'attemptId', 'hostInstanceId'},
        '/updates/applicationResult': {'phase', 'revision', 'attemptId', 'version', 'verifiedAt'},
        '/updates/pendingRestart': {'version', 'revision', 'attemptId', 'sourceInstanceId', 'requestedAt'},
        '/updates/pendingReplacement': {'version', 'revision', 'attemptId', 'sourceInstanceId', 'requestedAt'},
    }

    def __init__(self, api, revision):
        if type(revision) is not int or revision < 0:
            raise ValueError('The authenticated snapshot has no state revision')
        self.api, self.revision = api, revision
        self.requests, self.bytes, self.nodes = 0, 0, 0
        self.paths = []

    @staticmethod
    def pointer(path, key):
        return path + '/' + str(key).replace('~', '~0').replace('/', '~1')

    def selected(self, path, key):
        if path in self.SELECT:
            return key in self.SELECT[path]
        return not (path in {'/updates/application', '/updates/pendingApp'} and key == 'releaseNotes')

    def page(self, path, offset, limit=50):
        from urllib.parse import urlencode
        self.requests += 1
        if self.requests > 32:
            raise ValueError('The required update detail exceeded its request bound')
        self.paths.append(path)
        value = self.api('GET', '/api/state/detail?' + urlencode(
            {'path': path, 'limit': limit, 'offset': offset, 'revision': self.revision}))
        self.bytes += len(json.dumps(value).encode())
        if (self.bytes > 262144 or not isinstance(value, dict) or value.get('path') != path
                or type(value.get('revision')) is not int or value['revision'] != self.revision
                or type(value.get('offset')) is not int or value['offset'] != offset
                or not {'path', 'revision', 'offset', 'nextOffset', 'type'} <= value.keys()
                or value['nextOffset'] is not None and type(value['nextOffset']) is not int):
            raise ValueError('The required update detail identity, revision or byte bound changed')
        return value

    def read(self, path, *, reference=None, depth=0):
        result, kind, total, offset = None, None, None, 0
        seen = set()
        for _ in range(4):
            limit = 4096 if kind == 'string' or reference and reference['type'] == 'str' else 50
            page = self.page(path, offset, limit)
            page_kind = page.get('type')
            if kind is None:
                kind, total = page_kind, page.get('total')
                if (kind not in {'object', 'array', 'string', 'scalar'}
                        or kind != 'scalar' and (type(total) is not int or not 0 <= total <= (8192 if kind == 'string' else 64))
                        or reference is not None and (kind != {'dict': 'object', 'list': 'array', 'str': 'string'}.get(reference['type'])
                            or total != reference['size'])):
                    raise ValueError('The required update detail type or size changed')
                result = {} if kind == 'object' else [] if kind == 'array' else '' if kind == 'string' else page.get('value')
            expected = {'path', 'revision', 'offset', 'nextOffset', 'type'} | (
                {'value'} if kind == 'scalar' else {'value', 'total'} if kind == 'string' else {'items', 'total'})
            if (set(page) != expected or page_kind != kind or page.get('total') != total
                    or kind != 'scalar' and type(page['total']) is not int):
                raise ValueError('The required update detail changed between pages')
            if kind == 'scalar':
                if offset or page.get('nextOffset') is not None or 'value' not in page or isinstance(result, (dict, list, str)):
                    raise ValueError('The required update scalar is malformed')
                return result
            if kind == 'string':
                part = page.get('value')
                if not isinstance(part, str) or len(part) > limit:
                    raise ValueError('The required update text is malformed')
                result += part
                end = offset + len(part)
            else:
                rows = page.get('items')
                if not isinstance(rows, list) or len(rows) > 50:
                    raise ValueError('The required update page is malformed')
                end = offset + len(rows)
                for index, row in enumerate(rows, offset):
                    if not isinstance(row, dict) or set(row) != {'key', 'path', 'value'}:
                        raise ValueError('The required update member is malformed')
                    key = row['key']
                    if (kind == 'object' and (not isinstance(key, str) or key in seen)
                            or kind == 'array' and (type(key) is not int or key != index)
                            or row['path'] != self.pointer(path, key)):
                        raise ValueError('The required update member identity changed')
                    if kind == 'object':
                        seen.add(key)
                    if kind == 'array' or self.selected(path, key):
                        value = self.expand(row['value'], row['path'], depth + 1)
                        if kind == 'object':
                            result[key] = value
                        else:
                            result.append(value)
            if (end > total or page.get('nextOffset') != (end if end < total else None)
                    or end == offset and end < total):
                raise ValueError('The required update page is truncated or repeats')
            if end == total:
                if path in {'/updates/pendingRestart', '/updates/pendingReplacement'} and total and not result:
                    raise ValueError('The pending owner has no recognized identity; it is not absent')
                return result
            offset = end
        raise ValueError('The required update detail exceeded its page bound')

    def expand(self, value, path, depth=0):
        self.nodes += 1
        if depth > 8 or self.nodes > 1024:
            raise ValueError('The required update detail exceeded its nesting bound')
        if isinstance(value, dict) and '$statePath' in value:
            if (set(value) - {'$statePath', 'type', 'size', 'preview'} or value['$statePath'] != path
                    or value.get('type') not in {'dict', 'list', 'str'}
                    or type(value.get('size')) is not int or value['size'] < 0):
                raise ValueError('The required update reference is malformed or foreign')
            return self.read(path, reference=value, depth=depth)
        if isinstance(value, dict):
            if len(value) > 64 or '$resource' in value:
                raise ValueError('The required update object is not a complete bounded value')
            selected = {key: self.expand(item, self.pointer(path, key), depth + 1)
                        for key, item in value.items() if self.selected(path, key)}
            if path in {'/updates/pendingRestart', '/updates/pendingReplacement'} and value and not selected:
                raise ValueError('The pending owner has no recognized identity; it is not absent')
            return selected
        if isinstance(value, list):
            if len(value) > 64:
                raise ValueError('The required update array exceeded its bound')
            return [self.expand(item, self.pointer(path, index), depth + 1) for index, item in enumerate(value)]
        return value

    def updates(self):
        value = self.read('/updates')
        if not isinstance(value, dict) or not isinstance(value.get('phase'), str):
            raise ValueError('The required update owner is missing or malformed')
        for key, item in value.items():
            expected = (str, type(None)) if key in {'phase', 'error', 'pendingRelease'} else (bool,) if key == 'appAvailable' else (
                int,) if key == 'intentRevision' else (int, float, type(None)) if key in {'lastCheck', 'lastAttempt'} else (
                list,) if key == 'blockers' else (dict, type(None))
            if type(item) not in expected:
                raise ValueError('A required update field has the wrong type')
        return value


class RetainedUpdate(InstalledJourney):
    """One retained44 action original; later verify is read-only after controller exit."""
    def __init__(self, value, resource, *, terminal=None, after_check=None, after_work=None):
        from amplifier_web import consumer_installation, consumer_setup_operations, application_generations
        self.value = retained_request(value)
        self.original = retained_evidence(value)
        selected = value['target'] if terminal else value['baseline']
        installed44_admitted(value, resource, selected, self.original['protected']['connections'])
        self.root, self.output = Path(value['root']), Path(value['output'])
        self.client, self.active_work = retained_id('client'), None
        self.attached = terminal is not None or after_check is not None or after_work is not None
        self.host = proof_api().Host(self.root / 'app')
        self.read_only = terminal is not None
        self.path = self.output / ('verify.json' if terminal else 'after-work-observer.json' if after_work
                                   else 'after-check.json' if after_check else 'journey.json')
        if os.path.lexists(self.path) or not terminal and not after_check and not after_work and self.output.exists():
            raise ValueError('The original phase exists; never replay it')
        if terminal:
            self.prior = self.terminal_record(terminal)
            self.record = {'schemaVersion': 1, 'case': RETAINED_UPDATE, 'phase': 'verify',
                'requestDigest': proof_api().digest(value), 'original': terminal, 'status': 'started'}
            return
        installed = consumer_installation.record(self.host.home)
        operation = consumer_setup_operations.read(self.root / consumer_setup_operations.RECORD)
        if (installed != self.original['installed'] or operation != self.original['operation']
                or application_generations.binding_bytes(self.host.home) is not None):
            raise ValueError('The genuine installed44 private binding changed')
        self.require_idle()
        if self.retained_protected() != self.original_protected():
            raise ValueError('The stopped original protected state changed before admission')
        if after_work:
            import copy
            self.after_work = retained_work_original(value, after_work)
            self.after_check = self.after_work['checked']
            self.require_work_observer_original()
            prior = self.after_work['journey']
            self.record = {key: copy.deepcopy(prior[key]) for key in
                           ('beforeHealth', 'beforeService', 'chats', 'preservedBefore', 'originalProfiles')}
            self.record.update(schemaVersion=1, case=RETAINED_UPDATE, phase='after-work-observer',
                requestDigest=proof_api().digest(value), originalWork=after_work,
                previousActions=copy.deepcopy(prior['actions']), previousToolCallId=RETAINED_OLD_CALL,
                actions=copy.deepcopy(self.after_check[0]['actions']), status='started', effects={},
                cleanup='not attempted', controller={'pid': os.getpid(), 'birth': process_birth(os.getpid())})
            self.save()
            return
        if after_check:
            import copy
            self.after_check = retained_check_original(value, after_check)
            prior, _, _ = self.after_check
            self.require_checked_original()
            self.record = {key: copy.deepcopy(prior[key]) for key in ('actions', 'beforeHealth', 'beforeService',
                'chats', 'preservedBefore', 'originalProfiles')}
            self.record.update(schemaVersion=1, case=RETAINED_UPDATE, phase='after-check',
                requestDigest=proof_api().digest(value), originalCheck=after_check,
                status='started', effects={}, cleanup='not attempted',
                controller={'pid': os.getpid(), 'birth': process_birth(os.getpid())})
            self.save()
            return
        from contextlib import closing
        with closing(self.host.database()) as db:
            if db.execute('SELECT 1 FROM client_views WHERE id=?', (self.client,)).fetchone():
                raise ValueError('The new client already exists')
        if (any(self.host.command(retained_id(step))[0] for step in RETAINED_STEPS)
                or any(self.host.session(self.chat_id(role)) for role in ('work', 'held'))):
            raise ValueError('A new action or chat already exists; never replay it')
        self.output.mkdir(mode=0o700)
        self.record = {'schemaVersion': 1, 'case': RETAINED_UPDATE, 'phase': 'journey',
            'requestDigest': proof_api().digest(value), 'status': 'started', 'actions': {}, 'effects': {},
            'controller': {'pid': os.getpid(), 'birth': process_birth(os.getpid())}, 'cleanup': 'not attempted'}
        self.save()

    def action_id(self, step):
        if step not in RETAINED_STEPS:
            raise ValueError('This retained case owns no such mutation')
        return RETAINED_NEXT_WORK if step == 'work' and getattr(self, 'after_work', None) else retained_id(step)

    def save(self):
        import copy
        if hasattr(self, 'update_observation'):
            self.record['updateObservation'] = copy.deepcopy(self.update_observation)
        super().save()

    def chat_id(self, role):
        return retained_id(role + '-chat')

    def draft_args(self, held):
        return {'sessionId': held, 'patch': {'draft': 'Keep this unsent installed-update draft.'}}

    def api(self, method, path, payload=None, **kwargs):
        if self.read_only and method != 'GET':
            raise ValueError('Final verification cannot issue an action or attach a client')
        if self.active_work:
            self.require_active_work()
        scoped = path + ('&' if '?' in path else '?') + 'clientId=' + self.client if self.attached else path
        return self.host.http(method, scoped, payload, **kwargs)

    def journey_http(self, method, path, payload=None, **kwargs):
        return self.api(method, path, payload, **kwargs)

    def protected_state(self):
        return self.api('GET', '/api/state')

    def observe_local(self, predicate, label, timeout=180):
        # A file/archive witness has its own owner. Worker startup can publish
        # state continuously; no unrelated HTTP revision is a prerequisite for
        # observing that witness. The subsequent required update decisions
        # still use the authenticated detail reader, unchanged.
        deadline = time.monotonic() + timeout
        while True:
            result = predicate()
            if result:
                return result
            if time.monotonic() >= deadline:
                raise TimeoutError('Unconfirmed original ' + label + '; no effect was retried')
            time.sleep(.5)

    def observe_work_ready(self, directory):
        return self.observe_local(lambda: (directory / 'ready.json').exists(), 'ordinary approved foreground work')

    def state(self):
        # Keep the authenticated client view/settings, but read update decisions
        # through their public detail boundary, not the chat's thin projection.
        # Only an exact revision conflict plus observed advance permits a fresh
        # passive read. Other failed responses stay fatal, even during work. No
        # action, settings/view mutation or private Updates fallback is issued.
        snapshot = self.api('GET', '/api/state')
        advances = []
        self.update_observation = {'source': '/api/state/detail', 'unsuccessfulReads': advances}
        for attempt in range(3):
            if not isinstance(snapshot, dict) or not isinstance(snapshot.get('updates'), dict):
                raise ValueError('The authenticated snapshot has no Updates projection')
            detail = RetainedUpdatesDetail(self.api, snapshot.get('revision'))
            try:
                updates = detail.updates()
            except RuntimeError as error:
                self.update_observation['failure'] = {'errorType': type(error).__name__, 'revision': detail.revision}
                if not isinstance(error, proof_api().StateRevisionConflict):
                    raise
                self.update_observation['failure'].update(httpStatus=400, category='state-revision-conflict')
                if attempt == 2:
                    raise
                current = self.api('GET', '/api/state')
                if not isinstance(current, dict) or type(current.get('revision')) is not int or current['revision'] <= detail.revision:
                    raise
                advances.append({'errorType': type(error).__name__, 'oldRevision': detail.revision,
                                 'newRevision': current['revision'], 'httpStatus': 400,
                                 'category': 'state-revision-conflict'})
                snapshot = current
                continue
            self.update_observation = {'source': '/api/state/detail', 'revision': detail.revision,
                'requests': detail.requests, 'paths': detail.paths, 'bytes': detail.bytes,
                'unsuccessfulReads': advances}
            return {**snapshot, 'updates': updates}

    def require_idle(self):
        from amplifier_web.update_blockers import configuration_work
        updates = self.saved_record('global', 'updates') or {}
        drain = updates.get('drain') or {}
        management = self.saved_record('global', 'management') or {}
        if (not no_pending(updates) or updates.get('phase') in
                {'checking', 'staging', 'installing', 'activating', 'awaiting_restart', 'interrupted', 'error'}
                or drain.get('waitForIdle') or drain.get('phase') not in {None, 'released'}
                or management.get('phase') in {'working', 'queued', 'unknown'}):
            raise ValueError('An existing operation is active or unknown')
        for sid in self.original['preservation']:
            row = self.host.session(sid)
            work_preservation(row)
            # Host.session includes execution:null for an absent optional tree.
            # Retain a real historical tree (including its usage object) and use
            # the existing activity owner; object presence is not running work.
            # The complete original row must still match the stopped witness,
            # so changed/unknown execution cannot be admitted as historical.
            current = {key: value for key, value in row.items() if key != 'execution' or value is not None}
            if (row != self.original.get('sessions', {}).get(sid)
                    or configuration_work(current) is not None):
                raise ValueError('An original chat has active or unknown work')

    def original_protected(self):
        seen = self.original
        return {'chats': seen['preservation'], 'settings': seen['settings'], 'tls': seen['tls'],
            'chatLabels': {sid: {key: row.get(key) for key in ('title', 'archivedAt')}
                           for sid, row in seen['sessions'].items()},
            'dataIdentity': seen['dataIdentity'], 'browserIdentity': seen['browserIdentity'],
            'registration': seen['protected']['serviceRegistration'], 'connections': seen['protected']['connections'],
            'config': {key: item for key, item in seen['protected']['config'].items()
                       if key != 'config/consumer-installation.json'},
            'locks': seen['protected']['coordinationLocks'], 'view': seen['view'],
            'retention': seen['resetRetention'], 'oldFailures': seen['oldFailures']}

    def retained_protected(self):
        from amplifier_web import deployment_service, auth
        # The installation receipt is expected to change with the actual app
        # selection; it is checked by the canonical installed owner at both ends.
        # Every independent config file, preference and original chat remains exact.
        shared = InstalledMaintenance.protected_maintenance(self)
        return {'chats': shared['chats'], 'settings': self.saved_record('global', 'settings'),
            'chatLabels': {sid: {key: self.host.session(sid).get(key) for key in ('title', 'archivedAt')}
                           for sid in self.original['preservation']},
            'tls': proof_api().tls_material(self.host.home), 'dataIdentity': auth.data_identity(self.host.home),
            'browserIdentity': proof_api().digest(proof_api().read(self.host.home / 'config/auth/session-secret', secret=True)),
            'registration': shared['serviceRegistration'], 'connections': shared['connections'],
            'config': {key: item for key, item in shared['config'].items() if key != 'config/consumer-installation.json'},
            'locks': shared['coordinationLocks'], 'view': self.saved_record('global', 'view'),
            'retention': InstalledMaintenance.retention(self),
            'oldFailures': {name: proof_api().digest(proof_api().read(Path(name), secret=True))
                            for name in self.original['oldFailures']}}

    def independent_profiles(self):
        from contextlib import closing
        with closing(self.host.database()) as db:
            clients = db.execute('SELECT id,value FROM client_views LIMIT 101').fetchall()
            shell = db.execute("SELECT kind,id,value FROM shell_records WHERE kind NOT IN ('change','command') LIMIT 1001").fetchall()
            if len(clients) > 100 or len(shell) > 1000:
                raise ValueError('The bounded independent profile evidence is too large')
            return {'clients': {key: json.loads(raw) for key, raw in clients if key != self.client},
                    'shell': {kind + ':' + key: json.loads(raw) for kind, key, raw in shell if key != self.client},
                    'notifications': proof_api().digest(proof_api().read(self.host.home / 'config/notifications.json')),
                    'archives': {sid: self.host.archived(sid) for sid in self.original['preservation']},
                    'backupFiles': {identity: proof_api().digest(proof_api().read(
                        self.host.home / 'backups' / identity / 'private-state.tar.gz', secret=True))
                        for identity in self.original['resetRetention']['operations']}}

    def owned_draft(self, sid):
        from contextlib import closing
        with closing(self.host.database()) as db:
            row = db.execute('SELECT value FROM client_views WHERE id=?', (self.client,)).fetchone()
            if row is None:
                raise ValueError('The new owned client view is missing')
            return (json.loads(row[0]).get('drafts') or {}).get(sid)

    def protected(self, sid):
        return {**super().protected(sid), 'ownedDraft': self.owned_draft(sid),
                'originals': self.retained_protected(), 'profiles': self.independent_profiles()}

    def protected_equal(self, before, after):
        if before == after:
            return True
        if not isinstance(before, dict) or not isinstance(after, dict) or before.keys() != after.keys():
            return False
        # Compare raw snapshots; never rewrite or omit the migration marker.
        # Only this case's known newly created work directory can be appended
        # by the unchanged startup migration owner. Every other field is exact.
        if 'originals' in before:
            return ({key: value for key, value in before.items() if key != 'originals'}
                    == {key: value for key, value in after.items() if key != 'originals'}
                    and self.protected_equal(before['originals'], after['originals']))
        if ('config' not in before or not isinstance(before['config'], dict) or not isinstance(after['config'], dict)
                or {key: value for key, value in before.items() if key != 'config'}
                != {key: value for key, value in after.items() if key != 'config'}):
            return False
        old, current = before['config'], after['config']
        if (old.keys() != current.keys() or old.get(RETAINED_MARKER) != RETAINED_MARKER_BEFORE
                or {key: value for key, value in old.items() if key != RETAINED_MARKER}
                != {key: value for key, value in current.items() if key != RETAINED_MARKER}):
            return False
        path = self.host.home / RETAINED_MARKER
        try:
            if path.resolve() != path:
                return False
            raw = proof_api().read(path, secret=True)
            if len(raw) > 4096 or proof_api().digest(raw) != current.get(RETAINED_MARKER):
                return False
            marker = json.loads(raw)
            workspace = str(self.root / 'app/chats' / self.chat_id('work') / 'files')
            if (not isinstance(marker, dict) or set(marker) != {'global', 'workspaces'} or marker['global'] is not True
                    or not isinstance(marker['workspaces'], list) or not marker['workspaces']
                    or any(not isinstance(item, str) for item in marker['workspaces'])
                    or marker['workspaces'][-1] != workspace or marker['workspaces'].count(workspace) != 1
                    or raw != json.dumps(marker, indent=2).encode()):
                return False
            previous = {**marker, 'workspaces': marker['workspaces'][:-1]}
            return proof_api().digest(json.dumps(previous, indent=2).encode()) == RETAINED_MARKER_BEFORE
        except (OSError, ValueError, UnicodeError, RecursionError):
            return False

    def work_spec(self, already_checked):
        if not already_checked:
            raise ValueError('Public45 must be checked before bounded work begins')
        if getattr(self, 'after_work', None):
            return {**super().work_spec(False), 'directory': str(self.output / 'owned-work-after-observer'),
                    'nonce': '4e1be962aa4950ad924f691795c15338'}
        return {**super().work_spec(False), 'nonce': '0420135844dd42b7b22a47225101a9d6'}

    def work_ready(self, witness, value):
        self.active_work = witness, value

    def require_active_work(self):
        witness, value = self.active_work
        require_work(witness, value)
        directory = Path(value['directory'])
        result = (self.saved_record('global', 'managementResults') or {}).get(self.action_id('work')) or {}
        if (any((directory / name).exists() for name in ('release.json', 'completed.json'))
                or result.get('phase') in {'ready', 'error'}):
            raise ValueError('The bounded original work ended before this decision')

    def effect(self, name, function):
        if self.read_only:
            raise ValueError('Final verification has no effect authority')
        if name == 'release-owned-command':
            self.require_active_work()
        result = super().effect(name, function)
        if name == 'release-owned-command':
            self.active_work = None
        return result

    def require_checked_original(self):
        prior, check, protected = self.after_check
        if (process_birth(prior['controller']['pid']) == prior['controller']['birth']
                or service_state() != prior['beforeService']
                or self.health(self.value['baseline']) != prior['beforeHealth']):
            raise ValueError('The failed controller or original service identity changed')
        self.require_idle()
        state = self.state()
        updates = state['updates']
        if (not preferences_off(state) or updates.get('blockers')
                or any(updates.get(key) != check['updates'].get(key)
                       for key in ('intentRevision', 'lastCheck', 'lastAttempt', 'checkTiming'))):
            raise ValueError('The original completed check or current admission changed')
        selected = checked_application(state, self.value['target'])
        if selected is None:
            raise ValueError('The original check is not terminal')
        chats = {role: self.chat_id(role) for role in ('work', 'held')}
        if (prior['chats'] != chats or self.protected(chats['held']) != prior['preservedBefore']
                or self.independent_profiles() != prior['originalProfiles']
                or any(self.host.session(sid) != protected['newChats'][role] for role, sid in chats.items())
                or (self.output / 'owned-work').exists()):
            raise ValueError('A seeded chat, original scope or unused work path changed')
        for step in RETAINED_STEPS:
            current = self.host.command(self.action_id(step))
            expected = check['commands'][step]
            if tuple(expected) != current or (step not in prior['actions'] and current[0]):
                raise ValueError('An original command changed or a remaining action already exists')
            if step in prior['actions']:
                saved = {key: item for key, item in prior['actions'][step]['receipt'].items()
                         if key not in ('hostInstanceId', 'stateRevision')}
                if current != (True, saved):
                    raise ValueError('The original accepted command receipt changed')
        return selected

    def require_work_observer_original(self):
        seen = self.after_work
        prior, terminal, witness = seen['journey'], seen['terminal'], seen['ready']
        for owner in (self.after_check[0]['controller'], prior['controller'], witness):
            if process_birth(owner['pid']) == owner['birth']:
                raise ValueError('An original observer or bounded work process is still running')
        directory = Path(seen['work']['directory'])
        fd = private_directory(directory)
        try:
            info = os.fstat(fd)
            if (directory.resolve() != directory
                    or (info.st_dev, info.st_ino) != (witness['directoryDevice'], witness['directoryInode'])
                    or any(os.path.lexists(directory / name) for name in ('release.json', 'completed.json'))):
                raise ValueError('The original expired work directory or signals changed')
        finally:
            os.close(fd)
        self.require_idle()
        state = self.state()
        updates = state['updates']
        if (service_state() != prior['beforeService'] or self.health(self.value['baseline']) != prior['beforeHealth']
                or not preferences_off(state) or updates.get('blockers') or not no_pending(updates)
                or any(updates.get(key) != self.after_check[1]['updates'].get(key)
                       for key in ('intentRevision', 'lastCheck', 'lastAttempt', 'checkTiming'))):
            raise ValueError('The original check, host or current admission changed')
        selected = checked_application(state, self.value['target'])
        chats = prior['chats']
        if (selected is None or self.protected(chats['held']) != prior['preservedBefore']
                or self.independent_profiles() != prior['originalProfiles']
                or self.host.session(chats['held']) != self.after_check[2]['newChats']['held']
                or self.host.session(chats['work']) != terminal['workSession']
                or self.saved_record('runtime', chats['work']) != terminal['workRuntimeRow']
                or (self.saved_record('global', 'managementResults') or {}).get(retained_id('work')) != terminal['workManagement']
                or self.host.command(RETAINED_NEXT_WORK) != (False, None)
                or os.path.lexists(self.output / 'owned-work-after-observer')):
            raise ValueError('The terminal work, protected state or new work absence changed')
        for step in RETAINED_STEPS:
            if self.host.command(retained_id(step)) != tuple(terminal['commandReceipts'][step]):
                raise ValueError('An original receipt changed or a remaining action already exists')
        return selected

    def continue_after_check(self):
        if getattr(self, 'after_work', None):
            # Re-read immutable predecessors immediately before the one new
            # listener/work tail. No old request or command is ever replayed.
            self.after_work = retained_work_original(self.value, self.record['originalWork'])
            self.record['publicSelection'] = self.require_work_observer_original()
        else:
            self.record['publicSelection'] = self.require_checked_original()
        self.save()
        with NoInference(port=continuation_port(self.value['provider'])) as provider:
            self.exercise_update(provider, self.record['chats'], self.record['preservedBefore'], already_checked=True)
        self.record.update(status='awaiting-stable-settlement', listenerClosed=True,
            next='Confirm this controller has exited, observe normal stable settlement externally, then verify once')
        self.save()

    def run(self):
        with NoInference(port=continuation_port(self.value['provider'])) as provider:
            initial_service = service_state()
            if initial_service.get('MainPID') == '0' and initial_service.get('ActiveState') == 'inactive':
                self.effect('normal-start', lambda: native([self.root / 'bin/amplifier-unified', 'service', 'start', '--json'], timeout=180))
            elif initial_service.get('ActiveState') != 'active' or int(initial_service.get('MainPID', '0')) <= 1:
                raise ValueError('The original service state is unknown')
            self.record['beforeHealth'] = self.health(self.value['baseline'])
            self.record['beforeService'] = service_state()
            self.require_idle()
            state = self.state()
            if (self.retained_protected() != self.original_protected() or not preferences_off(state)
                    or state['updates'].get('blockers')):
                raise ValueError('Normal startup changed the retained state or update preferences')
            self.record['originalProfiles'] = self.independent_profiles()
            InstalledMaintenance.attach(self, 'attach-client')
            self.attached = True
            chats = self.seed_chats()
            before = self.protected(chats['held'])
            queue = before['session'].get('queuedMessages') or {}
            if (queue.get('status') != 'held' or len(queue.get('items') or []) != 1
                    or before['ownedDraft'] != self.draft_args(chats['held'])['patch']['draft']):
                raise ValueError('The new input was not held')
            self.record.update(chats=chats, preservedBefore=before)
            updates = self.state()['updates']
            intent = updates.get('intentRevision', 0)
            if type(intent) is not int or intent < 0:
                raise ValueError('The original check intent cannot be observed')
            before_check = {'intentRevision': intent, 'checkTiming': updates.get('checkTiming')}
            self.record['checkBefore'] = before_check
            self.action('check', 'updates.check', {})
            self.record['publicSelection'] = self.observe(
                lambda state: completed_application_check(state, self.value['target'], before_check), 'public45 check before work')
            self.save()
            self.exercise_update(provider, chats, before, already_checked=True)
        self.record.update(status='awaiting-stable-settlement', listenerClosed=True,
            next='Confirm this controller has exited, observe normal stable settlement externally, then verify once')
        self.save()

    def settle(self, stage):
        from consumer_wsl_service_update import completed
        self.record['stage'] = stage
        deadline = time.monotonic() + 360
        while True:
            try:
                health, updates = self.host.http('GET', '/api/health'), self.state()['updates']
            except (OSError, ValueError, RuntimeError) as error:
                self.record.setdefault('transientReadErrors', []).append(type(error).__name__)
            else:
                if updates.get('phase') in {'error', 'interrupted'}:
                    raise RuntimeError('The original installed update failed')
                if completed(health, updates, stage):
                    return health, updates, None, updates['applicationResult']
            if time.monotonic() >= deadline:
                raise TimeoutError('The original first restart acknowledgement is unconfirmed')
            time.sleep(1)

    def verify_payloads(self):
        from amplifier_web import application_generations, consumer_updates, consumer_installation
        selected = application_generations.active(self.host.home)
        stage = self.record['stage']
        if not selected or any(selected.get(key) != stage[key] for key in ('generation', 'version')) or selected['revision'] != stage['source']:
            raise ValueError('The actual active45 generation changed')
        runtime = consumer_updates.selected_runtime(selected['folder'], selected)
        if runtime.sha256 != self.value['target']['recipe']['manifest']['sha256']:
            raise ValueError('The active45 payload differs from its exact target manifest')
        if consumer_installation.baseline_runtime(self.host.home).sha256 != self.value['baseline']['manifestSha256']:
            raise ValueError('The protected original44 bootstrap changed before controller exit')
        self.record['payloadInventories'] = 'full selected45 and original installed44; stable settlement still pending'

    def cleanup_chats(self, provider, chats, *, retain):
        provider.require_no_inference()
        if (chats != {role: self.chat_id(role) for role in ('work', 'held')}
                or any(sid in self.original['preservation'] for sid in chats.values())):
            raise ValueError('Cleanup may archive only the two new owned chats')
        self.record['providerRequests'] = provider.requests
        self.action('clear-owned-draft', 'view.update', {'sessionId': chats['held'], 'patch': {'draft': ''}})
        for role, sid in chats.items():
            self.action('archive-' + role, 'session.archive', {'id': sid})
        self.observe_local(lambda: all(self.host.archived(sid) for sid in chats.values()), 'new owned chat archive')
        if (not self.protected_equal(self.original_protected(), self.retained_protected())
                or self.independent_profiles() != self.record['originalProfiles']
                or self.owned_draft(chats['held']) != ''):
            raise ValueError('Scoped cleanup changed an original protected scope')
        self.record['cleanup'] = {'ownedChatsArchived': True, 'ownedDraftCleared': True,
            'providerUnchanged': True, 'serviceRegistrationRetained': True, 'serviceStop': 'after final passive verification'}
        self.record['cleanupSessions'] = {sid: work_preservation(self.host.session(sid)) for sid in chats.values()}
        self.record['cleanupProfiles'] = self.independent_profiles()

    def terminal_record(self, descriptor):
        import re
        closed(descriptor, ('path', 'sha256', 'pid', 'birth', 'exitCode'), 'original controller terminal')
        if (descriptor['path'] not in {str(self.output / name) for name in
                                      ('journey.json', 'after-check.json', 'after-work-observer.json')}
                or descriptor['exitCode'] != 0
                or type(descriptor['exitCode']) is not int or type(descriptor['pid']) is not int
                or descriptor['pid'] <= 1 or not re.fullmatch('[1-9][0-9]*', str(descriptor['birth']))
                or not re.fullmatch('[a-f0-9]{64}', str(descriptor['sha256']))
                or process_birth(descriptor['pid']) == descriptor['birth']):
            raise ValueError('The original controller has not confirmed normal exit')
        raw = proof_api().read(Path(descriptor['path']), secret=True)
        if proof_api().digest(raw) != descriptor['sha256']:
            raise ValueError('The original controller outcome changed')
        prior = json.loads(raw)
        if Path(descriptor['path']).name == 'after-check.json':
            if prior.get('phase') != 'after-check':
                raise ValueError('The original continuation identity changed')
            retained_check_original(self.value, prior.get('originalCheck'))
        if Path(descriptor['path']).name == 'after-work-observer.json':
            original = retained_work_original(self.value, prior.get('originalWork'))
            if (prior.get('phase') != 'after-work-observer' or prior.get('previousActions') != original['journey']['actions']
                    or prior.get('previousToolCallId') != RETAINED_OLD_CALL
                    or prior.get('actions', {}).get('work', {}).get('id') != RETAINED_NEXT_WORK
                    or prior.get('toolResult', {}).get('callId') == RETAINED_OLD_CALL):
                raise ValueError('The successor work lineage changed')
        if (prior.get('status') != 'awaiting-stable-settlement' or prior.get('listenerClosed') is not True
                or prior.get('requestDigest') != proof_api().digest(self.value)
                or prior.get('controller') != {'pid': descriptor['pid'], 'birth': descriptor['birth']}
                or prior.get('cleanup', {}).get('providerUnchanged') is not True):
            raise ValueError('The original action journey is incomplete or unknown')
        require_tool_result(prior['toolResult'])
        return prior

    def verify(self):
        from amplifier_web import consumer_installation, consumer_setup_operations, application_generations
        from consumer_wsl_service_update import settled
        prior = self.prior
        health, updates = self.health(self.value['target']), self.state()['updates']
        installed = consumer_installation.record(self.host.home)
        operation = consumer_setup_operations.read(self.root / consumer_setup_operations.RECORD)
        if not settled(health, updates, prior['stage'], installed, operation, application_generations.binding_bytes(self.host.home)):
            raise ValueError('The normal stable-slot settlement has not completed; no action was issued')
        if (not self.protected_equal(self.original_protected(), self.retained_protected())
                or self.independent_profiles() != prior['cleanupProfiles']
                or any(work_preservation(self.host.session(sid)) != saved or not self.host.archived(sid)
                       for sid, saved in prior['cleanupSessions'].items()) or self.owned_draft(self.chat_id('held')) != ''):
            raise ValueError('Stable settlement changed protected data or owned cleanup')
        self.record.update(status='complete', health=health, settlement=operation,
            fullManifestSha256=self.value['target']['recipe']['manifest']['sha256'],
            protection='all original scopes equal', effects=False, serviceStop='external owner next',
            scope={'installedPublicUpdate': True, 'waitCancel': True, 'stableSlotSettlement': True,
                   'modelInference': False, 'graphicalUI': False})
        self.save()


def main():
    if len(sys.argv) > 1 and sys.argv[1] == '--retained-public-update':
        parser = argparse.ArgumentParser(description='One retained44-to45 Wait/Cancel journey, then passive final verification')
        parser.add_argument('--retained-public-update', type=Path, required=True)
        parser.add_argument('--resource', type=Path, required=True)
        parser.add_argument('--phase', choices=('journey', 'after-check', 'after-work-observer', 'verify'), required=True)
        parser.add_argument('--terminal', type=Path)
        parser.add_argument('--original-check', type=Path)
        parser.add_argument('--original-work', type=Path)
        args = parser.parse_args()
        if (args.phase == 'verify') != (args.terminal is not None):
            raise ValueError('Only passive final verification consumes the original terminal descriptor')
        if (args.phase == 'after-check') != (args.original_check is not None):
            raise ValueError('Only the bounded after-check continuation consumes that original')
        if (args.phase == 'after-work-observer') != (args.original_work is not None):
            raise ValueError('Only the distinct work-observer tail consumes that original')
        value = json.loads(proof_api().read(args.retained_public_update, secret=True))
        resource = json.loads(proof_api().read(args.resource, secret=True))
        terminal = json.loads(proof_api().read(args.terminal, secret=True)) if args.terminal else None
        original_check = json.loads(proof_api().read(args.original_check, secret=True)) if args.original_check else None
        original_work = json.loads(proof_api().read(args.original_work, secret=True)) if args.original_work else None
        proof = RetainedUpdate(value, resource, terminal=terminal, after_check=original_check, after_work=original_work)
        try:
            proof.verify() if terminal else proof.continue_after_check() if original_check or original_work else proof.run()
        except BaseException as error:
            proof.record.update(status='failed-or-unknown', errorType=type(error).__name__, error=str(error))
            proof.save()
            raise
        return
    if len(sys.argv) > 1 and sys.argv[1] == '--installed-maintenance':
        parser = argparse.ArgumentParser(description='One genuine installed44 preference Reset and external Repair')
        parser.add_argument('--installed-maintenance', type=Path, required=True)
        parser.add_argument('--resource', type=Path, required=True)
        parser.add_argument('--continuation', type=Path)
        args = parser.parse_args()
        value = json.loads(proof_api().read(args.installed_maintenance, secret=True))
        resource = json.loads(proof_api().read(args.resource, secret=True))
        continuation = json.loads(proof_api().read(args.continuation, secret=True)) if args.continuation else None
        proof = InstalledMaintenance(value, resource, continuation)
        try:
            proof.run()
        except BaseException as error:
            proof.record.update(status='failed-or-unknown', errorType=type(error).__name__, error=str(error),
                                cleanup='no effect replay, stop or repair after uncertain outcome; owner inspection required')
            proof.save()
            raise
        return
    if len(sys.argv) > 1 and sys.argv[1] == '--owned-work':
        if len(sys.argv) != 3:
            raise ValueError('One exact owned-work request is required')
        owned_work(json.loads(proof_api().read(Path(sys.argv[2]), secret=True)))
        return
    if len(sys.argv) > 1 and sys.argv[1] == '--installed-public-update':
        parser = argparse.ArgumentParser(description='One genuine public42-to-public43 installed journey')
        parser.add_argument('--installed-public-update', type=Path, required=True)
        parser.add_argument('--resource', type=Path, required=True)
        parser.add_argument('--phase', choices=('install', 'journey', 'after-check'), required=True)
        parser.add_argument('--continuation', type=Path)
        args = parser.parse_args()
        value = json.loads(proof_api().read(args.installed_public_update, secret=True))
        resource = json.loads(proof_api().read(args.resource, secret=True))
        if (args.continuation is not None) != (args.phase == 'after-check'):
            raise ValueError('Only the one after-check phase accepts its original observation')
        continuation = json.loads(proof_api().read(args.continuation, secret=True)) if args.continuation else None
        proof = InstalledJourney(value, resource, args.phase, continuation)
        try:
            getattr(proof, args.phase.replace('-', '_'))()
        except BaseException as error:
            # No automatic stop, cancellation, retry or uninstall follows an
            # uncertain update. Preserve its exact issued actions for inspection.
            proof.record.update(status='failed-or-unknown', errorType=type(error).__name__, error=str(error),
                                cleanup='not attempted after uncertain operation; owner inspection required')
            proof.save()
            raise
        return
    legacy_main()


if __name__ == '__main__':
    main()
