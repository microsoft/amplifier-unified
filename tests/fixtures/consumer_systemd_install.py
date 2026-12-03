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

    def action(self, step, action, args, *, refused=False):
        identity = self.action_id(step)
        if self.host.command(identity)[0] or step in self.record['actions']:
            raise RuntimeError('The original action already exists; do not replay it')
        self.record['actions'][step] = {'id': identity, 'action': action, 'status': 'issued'}
        self.save()
        receipt = self.host.http('POST', '/api/actions', {'id': identity, 'action': action, 'args': args},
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
        return self.host.http('GET', '/api/state')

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
        state = self.state()
        return {'session': self.host.session(sid), 'draft': state['view'].get('draft'),
                'preferences': state['settings']['updates'], 'tls': proof_api().tls_material(self.host.home),
                'server': proof_api().digest(proof_api().read(self.host.home / 'config/server.yaml')),
                'settings': proof_api().digest(proof_api().read(self.root / 'shared/settings.yaml')),
                'dataIdentity': auth.data_identity(self.host.home),
                'browserIdentity': proof_api().digest(proof_api().read(self.host.home / 'config/auth/session-secret', secret=True))}

    def seed_chats(self):
        import uuid
        chats = {}
        for role in ('work', 'held'):
            wanted = ('5df78934-bd1c-5984-b104-a02c7f798b30' if role == 'work'
                      else str(uuid.uuid5(uuid.NAMESPACE_URL, CASE + '/' + role)))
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
        self.action('draft', 'view.update', {'patch': {'draft': 'Keep this unsent installed-update draft.'}})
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

    def exercise_update(self, provider, chats, before, *, already_checked=False):
        import shlex
        import uuid
        from concurrent.futures import ThreadPoolExecutor
        from amplifier_web import consumer_runtime
        from consumer_wsl_service_update import wait_for_settlement
        held, work = chats['held'], chats['work']
        directory = self.output / ('owned-work-after-check' if already_checked else 'owned-work')
        directory.mkdir(mode=0o700)
        work_value = {'schemaVersion': 1, 'uid': os.getuid(), 'directory': str(directory),
            'nonce': uuid.uuid4().hex, 'seconds': 480,
            'python': str(self.root / 'bootstrap/python/bin/python3.13'),
            'fixtureSha256': self.value['fixtureHashes']['consumer_systemd_install.py']}
        request = directory / 'request.json'
        proof_api().write(request, work_value)
        command = shlex.join([work_value['python'], '-B', '-I', str(Path(__file__).resolve()), '--owned-work', str(request)])
        self.action('work', 'runtime.control', {'sessionId': work, 'operation': 'tool.invoke',
            'args': {'name': 'bash', 'arguments': {'command': command, 'timeout': 600}}})
        self.observe(lambda state: (directory / 'ready.json').exists(), 'ordinary approved foreground work')
        witness = json.loads(proof_api().read(directory / 'ready.json', secret=True))
        require_work(witness, work_value)
        self.record['workWitness'] = witness
        work_before = work_preservation(self.host.session(work))
        self.record['workPreservedBefore'] = work_before
        self.save()
        if not already_checked:
            self.action('check', 'updates.check', {})
        target = self.value['target']
        application = self.observe(lambda state: checked_application(state, target), 'public43 check')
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
        duplicate = self.host.http('POST', '/api/actions', {'id': wait_a, 'action': 'updates.waitForIdle', 'args': selected})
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
        health, final, operation, ack = wait_for_settlement(self.host, stage, self.host.home, self.record)
        if ack is None:
            raise ValueError('The first update restart acknowledgement was not observed')
        self.record.update(firstRestartAck=ack, finalHealth=health, finalUpdates=final, settlement=operation)
        after = self.protected(held)
        if after != before or health['dataIdentity'] != self.record['beforeHealth']['dataIdentity']:
            raise ValueError('The installed update changed protected data or identity')
        self.record['preservedAfter'] = after
        work_after = work_preservation(self.host.session(work))
        if work_after != work_before:
            raise ValueError('The installed update changed the work chat identity or input history')
        self.record['workPreservedAfter'] = work_after
        self.record['afterService'] = service_state()
        if (self.record['afterService'].get('InvocationID') == self.record['beforeService'].get('InvocationID')
                or self.record['afterService'].get('MainPID') == self.record['beforeService'].get('MainPID')):
            raise ValueError('No actual service restart was witnessed')
        consumer_runtime.load_runtime(self.root / 'bootstrap', expected_sha256=target['recipe']['manifest']['sha256'])
        consumer_runtime.load_runtime(Path(self.value['controller']),
            expected_sha256=self.value['baseline']['recipe']['manifest']['sha256'])
        self.record['payloadInventories'] = 'full target and original external42 unchanged'
        provider.require_no_inference()
        self.record['providerRequests'] = provider.requests
        self.action('provider-remove', 'providers.remove', {'id': CASE, 'scope': 'global'})
        self.management_done('provider-remove')
        for role, sid in chats.items():
            self.action('archive-' + role, 'session.archive', {'id': sid})
        self.observe(lambda state: all(self.host.archived(sid) for sid in chats.values()), 'owned chat archive')
        self.effect('stop', lambda: stopped(self.root))
        self.cleanup_registration(retain=already_checked)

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
        result = self.host.http('POST', '/api/actions', {'id': identity, 'action': 'conversation.send',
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


def main():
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
