"""Select original native producer artifacts for the existing release publisher.

This is a read-only GitHub artifact consumer, not a producer, signer or publisher.
The selected release still runs its ordinary package and runtime qualification.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import plistlib
import re
import shutil
import stat
import subprocess
import sys
import tomllib
import zipfile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))
from amplifier_web.consumer_bundles import _object

UNIFIED = 'microsoft/amplifier-unified'
MAC = 'microsoft/amplifier-client-macos'
SHA = re.compile(r'[a-f0-9]{64}')
SOURCE = re.compile(r'[a-f0-9]{40}')
MAX_JSON = 1024 * 1024
MAX_ARTIFACT = 16 * 1024**3
# Archive builders can target additional architectures before a native setup
# adapter exists. Only these targets have the complete delivery handoff below.
DELIVERY_TARGETS = frozenset({'linux-x86_64', 'linux-aarch64', 'darwin-x86_64',
                              'darwin-aarch64', 'windows-x86_64'})


def load(path):
    path = Path(path)
    if path.is_symlink() or not path.is_file() or path.stat().st_size > MAX_JSON:
        raise ValueError('Expected a bounded original producer receipt')
    return json.loads(path.read_bytes(), object_pairs_hook=_object)


def sha(path):
    path = Path(path)
    if path.is_symlink() or not path.is_file():
        raise ValueError('Expected an original regular artifact file')
    with path.open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def required_targets(root):
    policy = tomllib.loads((Path(root) / 'pyproject.toml').read_text()).get('tool', {}).get('amplifier', {}).get('release', {})
    enabled, targets = policy.get('native_delivery', False), policy.get('native_targets', [])
    if type(enabled) is not bool or not isinstance(targets, list):
        raise ValueError('Invalid native delivery declaration in pyproject.toml')
    if not enabled:
        if targets:
            raise ValueError('Declared native targets require native_delivery = true')
        return set()
    if not targets or any(not isinstance(t, str) or t not in DELIVERY_TARGETS for t in targets) or len(set(targets)) != len(targets):
        raise ValueError('Declare the unique required native release targets')
    return set(targets)


def run_selection(value):
    if (not isinstance(value, dict) or not isinstance(value.get('runId'), str)
            or not re.fullmatch(r'[1-9][0-9]*', value['runId'])
            or not isinstance(value.get('source'), str) or not SOURCE.fullmatch(value['source'])
            or type(value.get('attempt', 1)) is not int or value.get('attempt', 1) < 1):
        raise ValueError('Select an exact producer source, numeric runId and attempt')
    return value


def selection(text, *, root, version, source):
    required = required_targets(root)
    if not text:
        if required:
            raise ValueError('Native delivery is required for this source. Finish its native producers, then dispatch release.yml with consumer_selection naming their original successful runs.')
        return None
    if len(text.encode()) > 64 * 1024:
        raise ValueError('Native producer selection exceeds its size bound')
    value = json.loads(text, object_pairs_hook=_object)
    if (not isinstance(value, dict) or value.get('schemaVersion') != 1
            or value.get('source') != source or value.get('version') != version):
        raise ValueError('Native producer selection differs from this release')
    app = run_selection(value.get('application'))
    if app['source'] != source:
        raise ValueError('The original application build must use this release source')
    rows = value.get('hosts')
    if not isinstance(rows, list) or not 1 <= len(rows) <= len(DELIVERY_TARGETS):
        raise ValueError('Select a bounded nonempty set of native targets')
    seen = set()
    for row in rows:
        if not isinstance(row, dict) or row.get('target') not in DELIVERY_TARGETS or row['target'] in seen:
            raise ValueError('Native targets must be supported and unique')
        seen.add(row['target'])
        if run_selection(row.get('host'))['source'] != source:
            raise ValueError('Every native host must use this release source')
        if row['target'].startswith('darwin-'):
            run_selection(row.get('signedHost'))
            run_selection(row.get('setup'))
        elif 'signedHost' in row or 'setup' in row:
            raise ValueError('Only the Mac signing owner produces separate signed host/setup runs')
    if not required.issubset(seen):
        raise ValueError('Native selection is missing required release targets: ' + ', '.join(sorted(required - seen)))
    return value


def validate_run(run, chosen, *, repository, workflows):
    if (str(run.get('id')) != chosen['runId'] or run.get('head_sha') != chosen['source']
            or run.get('run_attempt') != chosen.get('attempt', 1)
            or run.get('repository', {}).get('full_name') != repository
            or run.get('head_repository', {}).get('full_name') != repository
            or run.get('path') not in {'.github/workflows/' + name for name in workflows}
            or run.get('status') != 'completed' or run.get('conclusion') != 'success'):
        raise ValueError('The selected original producer workflow/source/attempt has not succeeded')


def extract_artifact(archive, destination):
    """GitHub artifacts are transport ZIPs; never execute or follow their paths."""
    destination.mkdir()
    with zipfile.ZipFile(archive) as zipped:
        rows, seen, size = zipped.infolist(), set(), 0
        if len(rows) > 100000:
            raise ValueError('Producer artifact has too many entries')
        for row in rows:
            name = row.filename.rstrip('/')
            path = PurePosixPath(name)
            size += row.file_size
            mode = row.external_attr >> 16
            if (not name or '\\' in name or path.is_absolute() or '..' in path.parts
                    or path.as_posix() != name or name in seen or size > MAX_ARTIFACT
                    or stat.S_ISLNK(mode) or stat.S_IFMT(mode) not in {0, stat.S_IFREG, stat.S_IFDIR}):
                raise ValueError('Unsafe or oversized producer artifact entry')
            seen.add(name)
            target = destination.joinpath(*path.parts)
            if row.is_dir():
                target.mkdir(parents=True, exist_ok=True)
            else:
                target.parent.mkdir(parents=True, exist_ok=True)
                with zipped.open(row) as incoming, target.open('xb') as outgoing:
                    shutil.copyfileobj(incoming, outgoing)


class Github:
    def json(self, endpoint):
        return json.loads(subprocess.check_output(['gh', 'api', endpoint], text=True))

    def artifact(self, repository, chosen, *, workflows, name, destination):
        base = f'repos/{repository}/actions'
        run = self.json(f'{base}/runs/{chosen["runId"]}')
        validate_run(run, chosen, repository=repository, workflows=workflows)
        listing = self.json(f'{base}/runs/{chosen["runId"]}/artifacts?per_page=100')
        items = listing.get('artifacts', [])
        if listing.get('total_count') != len(items):
            raise ValueError('Complete original artifact evidence was not returned')
        selected = [item for item in items if item.get('name') == name and item.get('expired') is False]
        if len(selected) != 1 or not 0 < selected[0].get('size_in_bytes', 0) <= MAX_ARTIFACT:
            raise ValueError('The original named producer artifact is missing, expired or ambiguous')
        item = selected[0]
        archive = destination.with_suffix('.transport.zip')
        with archive.open('xb') as outgoing:
            subprocess.run(['gh', 'api', f'{base}/artifacts/{item["id"]}/zip'], stdout=outgoing, check=True)
        digest = sha(archive)
        if archive.stat().st_size > MAX_ARTIFACT or item.get('digest') not in {None, 'sha256:' + digest}:
            raise ValueError('Original artifact download differs from GitHub metadata')
        extract_artifact(archive, destination)
        return {'repository': repository, 'source': chosen['source'], 'runId': chosen['runId'],
                'attempt': chosen.get('attempt', 1), 'workflow': run['path'],
                'artifact': name, 'artifactId': item['id'], 'transportSha256': digest}


def application(value, *, dist, work, github):
    original = work / 'application'
    proof = github.artifact(UNIFIED, value['application'], workflows=['consumer-host-candidates.yml', 'release.yml'],
                            name='release-distributions', destination=original)
    version = value['version']
    names = [f'amplifier_unified-{version}-py3-none-any.whl', f'amplifier_unified-{version}.tar.gz', 'SHA256SUMS']
    if sorted(p.name for p in original.iterdir()) != sorted(names):
        raise ValueError('Expected only the original application wheel, sdist and checksums')
    sums = (original / 'SHA256SUMS').read_text().splitlines()
    if sorted(sums) != sorted(f'{sha(original / name)}  {name}' for name in names[:2]):
        raise ValueError('Original application distribution checksums changed')
    dist.mkdir(exist_ok=True)
    if list(dist.iterdir()):
        raise ValueError('Original application distributions require an empty destination')
    for name in names:
        shutil.copyfile(original / name, dist / name)
    proof['distributions'] = {name: sha(dist / name) for name in names}
    return proof


def copy_asset(source, destination, *, target, kind, assets):
    digest = sha(source)
    with Path(source).open('rb') as incoming, destination.open('xb') as outgoing:
        shutil.copyfileobj(incoming, outgoing)
    assets.append({'name': destination.name, 'sha256': digest, 'target': target, 'kind': kind})


def check_mac_setup(receipt, *, producer, signed_producer, signed_receipt, host):
    target = host['target']
    native, selected, signing = receipt.get('native', {}), receipt.get('host', {}), receipt.get('signing', {})
    expected_host = {'target': target, 'version': host['version'], 'source': host['source'],
                     'archive_sha256': host['sha256'], 'manifest_sha256': host['manifestSha256']}
    if (receipt.get('schema_version') != 1 or receipt.get('product') != 'amplifier-host-installer'
            or receipt.get('target') != target or any(selected.get(k) != v for k, v in expected_host.items())
            or receipt.get('producer') != {'repository': MAC, 'revision': producer['source'], 'run_id': producer['runId']}
            or native.get('repository') != MAC or native.get('source') != producer['source']
            or native.get('bundleIdentifier') != 'com.microsoft.amplifier.host-setup'
            or receipt.get('hostRun') != signed_producer['runId']
            or receipt.get('hostReceiptSha256') != sha(signed_receipt)
            or signing.get('kind') != 'DeveloperID' or signing.get('notarized') is not True
            or signing.get('diskImageNotarized') is not True):
        raise ValueError('Mac setup is unsigned or differs from its exact signed host/producer')
    base = f"amplifier-unified-setup-{host['version']}-{target}"
    expected = {base + '.zip', base + '.dmg'}
    if set(receipt.get('assets', {})) != expected or any(not SHA.fullmatch(str(v)) for v in receipt['assets'].values()):
        raise ValueError('Mac setup must retain both final signed containers')


def check_setup_zip(archive, receipt):
    with zipfile.ZipFile(archive) as package:
        prefix = 'Amplifier Host Setup.app/Contents/'
        names = package.namelist()
        for name in ('Info.plist', 'Resources/Host/host.zip', 'Resources/Host/host.manifest.json'):
            if names.count(prefix + name) != 1:
                raise ValueError('Mac setup must contain one original host and native identity')
        if package.getinfo(prefix + 'Info.plist').file_size > MAX_JSON:
            raise ValueError('Mac setup identity exceeds its bound')
        info = plistlib.loads(package.read(prefix + 'Info.plist'))
        native = receipt['native']
        if (info.get('CFBundleIdentifier') != 'com.microsoft.amplifier.host-setup'
                or info.get('CFBundleExecutable') != 'AmplifierHostSetup'
                or info.get('CFBundleShortVersionString') != native.get('version')
                or info.get('CFBundleVersion') != native.get('build')):
            raise ValueError('Mac setup native identity changed')
        for name, key in (('host.zip', 'archive_sha256'), ('host.manifest.json', 'manifest_sha256')):
            with package.open(prefix + 'Resources/Host/' + name) as stream:
                if hashlib.file_digest(stream, 'sha256').hexdigest() != receipt['host'][key]:
                    raise ValueError('Mac setup changed the original embedded host')


def mac_assets(folder, signed, host, producer, signed_producer, dist, assets):
    prefix = f"amplifier-unified-{host['version']}-{host['target']}"
    signed_receipt = signed / 'SIGNED-HOST-INFO.json'
    check_mac_setup(load(folder / 'HOST-SETUP-CANDIDATE.json'), producer=producer,
                    signed_producer=signed_producer, signed_receipt=signed_receipt, host=host)
    receipt = load(folder / 'HOST-SETUP-CANDIDATE.json')
    for name, digest in receipt['assets'].items():
        if sha(folder / name) != digest:
            raise ValueError('Final signed Mac setup bytes changed')
        if name.endswith('.zip'):
            check_setup_zip(folder / name, receipt)
        copy_asset(folder / name, dist / name, target=host['target'], kind='mac-setup', assets=assets)
    copy_asset(signed_receipt, dist / (prefix + '.signing.json'), target=host['target'], kind='mac-host-receipt', assets=assets)
    copy_asset(folder / 'HOST-SETUP-CANDIDATE.json', dist / (prefix + '.setup.json'), target=host['target'], kind='mac-setup-receipt', assets=assets)
    host_notary = load(signed / 'NOTARY-HOST.json')
    signing = load(signed_receipt)['signing']
    if (host_notary.get('status') != 'Accepted' or host_notary.get('archiveUnchanged') is not True
            or host_notary.get('request_id') != signing.get('notary_request_id')
            or host_notary.get('archive_sha256') != host['sha256']):
        raise ValueError('Missing original accepted host notarization receipt')
    copy_asset(signed / 'NOTARY-HOST.json', dist / (prefix + '.notary.json'), target=host['target'], kind='mac-host-notary', assets=assets)
    notaries = [p for p in (folder / 'notary').glob('*.json') if p.is_file()]
    accepted = {}
    for path in notaries:
        row = load(path)
        if row.get('archive_name') in receipt['assets'] and row.get('status') == 'Accepted' and row.get('exit_code') == 0:
            if row['archive_name'] in accepted:
                raise ValueError('Ambiguous Mac setup notary receipt')
            accepted[row['archive_name']] = path
    if set(accepted) != set(receipt['assets']):
        raise ValueError('Both Mac setup containers require original accepted notary receipts')
    for name, path in accepted.items():
        # Apple submission hashes precede stapling. Preserve them unchanged;
        # the producer separately binds the final stapled container hashes.
        copy_asset(path, dist / (name + '.notary.json'), target=host['target'], kind='mac-setup-notary', assets=assets)


def verify_delivery(dist, receipt, *, root):
    """Recheck the same handoff before publication; no additional ledger."""
    rows = receipt['hosts']
    if (not rows or any(row.get('target') not in DELIVERY_TARGETS for row in rows)
            or len({row['target'] for row in rows}) != len(rows)):
        raise ValueError('Native delivery targets must have a supported complete installer')
    required = required_targets(root)
    if not required.issubset({r['target'] for r in rows}):
        raise ValueError('The release is missing required complete native targets')
    delivery = receipt.get('nativeDelivery')
    if not isinstance(delivery, dict) or delivery.get('schemaVersion') != 1:
        raise ValueError('Native release requires its original producer handoff')
    app = delivery.get('application', {})
    wheel = f"amplifier_unified-{receipt['version']}-py3-none-any.whl"
    sdist = f"amplifier_unified-{receipt['version']}.tar.gz"
    if (app.get('repository') != UNIFIED or app.get('source') != receipt['source']
            or app.get('artifact') != 'release-distributions'
            or app.get('distributions', {}).get(wheel) != receipt['applicationWheelSha256']
            or any(app.get('distributions', {}).get(name) != sha(dist / name) for name in (wheel, sdist))):
        raise ValueError('Native delivery lost its original application artifact binding')
    producers = delivery.get('producers', [])
    if len(producers) != len(rows) or {p.get('target') for p in producers} != {r['target'] for r in rows}:
        raise ValueError('Native producer evidence differs from the selected targets')
    expected = {}
    for host in rows:
        target = host['target']
        prefix = f"amplifier-unified-{receipt['version']}-{target}"
        if target.startswith('linux-'):
            expected[prefix + '.run'] = (target, 'linux-setup')
            expected[prefix + '.run.json'] = (target, 'linux-setup-receipt')
        elif target.startswith('darwin-'):
            for suffix, kind in (('.signing.json', 'mac-host-receipt'), ('.setup.json', 'mac-setup-receipt'),
                                 ('.notary.json', 'mac-host-notary')):
                expected[prefix + suffix] = (target, kind)
            setup = f"amplifier-unified-setup-{receipt['version']}-{target}"
            for suffix in ('.zip', '.dmg'):
                expected[setup + suffix] = (target, 'mac-setup')
                expected[setup + suffix + '.notary.json'] = (target, 'mac-setup-notary')
    files, seen = [], set()
    for asset in delivery.get('assets', []):
        name = asset.get('name', '')
        if (name not in expected or name in seen
                or (asset.get('target'), asset.get('kind')) != expected[name]
                or sha(dist / name) != asset.get('sha256')):
            raise ValueError('Native setup artifact changed after handoff')
        seen.add(name); files.append(dist / name)
    if seen != set(expected):
        raise ValueError('Native delivery requires its original installer and signing receipt set')
    for host in rows:
        if host['target'].startswith('linux-'):
            name = f"amplifier-unified-{receipt['version']}-{host['target']}.run"
            if not {name, name + '.json'}.issubset(seen):
                raise ValueError('Linux native delivery requires its original installer and receipt')
            installer = load(dist / (name + '.json'))
            if (installer.get('sha256') != sha(dist / name)
                    or installer.get('revision') != receipt['source'] or installer.get('version') != receipt['version']
                    or installer.get('target') != host['target'] or installer.get('hostArchiveUnchanged') is not True
                    or installer.get('delivery', {}).get('sha256') != host['sha256']
                    or installer.get('delivery', {}).get('manifestSha256') != host['manifestSha256']):
                raise ValueError('Linux installer receipt differs from the original host')
        if not host['target'].startswith('darwin-'):
            continue
        prefix = f"amplifier-unified-{receipt['version']}-{host['target']}"
        proof = next(p for p in producers if p['target'] == host['target'])
        setup = load(dist / (prefix + '.setup.json'))
        check_mac_setup(setup, producer=proof['setup'], signed_producer=proof['signedHost'],
                        signed_receipt=dist / (prefix + '.signing.json'),
                        host={**host, 'version': receipt['version'], 'source': receipt['source']})
        expected = {*setup['assets'], prefix + '.setup.json', prefix + '.signing.json', prefix + '.notary.json',
                    *(name + '.notary.json' for name in setup['assets'])}
        if not expected.issubset(seen) or any(sha(dist / name) != digest for name, digest in setup['assets'].items()):
            raise ValueError('Mac final signing evidence is incomplete')
        check_setup_zip(next(dist / name for name in setup['assets'] if name.endswith('.zip')), setup)
        notary = load(dist / (prefix + '.notary.json'))
        signing = load(dist / (prefix + '.signing.json'))['signing']
        if (notary.get('status') != 'Accepted' or notary.get('archiveUnchanged') is not True
                or notary.get('request_id') != signing.get('notary_request_id')
                or notary.get('archive_sha256') != host['sha256']):
            raise ValueError('The original host notary receipt changed')
        for name in setup['assets']:
            notary = load(dist / (name + '.notary.json'))
            if notary.get('archive_name') != name or notary.get('status') != 'Accepted' or notary.get('exit_code') != 0:
                raise ValueError('The original setup notary receipt changed')
    return files


def require_delivery(root, dist):
    if required_targets(root):
        path = Path(dist) / 'complete-hosts.json'
        if not path.is_file():
            raise ValueError('Native delivery is required; select successful original producers before publishing this version')
        verify_delivery(Path(dist), load(path), root=root)


def qualify_windows(report, *, root, work, qualification):
    """Keep the existing source comparison for the original packaged graph."""
    if qualification is None:
        raise ValueError('Complete Windows delivery needs this release\'s host/runtime qualification')
    from release_qualification import verify_consumer
    value = load(report)
    if value.get('kind') != 'windows-consumer-packaged':
        raise ValueError('Select the original complete Windows qualification report')
    plan = work / 'windows-qualification-plan.json'
    plan.write_text(json.dumps({'graph': value['qualification']['componentGraph']}))
    verify_consumer(root, qualification['evidence'], qualification['candidate'], plan, qualification['receipts'])


def assemble(value, *, root, dist, work, github, application_proof, qualification=None):
    from consumer_desktop_inputs import selected_signed_host
    from consumer_release_assets import assemble as assemble_hosts
    from scan_windows_consumer import REPORT as WINDOWS_SCAN_REPORT
    import windows_consumer_release

    version, source = value['version'], value['source']
    if (application_proof.get('repository') != UNIFIED
            or any(application_proof.get(key) != value['application'].get(key, 1 if key == 'attempt' else None)
                   for key in ('runId', 'source', 'attempt'))
            or application_proof.get('artifact') != 'release-distributions'
            or application_proof.get('distributions') != {p.name: sha(p) for p in dist.iterdir()}):
        raise ValueError('Original application handoff differs from this qualified distribution set')
    staged = work / 'dist'; staged.mkdir()
    for path in dist.iterdir():
        shutil.copyfile(path, staged / path.name)
    original_names = {p.name for p in dist.iterdir()}
    hosts, producers, extras, private_inputs = [], [], [], []
    for row in value['hosts']:
        target = row['target']; folder = work / target
        proof = {'target': target, 'host': github.artifact(UNIFIED, row['host'],
            workflows=['consumer-host-candidates.yml'], name='consumer-host-' + target, destination=folder)}
        if target.startswith('darwin-'):
            signed = work / (target + '-signed')
            proof['signedHost'] = github.artifact(MAC, row['signedHost'], workflows=['signed-host-candidate.yml'],
                name='amplifier-unified-signed-host-' + target, destination=signed)
            host = selected_signed_host(signed, target=target, source=source, producer_source=row['signedHost']['source'],
                producer_run=row['signedHost']['runId'], original_run=row['host']['runId'])
            setup = work / (target + '-setup')
            proof['setup'] = github.artifact(MAC, row['setup'], workflows=['full-candidate.yml'],
                name='amplifier-unified-host-setup-' + target, destination=setup)
            mac_assets(setup, signed, {**host, 'source': source}, proof['setup'], proof['signedHost'], staged, extras)
        else:
            # Linux has the same canonical producer receipt, although it has no
            # desktop client composition route in consumer_desktop_inputs.
            host = load(folder / 'candidate.json')
            if host.get('target') != target or host.get('revision') != source or host.get('version') != version:
                raise ValueError('Native candidate differs from the selected release')
            host['archive'] = str(folder / 'archive' / f'amplifier-unified-{version}-{target}.zip')
            if target == 'windows-x86_64':
                setup = folder / 'windows-setup'
                paths = windows_consumer_release.verify_packaged(setup, host['archive'], source, version,
                    archive_sha256=host['sha256'], manifest_sha256=host['manifestSha256'])
                qualify_windows(setup / 'windows-consumer-release.json', root=root, work=work, qualification=qualification)
                for path in [*paths, setup / 'amplifier-unified.exe']:
                    shutil.copyfile(path, staged / path.name)
                # Retain original compiler inputs and the exact-artifact scan
                # for the final publisher's selected-source recheck. Neither
                # is a public release asset or a request to rerun a scan.
                for name in (windows_consumer_release.COMMAND_SOURCE, WINDOWS_SCAN_REPORT):
                    destination = staged / name
                    if destination.parent != staged:
                        destination.parent.mkdir()
                    shutil.copyfile(setup / name, destination)
                    private_inputs.append(destination)
            elif target.startswith('linux-'):
                setup = folder / 'linux-setup'; installer = load(setup / 'linux-installer.json')
                name = f'amplifier-unified-{version}-{target}.run'
                if (installer.get('kind') != 'linux-user-installer' or installer.get('target') != target
                        or installer.get('version') != version or installer.get('revision') != source
                        or installer.get('hostArchiveUnchanged') is not True or installer.get('installer') != name
                        or installer.get('delivery', {}).get('sha256') != host['sha256']
                        or installer.get('delivery', {}).get('manifestSha256') != host['manifestSha256']
                        or sha(setup / name) != installer.get('sha256')):
                    raise ValueError('Linux installer differs from its original complete host')
                copy_asset(setup / name, staged / name, target=target, kind='linux-setup', assets=extras)
                copy_asset(setup / 'linux-installer.json', staged / (name + '.json'), target=target, kind='linux-setup-receipt', assets=extras)
        if host.get('version') != version:
            raise ValueError('Native host version differs from this release')
        hosts.append({k: host[k] for k in ('target', 'archive', 'sha256', 'manifestSha256')})
        producers.append(proof)
    chosen = work / 'hosts.json'
    chosen.write_text(json.dumps({'schemaVersion': 1, 'source': source, 'version': version, 'hosts': hosts}))
    receipt = assemble_hosts(chosen, staged, version=version, revision=source)
    receipt['nativeDelivery'] = {'schemaVersion': 1, 'application': application_proof, 'producers': producers, 'assets': extras}
    verify_delivery(staged, receipt, root=root)
    (staged / 'complete-hosts.json').write_text(json.dumps(receipt, indent=2) + '\n')
    created, created_directories = [], []
    try:
        paths = [p for p in staged.iterdir() if p.is_file() and p.name not in original_names
                 and p.name != 'complete-hosts.json' and p not in private_inputs]
        for path in [*paths, *private_inputs, staged / 'complete-hosts.json']:
            destination = dist / path.relative_to(staged)
            if destination.parent != dist:
                destination.parent.mkdir()
                created_directories.append(destination.parent)
            with path.open('rb') as incoming, destination.open('xb') as outgoing:
                created.append(destination)
                shutil.copyfileobj(incoming, outgoing)
    except BaseException:
        for path in reversed(created):
            path.unlink()
        for path in reversed(created_directories):
            path.rmdir()
        raise
    return receipt


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('operation', choices=['application', 'assets'])
    parser.add_argument('--root', type=Path, default=Path.cwd())
    parser.add_argument('--dist', type=Path, default=Path('dist'))
    parser.add_argument('--version', required=True)
    parser.add_argument('--source', required=True)
    parser.add_argument('--work', type=Path, required=True)
    parser.add_argument('--application-proof', type=Path)
    parser.add_argument('--evidence', type=Path)
    parser.add_argument('--candidate')
    parser.add_argument('--receipts', type=Path)
    args = parser.parse_args()
    selected = selection(os.environ.get('CONSUMER_SELECTION', ''), root=args.root, version=args.version, source=args.source)
    if os.environ.get('GITHUB_OUTPUT'):
        with open(os.environ['GITHUB_OUTPUT'], 'a') as output:
            output.write('enabled=' + str(selected is not None).lower() + '\n')
            output.write('windows_complete=' + str(bool(selected and any(r['target'] == 'windows-x86_64' for r in selected['hosts']))).lower() + '\n')
    if selected is None:
        return
    args.work.mkdir(parents=True, exist_ok=False)
    github = Github()
    if args.operation == 'application':
        result = application(selected, dist=args.dist, work=args.work, github=github)
    else:
        if args.application_proof is None:
            raise ValueError('Reuse the verified original application handoff from preparation')
        result = assemble(selected, root=args.root, dist=args.dist, work=args.work, github=github,
                          application_proof=load(args.application_proof),
                          qualification=({'evidence': args.evidence, 'candidate': args.candidate, 'receipts': args.receipts}
                                         if args.evidence and args.candidate and args.receipts else None))
    (args.work / 'handoff.json').write_text(json.dumps(result, indent=2) + '\n')


if __name__ == '__main__':
    main()
