"""Real guest-to-Windows TCP policy proof on one disposable runner.

The caller owns a newly imported WSL distro. This exercises the exact fixed
product rules against a synthetic listener and never drives UAC or claims
installed-host HTTPS/browser acceptance.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import threading
import uuid

ROOT = Path(__file__).resolve().parents[2]


def qualify(*, output, linux, python, decoded):
    if sys.platform != 'win32' or os.environ.get('GITHUB_ACTIONS') != 'true':
        raise RuntimeError('Only the disposable Windows runner may run this fixture')
    sys.path.insert(0, str(ROOT))
    from amplifier_web import windows_network_permission as network
    from amplifier_web.windows_files import current_process_sid
    from amplifier_web.windows_service import _powershell

    routes = json.loads(decoded(linux(['/sbin/ip', '-j', 'route', 'show', 'default'], 'firewall-guest-route').stdout))
    gateway = routes[0]['gateway']
    if gateway.startswith('127.') or gateway == '::1':
        raise RuntimeError('Inbound policy must be tested through a real guest interface')
    listener = socket.socket()
    listener.bind(('0.0.0.0', 0))
    listener.listen()
    listener.settimeout(.2)
    port = listener.getsockname()[1]
    identity = {'installationId': uuid.uuid4().hex, 'port': port}
    selected = network.plan(identity, current_process_sid())
    wrong = network.plan(identity, 'S-1-5-19')  # Existing LocalService, not this listener's TokenUser.
    marker = uuid.uuid4().hex
    stopped = threading.Event()
    def serve():
        while not stopped.is_set():
            try:
                connection, _ = listener.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            with connection:
                connection.sendall(marker.encode())
    worker = threading.Thread(target=serve, daemon=True)
    worker.start()
    report = {'ok': False, 'gateway': gateway, 'port': port, 'listenerSid': selected['sid'],
              'uacInteractionTested': False, 'installedHostTested': False,
              'physicalLanTested': False, 'tailnetPacketsTested': False, 'cleanup': {}}
    touched = []
    block = selected['rules'][0]['name'] + '-packet-deny'
    block_created = False
    def operation(value, verb):
        result = subprocess.run([_powershell(), *network.command(value, verb)], capture_output=True,
                                text=True, encoding='utf-8', errors='replace', timeout=60)
        if result.returncode:
            raise RuntimeError(result.stderr[-3000:])
    def powershell(code):
        return subprocess.run([_powershell(), '-NoProfile', '-NonInteractive', '-Command',
                               "$ErrorActionPreference='Stop'; " + code], check=True,
                              capture_output=True, timeout=60)
    def reachable(label):
        code = f'''import json,socket
try:
 with socket.create_connection(({gateway!r},{port}),timeout=3) as stream:
  reached=stream.recv(128).decode()=={marker!r}
except OSError:
 reached=False
print(json.dumps({{"reachable":reached}}))
'''
        value = json.loads(decoded(python(code, 'firewall-' + label).stdout))
        report[label] = value
        return value['reachable']
    try:
        assert not network._readback(selected)['rules'], 'A random rule identity already exists'
        assert not reachable('before-permission'), 'Existing policy already admits this listener'
        touched.append(wrong)
        operation(wrong, 'add')
        assert network.verified(wrong, network._readback(wrong))
        assert not reachable('nonmatching-user'), 'A rule for another SID admitted this listener'
        operation(wrong, 'remove')
        touched.clear()
        touched.append(selected)
        operation(selected, 'add')
        report['readback'] = network._readback(selected)
        assert network.verified(selected, report['readback'])
        assert reachable('matching-user'), 'The scoped owner rule did not admit guest traffic'
        operation(selected, 'add')
        assert reachable('repeat-permission')
        powershell("New-NetFirewallRule -Name '" + block + "' -DisplayName 'Amplifier packet fixture deny' "
                   "-Direction Inbound -Action Block -Protocol TCP -LocalPort " + str(port) + " | Out-Null")
        block_created = True
        assert not reachable('explicit-block'), 'The allow rule overrode an explicit block'
        powershell("Get-NetFirewallRule -Name '" + block + "' | Remove-NetFirewallRule")
        block_created = False
        assert reachable('block-removed')
        operation(selected, 'remove')
        assert not reachable('permission-removed')
        report['ok'] = True
    except Exception as error:
        report['error'] = type(error).__name__ + ': ' + str(error)[-3000:]
    finally:
        try:
            if block_created:
                powershell("Get-NetFirewallRule -Name '" + block + "' | Remove-NetFirewallRule")
            for value in touched:
                operation(value, 'remove')
            report['cleanup']['rulesRemoved'] = not network._readback(selected)['rules']
        except Exception as error:
            report['ok'] = False
            report['cleanup']['error'] = type(error).__name__ + ': ' + str(error)[-1500:]
        stopped.set(); listener.close(); worker.join(timeout=5)
        report['cleanup']['listenerStopped'] = not worker.is_alive()
        (Path(output) / 'network-packets.json').write_text(json.dumps(report, indent=2) + '\n')
    assert report['ok'] and all(report['cleanup'].values()), report.get('error', report)
    return report
