"""Exercise the ordinary receiving-Mac trust helper on a disposable runner.

The synthetic fixture owns both ends of the comparison, never answers an OS
prompt, and removes only its freshly generated root. This proves Security.framework
acceptance when available, not a human comparison or Edge/PWA UI journey.
"""
import argparse
import hashlib
import json
import os
from pathlib import Path
import signal
import socket
import subprocess
import sys
import time


def command(args, **kwargs):
    return subprocess.run([str(arg) for arg in args], capture_output=True, text=True,
                          timeout=30, check=False, **kwargs)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--home', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    if (sys.platform != 'darwin' or os.getuid() == 0
            or os.environ.get('GITHUB_ACTIONS') != 'true'
            or os.environ.get('RUNNER_ENVIRONMENT') != 'github-hosted'):
        raise RuntimeError('Use only a disposable hosted Mac with its own installation')
    temporary = Path(os.environ['RUNNER_TEMP']).resolve(strict=True)
    home, output = args.home.resolve(strict=True), args.output.resolve()
    if (not home.is_relative_to(temporary) or home == temporary
            or not output.is_relative_to(temporary) or output == temporary):
        raise RuntimeError('Keep this trial within the owned runner temporary directory')
    output.mkdir(mode=0o700, exist_ok=False)
    from amplifier_web.consumer_connection import export_connection, digest, validate_connection
    from cryptography import x509
    from cryptography.hazmat.primitives import serialization
    offer = export_connection(home)
    confirmed = digest(offer)
    root, leaf = validate_connection(offer, expected_digest=confirmed)
    fingerprint = hashlib.sha256(root.public_bytes(serialization.Encoding.DER)).hexdigest()
    keychain = Path.home() / 'Library/Keychains/login.keychain-db'
    root_file, leaf_file = output / 'public-root.pem', output / 'public-leaf.pem'
    root_file.write_text(offer['rootCertificate'])
    leaf_file.write_bytes(leaf.public_bytes(serialization.Encoding.PEM))
    offer_file = output / 'public-connection.json'
    offer_file.write_text(json.dumps(offer))

    def present():
        result = command(['/usr/bin/security', 'find-certificate', '-a', '-p', keychain])
        if result.returncode not in (0, 44):  # errSecItemNotFound: an empty fixture keychain.
            raise RuntimeError('The runner user keychain could not be inspected')
        if not result.stdout.strip():
            return False
        return any(hashlib.sha256(cert.public_bytes(serialization.Encoding.DER)).hexdigest() == fingerprint
                   for cert in x509.load_pem_x509_certificates(result.stdout.encode()))

    from urllib.parse import urlsplit
    verify = ['/usr/bin/security', 'verify-cert', '-c', leaf_file, '-p', 'ssl',
              '-s', urlsplit(offer['origin']).hostname]
    if present() or command(verify).returncode == 0:
        raise RuntimeError('This identity was already trusted; it is not an owned fresh trial')
    report = {'ok': False, 'origin': offer['origin'], 'rootSha256': fingerprint,
              'comparison': 'Synthetic fixture controls both ends; no human comparison claim',
              'browserVerified': False, 'osPromptAnswered': False}
    started = time.monotonic()
    try:
        # Listener readiness precedes the asynchronous LAN announcement. Observe
        # the real system resolver with a finite startup allowance; never replace
        # DNS with a fixture hosts entry or bypass the helper's TLS probe.
        hostname = urlsplit(offer['origin']).hostname
        deadline = time.monotonic() + 30
        attempts = 0
        while True:
            attempts += 1
            try:
                addresses = sorted({row[4][0] for row in socket.getaddrinfo(
                    hostname, urlsplit(offer['origin']).port, type=socket.SOCK_STREAM)})
                report['systemResolution'] = {'attempts': attempts, 'addresses': addresses}
                break
            except socket.gaierror as error:
                if time.monotonic() >= deadline:
                    report['systemResolution'] = {'attempts': attempts, 'error': str(error)}
                    from amplifier_web.consumer_discovery import current_addresses
                    snapshot = current_addresses(frozenset({socket.AF_INET, socket.AF_INET6}))
                    report['observedInterfaces'] = {'addresses': snapshot.addresses, 'interfaces': snapshot.interfaces}
                    for name, query in [('host', ['-G', 'v4v6', hostname]),
                                        ('service', ['-L', 'Amplifier-' + offer['installationId'], '_amplifier-web._tcp', 'local'])]:
                        try:
                            native = subprocess.run(['/usr/bin/dns-sd', *query], capture_output=True, text=True, timeout=8)
                            (output / (name + '-dns-sd.txt')).write_text(native.stdout + native.stderr)
                        except subprocess.TimeoutExpired as timeout:
                            (output / (name + '-dns-sd.txt')).write_bytes((timeout.stdout or b'') + (timeout.stderr or b''))
                    raise RuntimeError('The real macOS resolver cannot find the advertised installation') from error
                time.sleep(1)
        # A separate process group lets the fixture settle its own timed-out
        # helper before removing its certificate. No prompt is auto-accepted.
        process = subprocess.Popen([sys.executable, '-B', '-I', '-m',
            'amplifier_web.consumer_connection', '--offer-file', str(offer_file),
            '--confirmed-digest', confirmed], stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, start_new_session=True)
        try:
            stdout, stderr = process.communicate(timeout=90)
        except subprocess.TimeoutExpired:
            os.killpg(process.pid, signal.SIGTERM)
            try:
                process.communicate(timeout=5)
            except subprocess.TimeoutExpired:
                os.killpg(process.pid, signal.SIGKILL)
                process.communicate(timeout=5)
            raise RuntimeError('The native trust prompt did not complete in the disposable runner')
        (output / 'helper.stdout').write_text(stdout)
        (output / 'helper.stderr').write_text(stderr)
        result = json.loads(stdout)
        report['helper'] = result
        if process.returncode or result.get('ok') is not True or result.get('rootSha256') != fingerprint:
            raise RuntimeError('The native trust helper did not verify this receiving-Mac connection')
        if not present() or command(verify).returncode:
            raise RuntimeError('The real macOS SSL policy did not accept the installed root')
        report['ok'] = True
    except Exception as error:
        report.update(errorType=type(error).__name__, error=str(error))
    finally:
        # Apple's security owner accepts the exact SHA256, with -t removing
        # only this certificate's user trust. Never select by display name.
        # https://github.com/apple-oss-distributions/Security/blob/main/SecurityTool/macOS/security.c
        report['ownedTrustRemoved'] = False
        try:
            command(['/usr/bin/security', 'remove-trusted-cert', root_file])
            if present():
                removed = command(['/usr/bin/security', 'delete-certificate', '-Z', fingerprint, '-t', keychain])
                report['deleteExitCode'] = removed.returncode
            report['ownedTrustRemoved'] = not present() and command(verify).returncode != 0
        except Exception as error:
            report['cleanupError'] = str(error)
        report['elapsedSeconds'] = round(time.monotonic() - started, 3)
        (output / 'result.json').write_text(json.dumps(report, indent=2) + '\n')
        print(json.dumps(report, indent=2))
    if not report['ok'] or not report['ownedTrustRemoved']:
        raise SystemExit(1)


if __name__ == '__main__':
    main()
