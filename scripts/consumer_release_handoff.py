"""Select original native producer artifacts for the existing release publisher.

This is a read-only GitHub artifact consumer, not a producer, signer or publisher.
The selected release still runs its ordinary package and runtime qualification.
"""
from __future__ import annotations

import argparse
import base64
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
import tarfile
import tempfile
import tomllib
import zipfile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))
from amplifier_web.consumer_bundles import MAX_MANIFEST_BYTES, _object

UNIFIED = 'microsoft/amplifier-unified'
MAC = 'microsoft/amplifier-client-macos'
SHA = re.compile(r'[a-f0-9]{64}')
SOURCE = re.compile(r'[a-f0-9]{40}')
MAX_JSON = 1024 * 1024
MAX_ARTIFACT = 16 * 1024**3
# Runtime updates and optional original installers share the existing publisher.
DELIVERY_TARGETS = frozenset({'darwin-aarch64', 'darwin-x86_64', 'windows-x86_64', 'windows-aarch64', 'linux-aarch64', 'linux-x86_64'})
HOST_FILES = ('resolution.json', 'qualified-overrides.txt', 'development.lock')
WINDOWS_SOURCES = ('install.ps1', 'windows_bootstrap_native.cs', 'windows_consumer_command.cs',
                   'windows_bootstrap_capsule.py', 'windows_private_git.py', 'windows_bootstrap_native.py',
                   'windows_consumer_release.py', 'scan_windows_consumer.py')
WINDOWS_SOURCE_DIR = '.windows-producer-scripts'
NATIVE_QUALIFICATION_DIR = '.native-qualification'
MAC_SETUP_WORKFLOWS = ('host-setup-candidate.yml', 'full-candidate.yml')
WINDOWS_SETUP_WORKFLOW = 'consumer-windows-setup.yml'
WINDOWS_SETUP_ARTIFACT = 'consumer-windows-setup'
WINDOWS_SETUP_RECEIPT = 'windows-setup-candidate.json'


def frozen_artifact(target, selected=None):
    """New Windows producers split coverage; old originals require explicit selection."""
    expected = 'consumer-frozen-sources-windows' if target.startswith('windows-') else 'consumer-frozen-sources'
    if selected is None:
        return expected
    if not isinstance(selected, str) or selected not in {expected, 'consumer-frozen-sources'}:
        raise ValueError('Frozen artifact does not belong to this native target')
    return selected


def check_configuration(collection, native, *, required=False, folders=()):
    """Preserve exact captured coverage independently of the artifact's name."""
    declared = collection.get('configurationSha256')
    if (declared != native.get('configurationSha256')
            or (declared is not None and not SHA.fullmatch(str(declared)))
            or (required and declared is None)):
        raise ValueError('Native and frozen configuration identities differ')
    for folder in folders:
        path = folder / 'runtime-configuration.json'
        if declared is None:
            if path.exists() or path.is_symlink():
                raise ValueError('Unexpected unbound native configuration')
        else:
            from collect_consumer_inputs import read_configuration
            read_configuration(path, expected_sha256=declared)


def windows_names(version):
    return (f'AmplifierUnifiedSetup-{version}-windows-x64.exe', 'AmplifierUnifiedSetup-windows-x64.exe',
            'windows-consumer-plan.json', 'windows-consumer-release.json', 'WINDOWS_SHA256SUMS')


def windows_setup_files(version):
    """The corrected Setup's own bytes; the original host remains separate."""
    from windows_consumer_release import COMMAND_SOURCE
    from scan_windows_consumer import REPORT
    return (*windows_names(version), 'amplifier-unified.exe', COMMAND_SOURCE, REPORT)


def verify_windows_setup_receipt(path, directory, *, setup, original_host, host, source, version):
    value = load(path)
    producer = {key: setup[key] for key in ('repository', 'source', 'runId', 'attempt')}
    if (value.get('schemaVersion') != 1 or value.get('kind') != 'windows-setup-candidate'
            or value.get('target') != 'windows-x86_64'
            or value.get('source') != source or value.get('version') != version
            or value.get('producer') != producer or value.get('originalHost') != original_host
            or value.get('archiveUnchanged') is not True
            or value.get('archive') != {'name': Path(host['archive']).name, 'sha256': host['sha256'],
                                       'manifestSha256': host['manifestSha256']}
            or value.get('setupFiles') != {name: sha(directory / name) for name in windows_setup_files(version)}):
        raise ValueError('Windows Setup differs from its separate producer or original host')
    return value


def verify_windows_compiler_receipt(folder, chosen, selected):
    """Bind retained compiler bytes to the selected producer's Git objects."""
    original = folder / 'producer-scripts'
    retained = load(folder / 'producer-scripts.json')
    rows = retained.get('files', [])
    if (selected.get('repository') != UNIFIED or selected.get('source') != chosen['source']
            or set(selected.get('files', {})) != set(WINDOWS_SOURCES)
            or retained.get('schema') != 1 or retained.get('source') != chosen['source']
            or retained.get('directory') != 'producer-scripts' or not isinstance(rows, list)
            or len(rows) != len(WINDOWS_SOURCES)
            or {item.get('file') for item in rows} != set(WINDOWS_SOURCES)):
        raise ValueError('Artifact compiler receipt differs from the selected producer')
    for name in WINDOWS_SOURCES:
        item = next(item for item in rows if item['file'] == name)
        bound = selected['files'][name]
        if (item.get('path') != 'scripts/' + name or item.get('gitBlob') != bound['gitSha']
                or item.get('sha256') != bound['sha256'] or item.get('bytes') != (original / name).stat().st_size
                or sha(original / name) != bound['sha256']):
            raise ValueError('Artifact compiler sources differ from the selected producer')


def mac_setup_names(version, target):
    stem = f'amplifier-unified-setup-{version}-{target}'
    return {'archive': stem + '.zip', 'diskImage': stem + '.dmg', 'receipt': stem + '.json',
            'archiveNotary': stem + '.zip.notary.json', 'diskImageNotary': stem + '.dmg.notary.json'}


def linux_setup_names(version, target):
    stem = f'amplifier-unified-{version}-{target}'
    return {'installer': stem + '.run', 'receipt': stem + '.installer.json'}


def verify_linux_setup(paths, *, host, manifest, source, version, target):
    """Bind the original installer to its sealed archive without running it."""
    from package_consumer_linux import header
    names = linux_setup_names(version, target)
    value = load(paths['receipt'])
    delivery = {'target': target,
        'url': f'https://github.com/{UNIFIED}/releases/download/v{version}/amplifier-unified-{version}-{target}.zip',
        'sha256': host['sha256'], 'manifestSha256': host['manifestSha256']}
    selected = {'schemaVersion': 1, 'version': version, 'revision': source, 'target': target, 'delivery': delivery}
    if (not target.startswith('linux-') or any(value.get(key) != item for key, item in selected.items())
            or value.get('kind') != 'linux-user-installer' or value.get('installer') != names['installer']
            or value.get('hostArchiveUnchanged') is not True
            or not isinstance(value.get('bootstrap'), dict) or not value['bootstrap']
            or not SOURCE.fullmatch(str(value.get('pythonSupportRevision', '')))
            or value.get('bootstrap') != manifest['build_inputs'].get('python')
            or value.get('pythonSupportRevision') != manifest['build_inputs'].get('python_support_revision')
            or sha(paths['installer']) != value.get('sha256')):
        raise ValueError('Linux installer differs from its original sealed host selection')
    if paths['installer'].stat().st_size > MAX_ARTIFACT:
        raise ValueError('Oversized original Linux installer')
    with paths['installer'].open('rb') as stream:
        prefix = bytearray()
        while len(prefix) <= 65536:
            line = stream.readline(65537)
            prefix.extend(line)
            if line == b'__AMPLIFIER_PAYLOAD__\n':
                break
            if not line:
                raise ValueError('Missing original Linux installer payload')
        else:
            raise ValueError('Oversized original Linux installer header')
        offset = stream.tell()
        if bytes(prefix) != header(target, hashlib.file_digest(stream, 'sha256').hexdigest()):
            raise ValueError('Linux installer header or embedded payload changed')
        stream.seek(offset)
        seen, total, bound = set(), 0, set()
        with tarfile.open(fileobj=stream, mode='r|gz') as package:
            for member in package:
                name = member.name
                path = PurePosixPath(name)
                total += member.size
                if (not member.isfile() or member.sparse is not None or name in seen
                        or not name or '\\' in name or path.is_absolute() or '..' in path.parts
                        or path.as_posix() != name or len(seen) >= 100000 or total > MAX_ARTIFACT):
                    raise ValueError('Unsafe original Linux installer member')
                seen.add(name)
                if name == 'delivery.json':
                    if member.size > MAX_JSON:
                        raise ValueError('Oversized Linux installer selection')
                    if json.loads(package.extractfile(member).read(), object_pairs_hook=_object) != selected:
                        raise ValueError('Linux installer embedded selection changed')
                    bound.add(name)
                elif name == 'host.zip':
                    if hashlib.file_digest(package.extractfile(member), 'sha256').hexdigest() != host['sha256']:
                        raise ValueError('Linux installer embedded host archive changed')
                    bound.add(name)
        if bound != {'delivery.json', 'host.zip'}:
            raise ValueError('Linux installer lacks its original host and selection')
    return names


def setup_selection(value):
    run_selection(value)
    if not isinstance(value.get('composerSource'), str) or not SOURCE.fullmatch(value['composerSource']):
        raise ValueError('Select the exact Unified setup composer source')
    return value


def load(path, *, limit=MAX_JSON):
    path = Path(path)
    if path.is_symlink() or not path.is_file() or path.stat().st_size > limit:
        raise ValueError('Expected a bounded original producer receipt')
    return json.loads(path.read_bytes(), object_pairs_hook=_object)


def sha(path):
    path = Path(path)
    if path.is_symlink() or not path.is_file():
        raise ValueError('Expected an original regular artifact file')
    with path.open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def delivery_policy(root):
    policy = tomllib.loads((Path(root) / 'pyproject.toml').read_text()).get('tool', {}).get('amplifier', {}).get('release', {})
    enabled, targets = policy.get('native_delivery', False), policy.get('native_targets', [])
    independent = policy.get('independent_platforms', False)
    if type(enabled) is not bool or type(independent) is not bool or not isinstance(targets, list):
        raise ValueError('Invalid native delivery declaration in pyproject.toml')
    if not enabled:
        if targets or independent:
            raise ValueError('Declared native targets require native_delivery = true')
        return set(), False
    if not targets or any(not isinstance(t, str) or t not in DELIVERY_TARGETS for t in targets) or len(set(targets)) != len(targets):
        raise ValueError('Declare the unique required native release targets')
    return set(targets), independent


def required_targets(root):
    targets, independent = delivery_policy(root)
    return set() if independent else targets


def independent_platforms(root):
    return delivery_policy(root)[1]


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
            or value.get('source') != source or value.get('version') != version
            or value.get('kind') != 'runtime-update'):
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
        # Producer code and packaged app are separate exact identities. The
        # retained producer-inputs receipt below must still name this app source.
        run_selection(row.get('host'))
        frozen_artifact(row['target'], row.get('frozenArtifact'))
        if row['target'].startswith('darwin-'):
            run_selection(row.get('signedHost'))
            if 'setup' in row:
                setup_selection(row['setup'])
        elif row['target'] == 'windows-x86_64' and 'signedHost' not in row:
            if 'setup' in row:
                run_selection(row['setup'])
        elif 'signedHost' in row or 'setup' in row:
            raise ValueError('This target has no separate signing/setup producer')
    if not required.issubset(seen):
        raise ValueError('Native selection is missing required release targets: ' + ', '.join(sorted(required - seen)))
    if independent_platforms(root) and not seen.issubset(delivery_policy(root)[0]):
        raise ValueError('Platform selection is not declared by this release source')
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
    def source_files(self, chosen, destination):
        """Retain only compiler inputs from the already selected producer commit."""
        destination.mkdir()
        files = {}
        for name in WINDOWS_SOURCES:
            item = self.json(f'repos/{UNIFIED}/contents/scripts/{name}?ref={chosen["source"]}')
            if (item.get('path') != 'scripts/' + name or item.get('encoding') != 'base64'
                    or type(item.get('size')) is not int or not 0 < item['size'] <= MAX_JSON):
                raise ValueError('Expected bounded original Windows compiler source')
            raw = base64.b64decode(item['content'])
            git_sha = hashlib.sha1(b'blob ' + str(len(raw)).encode() + b'\0' + raw).hexdigest()
            if len(raw) != item['size'] or item.get('sha') != git_sha:
                raise ValueError('Original Windows compiler source changed')
            (destination / name).write_bytes(raw)
            files[name] = {'gitSha': git_sha, 'sha256': sha(destination / name)}
        return {'repository': UNIFIED, 'source': chosen['source'], 'files': files}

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


def application(value, *, dist, work, github, evidence=None):
    original = work / 'application'
    proof = github.artifact(UNIFIED, value['application'], workflows=['consumer-host-candidates.yml', 'release.yml'],
                            name='release-distributions', destination=original)
    version = value['version']
    payloads = [f'amplifier_unified-{version}-py3-none-any.whl', f'amplifier_unified-{version}.tar.gz']
    common = f'amplifier-application-{version}.zip'
    # Historical originals predate the common application. Reuse either exact
    # inventory without rebuilding their bytes or changing captured wheel origins.
    if (original / common).exists():
        payloads.append(common)
    names = [*payloads, 'SHA256SUMS']
    if sorted(p.name for p in original.iterdir()) != sorted(names):
        raise ValueError('Expected only the original application distributions and checksums')
    sums = (original / 'SHA256SUMS').read_text().splitlines()
    if sorted(sums) != sorted(f'{sha(original / name)}  {name}' for name in payloads):
        raise ValueError('Original application distribution checksums changed')
    if common in payloads:
        from amplifier_web.consumer_composition import verify_application
        verify_application(original / payloads[0], original / common,
                           version=version, revision=value['source'])
    dist.mkdir(exist_ok=True)
    if list(dist.iterdir()):
        raise ValueError('Original application distributions require an empty destination')
    for name in names:
        shutil.copyfile(original / name, dist / name)
    proof['distributions'] = {name: sha(dist / name) for name in names}
    evidence = evidence or work / 'host-resolution'
    proof['hostResolution'] = github.artifact(UNIFIED, value['application'],
        workflows=['consumer-host-candidates.yml', 'release.yml'],
        name='host-source-resolution', destination=evidence)
    proof['hostEvidence'] = {name: sha(evidence / name) for name in HOST_FILES}
    proof['graphSha256'] = qualified_host_inputs(evidence)
    proof['version'] = version
    return proof



def selected_signed_host(folder: Path, *, target: str, source: str, producer_source: str,
                         producer_run: str, original_run: str) -> dict:
    """Use the original signed ZIP, never sign or reseal an inventoried payload.

    The caller verifies the producer run through GitHub before downloading. This
    binds that run's finite receipt to its original inputs and actual bytes; the
    canonical bundle verifier still checks the complete payload at composition.
    """
    if (target not in {"darwin-aarch64", "darwin-x86_64"}
            or not all(re.fullmatch(r"[a-f0-9]{40}", value) for value in (source, producer_source))
            or not all(re.fullmatch(r"[0-9]+", value) for value in (producer_run, original_run))):
        raise ValueError("Select the exact signed producer and original host build.")
    receipt = json.loads((folder / "SIGNED-HOST-INFO.json").read_bytes())
    version = receipt.get("version", "")
    original = receipt.get("original_inputs", {})
    signing = receipt.get("signing", {})
    qualification = receipt.get("qualification", {})
    if (receipt.get("schema_version") != 1 or receipt.get("product") != "amplifier-unified"
            or receipt.get("source") != source or receipt.get("target") != target
            or not isinstance(version, str) or not re.fullmatch(r"\d+\.\d+\.\d+", version)
            or receipt.get("producer") != {"repository": "microsoft/amplifier-client-macos",
                                           "revision": producer_source, "run_id": producer_run}
            or original.get("repository") != "microsoft/amplifier-unified"
            or original.get("source") != source or original.get("run_id") != original_run
            or signing.get("kind") != "DeveloperID"
            or any(signing.get(key) is not True for key in
                   ("nativeSignaturesVerified", "notarized", "archiveUnchanged"))
            or qualification.get("firstChatNetworkBlocked") is not True):
        raise ValueError("The signed host receipt differs from its selected, qualified producer.")
    chosen = {}
    for key, suffix in (("archive", ".zip"), ("manifest", ".manifest.json")):
        item = receipt.get(key, {})
        name = f"amplifier-unified-{version}-{target}{suffix}"
        checksum = item.get("sha256", "")
        path = folder / "archive" / name
        if (item.get("name") != name or not isinstance(checksum, str)
                or not re.fullmatch(r"[a-f0-9]{64}", checksum)
                or path.is_symlink() or not path.is_file()):
            raise ValueError("The signed host's original asset is missing or substituted.")
        with path.open("rb") as stream:
            if hashlib.file_digest(stream, "sha256").hexdigest() != checksum:
                raise ValueError("The signed host's original asset bytes changed.")
        chosen[key] = (path, checksum)
    manifest = json.loads(chosen["manifest"][0].read_bytes())
    if any(manifest.get(key) != receipt[key] for key in ("product", "version", "source", "target")):
        raise ValueError("The signed manifest differs from its selected host.")
    if receipt["archive"].get("bytes") != chosen["archive"][0].stat().st_size:
        raise ValueError("The signed host archive size changed.")
    return {"version": version, "revision": source, "target": target,
            "archive": str(chosen["archive"][0].resolve()), "sha256": chosen["archive"][1],
            "manifestSha256": chosen["manifest"][1], "signedProducer": receipt["producer"]}


def original_mac_setup_files(folder, *, version, target):
    names = mac_setup_names(version, target)
    paths = {key: folder / name for key, name in names.items() if key in ('archive', 'diskImage')}
    paths['receipt'] = folder / 'HOST-SETUP-CANDIDATE.json'
    records = sorted((folder / 'notary').glob('*.json'))
    if len(records) > 16:
        raise ValueError('Expected bounded original setup notarization evidence')
    records = [(path, load(path)) for path in records]
    for key in ('archive', 'diskImage'):
        matched = [path for path, value in records if value.get('archive_name') == names[key]]
        if len(matched) != 1:
            raise ValueError('Setup requires one original notarization submission per asset')
        paths[key + 'Notary'] = matched[0]
    return paths


def verify_mac_setup(paths, *, setup, signed_host, signed_receipt, host, source, version, target):
    """Read original signed setup bytes, never build, mount, install or launch them."""
    setup_selection(setup)
    names = mac_setup_names(version, target)
    receipt = load(paths['receipt'])
    native = receipt.get('native', {})
    selected = {'target': target, 'version': version, 'source': source,
                'archive_sha256': host['sha256'], 'manifest_sha256': host['manifestSha256'],
                'asset_name': f'amplifier-unified-{version}-{target}.zip'}
    if (receipt.get('schema_version') != 1 or receipt.get('product') != 'amplifier-host-installer'
            or receipt.get('target') != target or receipt.get('host') != selected
            or receipt.get('recoveryOnly') is not False
            or receipt.get('composerSource') != setup['composerSource']
            or native.get('repository') != MAC or native.get('source') != setup['source']
            or native.get('bundleIdentifier') != 'com.microsoft.amplifier.host-setup'
            or any(not isinstance(native.get(key), str) or not native[key] for key in ('version', 'build'))
            or receipt.get('producer') != {'repository': MAC, 'revision': setup['source'], 'run_id': setup['runId']}
            or receipt.get('hostRun') != signed_host['runId']
            or receipt.get('hostReceiptSha256') != sha(signed_receipt)
            or receipt.get('signing') != {'kind': 'DeveloperID', 'notarized': True, 'diskImageNotarized': True}
            or receipt.get('qualificationOnly') is not True or receipt.get('publicRelease') is not False
            or type(receipt.get('nativeInstallerInteractionTested')) is not bool):
        raise ValueError('Mac setup differs from its selected native/composer/application producers')
    if receipt.get('assets') != {names[key]: sha(paths[key]) for key in ('archive', 'diskImage')}:
        raise ValueError('Original signed Mac setup asset bytes changed')
    for key in ('archive', 'diskImage'):
        notary = load(paths[key + 'Notary'])
        if (notary.get('schema_version') != 1 or notary.get('archive_name') != names[key]
                or notary.get('status') != 'Accepted' or notary.get('exit_code') != 0
                or not isinstance(notary.get('request_id'), str) or not 0 < len(notary['request_id']) <= 128
                or any(not SHA.fullmatch(str(notary.get(field, ''))) for field in ('archive_sha256', 'result_sha256'))):
            raise ValueError('Mac setup lacks its accepted original notarization submissions')
        # These hashes name Apple's pre-stapling submissions. The original
        # successful producer receipt above binds the final stapled ZIP/DMG.
    prefix = 'Amplifier Host Setup.app/Contents/'
    with zipfile.ZipFile(paths['archive']) as archive:
        members = archive.infolist()
        if len(members) > 100000 or sum(item.file_size for item in members) > MAX_ARTIFACT:
            raise ValueError('Oversized original Mac setup archive')

        def member(name, limit=MAX_JSON):
            found = [item for item in members if item.filename == prefix + name]
            if (len(found) != 1 or found[0].is_dir() or found[0].file_size > limit
                    or stat.S_IFMT(found[0].external_attr >> 16) not in (0, stat.S_IFREG)):
                raise ValueError('Mac setup has a missing, duplicate or unsafe bound member')
            return found[0]

        info = plistlib.loads(archive.read(member('Info.plist')))
        if (info.get('CFBundleIdentifier') != native['bundleIdentifier']
                or info.get('CFBundleExecutable') != 'AmplifierHostSetup'
                or info.get('CFBundleShortVersionString') != native['version']
                or info.get('CFBundleVersion') != native['build']
                or info.get('AmplifierRecoveryOnly', False) is not False):
            raise ValueError('Mac setup native application identity changed')
        embedded = json.loads(archive.read(member('Resources/BUILD-INFO.json')), object_pairs_hook=_object)
        keys = ('schema_version', 'product', 'target', 'host', 'recoveryOnly', 'composerSource', 'native')
        if embedded != {key: receipt[key] for key in keys}:
            raise ValueError('Mac setup embedded producer identity changed')
        delivery = json.loads(archive.read(member('Resources/Host/delivery.json')), object_pairs_hook=_object)
        if delivery != {'schema_version': 1, **selected}:
            raise ValueError('Mac setup embedded runtime selection changed')
        for name, checksum, limit in (('host.zip', host['sha256'], MAX_ARTIFACT),
                                      ('host.manifest.json', host['manifestSha256'], MAX_MANIFEST_BYTES)):
            with archive.open(member('Resources/Host/' + name, limit)) as stream:
                if hashlib.file_digest(stream, 'sha256').hexdigest() != checksum:
                    raise ValueError('Mac setup changed the exact embedded signed runtime bytes')
    # Preserve the producer's explicit GUI-test scope; signing is not an install test.
    return {'nativeInstallerInteractionTested': receipt['nativeInstallerInteractionTested']}



def qualified_host_inputs(folder):
    from amplifier_web.app_component_graph import digest, requirements, validate_graph
    report = load(folder / 'resolution.json')
    graph = report.get('resolved')
    if (report.get('ok') is not True or validate_graph(graph) != graph
            or report.get('graphSha256') != digest(graph)
            or (folder / 'qualified-overrides.txt').read_text() != requirements(graph)):
        raise ValueError('Original host resolution is incomplete or changed')
    return report['graphSha256']


def check_inputs(value, *, application_proof, root, source, target=None, frozen=None):
    expected = {'schema_version': 1, 'source': source,
                'appWheelSha256': application_proof['distributions'][f'amplifier_unified-{application_proof["version"]}-py3-none-any.whl'],
                'hostGraphSha256': application_proof['graphSha256'],
                'workerDeclarationSha256': sha(root / 'amplifier_web/runtime_deps/pyproject.toml')}
    if target is not None:
        expected['target'] = target
    if frozen is not None:
        expected.update(frozenSourcesSha256=frozen['frozenSourcesSha256'],
                        sharedRuntimeLockSha256=frozen['sharedRuntimeLockSha256'])
    if any(value.get(key) != item for key, item in expected.items()):
        raise ValueError('Native producer source, original wheel, host graph or frozen inputs changed')
    if not SHA.fullmatch(str(value.get('runtimeLockSha256', ''))):
        raise ValueError('Native producer did not retain its exact runtime lock')


def verify_delivery(dist, receipt, *, root):
    """Verify the update-only proof again immediately before tag/publication."""
    from consumer_release_assets import selected_rows
    rows = selected_rows(receipt, receipt['version'], receipt['source'])
    if any(row['target'] not in DELIVERY_TARGETS for row in rows):
        raise ValueError('This handoff has no qualified native delivery for that target')
    if not required_targets(root).issubset({row['target'] for row in rows}):
        raise ValueError('Native delivery is missing required runtime update targets')
    delivery = receipt.get('nativeDelivery', {})
    if delivery.get('schemaVersion') != 1 or delivery.get('kind') != 'runtime-update':
        raise ValueError('Native runtime update requires its original producer handoff')
    app = delivery.get('application', {})
    version, source = receipt['version'], receipt['source']
    names = [f'amplifier_unified-{version}-py3-none-any.whl', f'amplifier_unified-{version}.tar.gz']
    common = f'amplifier-application-{version}.zip'
    if (dist / common).exists() or common in app.get('distributions', {}):
        names.append(common)
    if (app.get('repository') != UNIFIED or app.get('source') != source
            or app.get('version') != version or app.get('artifact') != 'release-distributions'
            or any(app.get('distributions', {}).get(name) != sha(dist / name) for name in names)
            or app['distributions'][names[0]] != receipt['applicationWheelSha256']
            or set(app.get('hostEvidence', {})) != set(HOST_FILES)
            or any(not SHA.fullmatch(str(item)) for item in app['hostEvidence'].values())
            or not SHA.fullmatch(str(app.get('graphSha256', '')))):
        raise ValueError('Native update lost its original application/host-resolution binding')
    run_selection(app)
    producers = delivery.get('producers', [])
    if len(producers) != len(rows) or {p.get('target') for p in producers} != {r['target'] for r in rows}:
        raise ValueError('Native producer evidence differs from selected update targets')
    expected = {}
    for row in rows:
        proof = next(p for p in producers if p['target'] == row['target'])
        if row['target'] == 'windows-x86_64':
            expected.update({name: (row['target'], 'windows-setup') for name in windows_names(version)})
            if 'setup' in proof:
                expected[WINDOWS_SETUP_RECEIPT] = (row['target'], 'windows-setup-producer')
        elif row['target'].startswith('linux-') and 'linuxSetup' in proof:
            expected.update({name: (row['target'], 'linux-setup-' + key)
                             for key, name in linux_setup_names(version, row['target']).items()})
        elif row['target'].startswith('darwin-'):
            expected.update({f'amplifier-unified-{version}-{row["target"]}.{suffix}': (row['target'], kind)
                             for suffix, kind in [('signing.json', 'mac-host-receipt'), ('notary.json', 'mac-host-notary')]})
            proof = next(p for p in producers if p['target'] == row['target'])
            if 'setup' in proof:
                expected.update({name: (row['target'], 'mac-setup-' + key)
                                 for key, name in mac_setup_names(version, row['target']).items()})
    files, seen = [], set()
    for asset in delivery.get('assets', []):
        name = asset.get('name', '')
        if (name not in expected or name in seen
                or (asset.get('target'), asset.get('kind')) != expected[name]
                or sha(dist / name) != asset.get('sha256')):
            raise ValueError('Original native signing evidence changed')
        seen.add(name); files.append(dist / name)
    if seen != set(expected):
        raise ValueError('Native update requires original signing and notarization receipts')
    for row in rows:
        proof = next(p for p in producers if p['target'] == row['target'])
        if 'linuxSetup' in proof and (not row['target'].startswith('linux-')
                or proof['linuxSetup'] != linux_setup_names(version, row['target'])):
            raise ValueError('Linux installer original selection changed')
        # Historical deliveries explicitly retain their original artifact name.
        selected_frozen = frozen_artifact(row['target'], proof.get('frozenArtifact',
            proof.get('frozen', {}).get('artifact')))
        owners = [
            ('host', UNIFIED, 'consumer-host-' + row['target'], 'consumer-host-candidates.yml'),
            ('frozen', UNIFIED, selected_frozen, 'consumer-host-candidates.yml')]
        if row['target'].startswith('darwin-'):
            owners.append(('signedHost', MAC, 'amplifier-unified-signed-host-' + row['target'], 'signed-host-candidate.yml'))
            if 'setup' in proof:
                setup = setup_selection(proof['setup'])
                if (setup.get('repository') != MAC
                        or setup.get('artifact') != 'amplifier-unified-host-setup-' + row['target']
                        or setup.get('workflow') not in {'.github/workflows/' + name for name in MAC_SETUP_WORKFLOWS}):
                    raise ValueError('Mac setup original producer identity changed')
        elif row['target'] == 'windows-x86_64' and 'signedHost' not in proof:
            if 'setup' in proof:
                owners.append(('setup', UNIFIED, WINDOWS_SETUP_ARTIFACT, WINDOWS_SETUP_WORKFLOW))
        elif 'signedHost' in proof or 'setup' in proof:
            raise ValueError('Only Mac delivery can use separate signing/setup evidence')
        for key, repo, artifact, workflow in owners:
            item = run_selection(proof.get(key))
            if (item.get('repository') != repo or item.get('artifact') != artifact
                    or item.get('workflow') != '.github/workflows/' + workflow):
                raise ValueError('Native update original producer identity changed')
        if any(proof['frozen'].get(k) != proof['host'].get(k) for k in ('source', 'runId', 'attempt')):
            raise ValueError('Native host must use its own frozen source collection')
        frozen = proof.get('frozenInputs', {})
        if any(not SHA.fullmatch(str(frozen.get(k, ''))) for k in ('frozenSourcesSha256', 'sharedRuntimeLockSha256')):
            raise ValueError('Original native frozen-source evidence is missing')
        check_configuration(proof.get('collectionInputs', {}), proof.get('inputs', {}),
                            required=selected_frozen == 'consumer-frozen-sources-windows')
        check_inputs(proof.get('collectionInputs', {}), application_proof=app, root=root, source=source)
        check_inputs(proof.get('inputs', {}), application_proof=app, root=root,
                     source=source, target=row['target'], frozen=frozen)
        if 'graphQualification' in proof:
            # Old retained deliveries keep their original proof. New assembly
            # below requires the complete locked/native comparison on every OS.
            from consumer_native_qualification import verify as verify_native_graph
            graph_proof = proof['graphQualification']
            folder = dist / NATIVE_QUALIFICATION_DIR / row['target']
            names = ('manifest.json', 'materialization.json', 'wheel-receipts.json', 'uv.lock')
            if graph_proof.get('files') != {name: sha(folder / name) for name in names}:
                raise ValueError('Native graph qualification inputs changed after assembly')
            original = load(folder / 'manifest.json', limit=MAX_MANIFEST_BYTES)
            shipped = load(dist / row['manifest'], limit=MAX_MANIFEST_BYTES)
            if (sha(folder / 'manifest.json') != row['manifestSha256']
                    or any(original.get(key) != shipped.get(key) for key in ('source', 'version', 'target'))
                    or original['build_inputs']['wheels'] != shipped['build_inputs']['wheels']):
                raise ValueError('Delivered payload differs from the qualified native selection')
            verify_native_graph(graph_proof['record'], manifest=original,
                                manifest_sha256=sha(folder / 'manifest.json'), inputs=folder)
        if row['target'] == 'windows-x86_64':
            verify_windows(dist, row, proof, version=version, source=source)
            continue
        if row['target'].startswith('linux-'):
            if 'linuxSetup' in proof:
                verify_linux_setup({key: dist / name for key, name in proof['linuxSetup'].items()},
                    host=row, manifest=load(dist / row['manifest'], limit=MAX_MANIFEST_BYTES),
                    source=source, version=version, target=row['target'])
            continue  # Historical runtime-only handoffs retain their original scope.
        prefix = f'amplifier-unified-{version}-{row["target"]}'
        signed = load(dist / (prefix + '.signing.json'))
        # Reuse the same signed-host validator with only the original final assets.
        with tempfile.TemporaryDirectory(prefix='.signed-update-', dir=dist.parent) as temporary:
            folder = Path(temporary); (folder / 'archive').mkdir()
            (folder / 'SIGNED-HOST-INFO.json').write_text(json.dumps(signed))
            for name in (row['archive'], row['manifest']):
                # Hard links are private validation aliases to already checked immutable files.
                os.link(dist / name, folder / 'archive' / name)
            selected = selected_signed_host(folder, target=row['target'], source=source,
                producer_source=proof['signedHost']['source'], producer_run=proof['signedHost']['runId'],
                original_run=proof['host']['runId'])
        if selected['sha256'] != row['sha256'] or selected['manifestSha256'] != row['manifestSha256']:
            raise ValueError('Signed host differs from the selected update payload')
        notary = load(dist / (prefix + '.notary.json'))
        if (notary.get('status') != 'Accepted' or notary.get('archiveUnchanged') is not True
                or notary.get('request_id') != signed['signing'].get('notary_request_id')
                or notary.get('archive_sha256') != row['sha256']):
            raise ValueError('Original accepted notarization does not match the update ZIP')
        if 'setup' in proof:
            scope = verify_mac_setup({key: dist / name for key, name in mac_setup_names(version, row['target']).items()},
                setup=proof['setup'], signed_host=proof['signedHost'], signed_receipt=dist / (prefix + '.signing.json'),
                host=row, source=source, version=version, target=row['target'])
            if scope != proof.get('setupQualification'):
                raise ValueError('Mac setup GUI qualification scope changed')
    return files


def verify_windows(dist, host, proof, *, version, source):
    import windows_consumer_release
    compiler_owner = proof.get('setup', proof['host'])
    selected = proof.get('compilerSources', {})
    files = selected.get('files', {})
    if (selected.get('repository') != UNIFIED or selected.get('source') != compiler_owner['source']
            or not isinstance(files, dict) or set(files) != set(WINDOWS_SOURCES)):
        raise ValueError('Windows compiler inputs lost their original producer identity')
    scripts = dist / WINDOWS_SOURCE_DIR
    if scripts.is_symlink():
        raise ValueError('Original compiler inputs must remain private regular files')
    for name, item in files.items():
        path = scripts / name
        if sha(path) != item.get('sha256'):
            raise ValueError('Original Windows compiler input changed')
        raw = path.read_bytes()
        if hashlib.sha1(b'blob ' + str(len(raw)).encode() + b'\0' + raw).hexdigest() != item.get('gitSha'):
            raise ValueError('Original Windows source blob differs from its producer')
    result = windows_consumer_release.verify_packaged(dist, dist / host['archive'], source, version,
        archive_sha256=host['sha256'], manifest_sha256=host['manifestSha256'], script_dir=scripts)
    if [path.name for path in result] != list(windows_names(version)):
        raise ValueError('Windows verifier returned an unexpected public asset set')
    if 'setup' in proof:
        verify_windows_setup_receipt(dist / WINDOWS_SETUP_RECEIPT, dist,
            setup=proof['setup'], original_host=proof['host'], host=host, source=source, version=version)
    return result


def qualify_windows(report, *, root, work, qualification, native_graph=None):
    if qualification is None:
        raise ValueError('Complete Windows delivery requires the release host/runtime qualification')
    from release_qualification import verify_consumer
    value = load(report)
    if value.get('kind') != 'windows-consumer-packaged':
        raise ValueError('Select the complete Windows producer qualification')
    if native_graph is not None:
        if value['qualification']['componentGraph'] != native_graph:
            raise ValueError('Windows Setup and complete native qualification observed different graphs')
        from release_qualification import verify_native_consumer
        return verify_native_consumer(root, qualification['evidence'], qualification['candidate'],
                                      native_graph, qualification['receipts'])
    plan = work / 'windows-qualification-plan.json'
    plan.write_text(json.dumps({'graph': value['qualification']['componentGraph']}))
    verify_consumer(root, qualification['evidence'], qualification['candidate'], plan, qualification['receipts'])


def qualify_native(folder, *, source, version, target):
    """Read original probe and locked input bytes; never execute a producer."""
    from consumer_native_qualification import verify
    host = load(folder / 'candidate.json')
    if any(host.get(key) != value for key, value in
           {'source': source, 'version': version, 'target': target}.items()):
        raise ValueError('Native candidate differs from the selected application')
    sidecar = folder / 'archive' / f'amplifier-unified-{version}-{target}.manifest.json'
    if sha(sidecar) != host.get('manifestSha256'):
        raise ValueError('Native qualification manifest changed')
    manifest = load(sidecar, limit=MAX_MANIFEST_BYTES)
    if any(manifest.get(key) != host[key] for key in ('source', 'version', 'target')):
        raise ValueError('Native manifest differs from its candidate')
    graph = verify(host.get('qualification'), manifest=manifest,
                   manifest_sha256=host['manifestSha256'], inputs=folder / 'inputs')
    return host, graph


def retain_native_inputs(folder, staged, *, target, version):
    destination = staged / NATIVE_QUALIFICATION_DIR / target
    destination.mkdir(parents=True)
    originals = {'manifest.json': folder / 'archive' / f'amplifier-unified-{version}-{target}.manifest.json',
                 **{name: folder / 'inputs' / name for name in ('materialization.json', 'wheel-receipts.json', 'uv.lock')}}
    for name, path in originals.items():
        shutil.copyfile(path, destination / name)
    return {name: sha(destination / name) for name in originals}


def require_delivery(root, dist):
    if required_targets(root):
        path = Path(dist) / 'complete-hosts.json'
        if not path.is_file():
            raise ValueError('Native delivery is required; select successful original producers before publishing this version')
        verify_delivery(Path(dist), load(path), root=Path(root))


def assemble(value, *, root, dist, work, github, application_proof, evidence=None, qualification=None):
    from consumer_release_assets import assemble as assemble_hosts
    app = application_proof
    if (app.get('repository') != UNIFIED or app.get('artifact') != 'release-distributions'
            or any(app.get(k) != value['application'].get(k, 1 if k == 'attempt' else None)
                   for k in ('runId', 'source', 'attempt'))
            or app.get('distributions') != {p.name: sha(p) for p in dist.iterdir() if p.is_file()}):
        raise ValueError('Original application handoff differs from the qualified package bytes')
    if evidence is None or app.get('hostEvidence') != {name: sha(evidence / name) for name in HOST_FILES}:
        raise ValueError('Publisher must retain the original qualified host resolution')
    if qualified_host_inputs(evidence) != app['graphSha256']:
        raise ValueError('Publisher host resolution differs from original native input')
    app = {**app, 'version': value['version']}
    staged = work / 'dist'; staged.mkdir()
    for path in dist.iterdir():
        if path.is_file(): shutil.copyfile(path, staged / path.name)
    hosts, producers, extras = [], [], []
    for row in value['hosts']:
        target = row['target']; folder = work / target
        proof = {'target': target, 'host': github.artifact(UNIFIED, row['host'],
            workflows=['consumer-host-candidates.yml'], name='consumer-host-' + target, destination=folder)}
        frozen = work / (target + '-frozen')
        proof['frozenArtifact'] = frozen_artifact(target, row.get('frozenArtifact'))
        proof['frozen'] = github.artifact(UNIFIED, row['host'], workflows=['consumer-host-candidates.yml'],
            name=proof['frozenArtifact'], destination=frozen)
        proof['frozenInputs'] = {'frozenSourcesSha256': sha(frozen / 'frozen-sources.json'),
                                'sharedRuntimeLockSha256': sha(frozen / 'runtime-seed.lock')}
        proof['collectionInputs'] = load(frozen / 'producer-inputs.json')
        proof['inputs'] = load(folder / 'producer-inputs.json')
        check_configuration(proof['collectionInputs'], proof['inputs'],
                            required=proof['frozenArtifact'] == 'consumer-frozen-sources-windows',
                            folders=(folder, frozen))
        check_inputs(proof['collectionInputs'], application_proof=app, root=root, source=value['source'])
        check_inputs(proof['inputs'], application_proof=app, root=root, source=value['source'],
                     target=target, frozen=proof['frozenInputs'])
        host, native_graph = qualify_native(folder, source=value['source'], version=value['version'], target=target)
        if qualification is None:
            raise ValueError('Native delivery requires the original application qualification')
        qualified_folder, qualified_host = folder, host
        if target == 'windows-x86_64':
            import windows_consumer_release
            from scan_windows_consumer import REPORT as scan_report
            host = load(folder / 'candidate.json')
            if (host.get('target') != target or host.get('source') != value['source']
                    or host.get('version') != value['version']):
                raise ValueError('Windows candidate differs from the original selected application')
            archive = folder / 'archive' / f'amplifier-unified-{value["version"]}-{target}.zip'
            host['archive'] = str(archive)
            setup_root, compiler_owner = folder, row['host']
            if 'setup' in row:
                setup_root = work / (target + '-setup')
                proof['setup'] = github.artifact(UNIFIED, row['setup'],
                    workflows=[WINDOWS_SETUP_WORKFLOW], name=WINDOWS_SETUP_ARTIFACT, destination=setup_root)
                compiler_owner = row['setup']
                verify_windows_setup_receipt(setup_root / WINDOWS_SETUP_RECEIPT, setup_root / 'windows-setup',
                    setup=proof['setup'], original_host=proof['host'], host=host,
                    source=value['source'], version=value['version'])
            setup = setup_root / 'windows-setup'
            proof['compilerSources'] = github.source_files(compiler_owner, staged / WINDOWS_SOURCE_DIR)
            # The artifact retains committed bytes; Git independently binds them
            # to the selected producer rather than the publisher's newer scripts.
            verify_windows_compiler_receipt(setup_root, compiler_owner, proof['compilerSources'])
            paths = windows_consumer_release.verify_packaged(setup, archive, value['source'], value['version'],
                archive_sha256=host['sha256'], manifest_sha256=host['manifestSha256'],
                script_dir=staged / WINDOWS_SOURCE_DIR)
            if [path.name for path in paths] != list(windows_names(value['version'])):
                raise ValueError('Windows verifier returned an unexpected public asset set')
            qualify_windows(setup / windows_consumer_release.REPORT, root=root, work=work,
                            qualification=qualification, native_graph=native_graph)
            for path in paths:
                shutil.copyfile(path, staged / path.name)
                extras.append({'name': path.name, 'sha256': sha(path), 'target': target, 'kind': 'windows-setup'})
            if 'setup' in row:
                original_receipt = setup_root / WINDOWS_SETUP_RECEIPT
                shutil.copyfile(original_receipt, staged / WINDOWS_SETUP_RECEIPT)
                extras.append({'name': WINDOWS_SETUP_RECEIPT, 'sha256': sha(original_receipt),
                               'target': target, 'kind': 'windows-setup-producer'})
            for name in ('amplifier-unified.exe', windows_consumer_release.COMMAND_SOURCE, scan_report):
                destination = staged / name
                destination.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(setup / name, destination)
            hosts.append({k: host[k] for k in ('target', 'archive', 'sha256', 'manifestSha256')})
        elif target.startswith('linux-'):
            host = load(folder / 'candidate.json')
            if (host.get('target') != target or host.get('source') != value['source']
                    or host.get('version') != value['version']):
                raise ValueError('Linux candidate differs from the original selected application')
            host['archive'] = str(folder / 'archive' / f'amplifier-unified-{value["version"]}-{target}.zip')
            names = linux_setup_names(value['version'], target)
            paths = {'installer': folder / 'linux-setup' / names['installer'],
                     'receipt': folder / 'linux-setup/linux-installer.json'}
            manifest = load(folder / 'archive' / (Path(host['archive']).stem + '.manifest.json'), limit=MAX_MANIFEST_BYTES)
            proof['linuxSetup'] = verify_linux_setup(paths, host=host, manifest=manifest,
                source=value['source'], version=value['version'], target=target)
            for key, name in names.items():
                shutil.copyfile(paths[key], staged / name)
                extras.append({'name': name, 'sha256': sha(staged / name), 'target': target, 'kind': 'linux-setup-' + key})
            hosts.append({k: host[k] for k in ('target', 'archive', 'sha256', 'manifestSha256')})
        else:
            signed = work / (target + '-signed')
            proof['signedHost'] = github.artifact(MAC, row['signedHost'], workflows=['signed-host-candidate.yml'],
                name='amplifier-unified-signed-host-' + target, destination=signed)
            host = selected_signed_host(signed, target=target, source=value['source'],
                producer_source=row['signedHost']['source'], producer_run=row['signedHost']['runId'],
                original_run=row['host']['runId'])
            if host['version'] != value['version']:
                raise ValueError('Signed native version differs from selected application')
            signed_candidate, signed_graph = qualify_native(signed, source=value['source'],
                version=value['version'], target=target)
            if any(signed_candidate.get(key) != host[key] for key in ('sha256', 'manifestSha256')):
                raise ValueError('Signed native qualification differs from the selected signed archive')
            # Signing rebuilds from the frozen selection. Git/sdist wheel bytes
            # may differ, but both independently locked and probed graphs must
            # retain every package version and source pin.
            if signed_graph != native_graph:
                raise ValueError('Signed native graph differs from the original qualified selection')
            qualified_folder, qualified_host = signed, signed_candidate
            native_graph = signed_graph
            hosts.append({k: host[k] for k in ('target', 'archive', 'sha256', 'manifestSha256')})
            for original, suffix, kind in [('SIGNED-HOST-INFO.json', 'signing.json', 'mac-host-receipt'),
                                           ('NOTARY-HOST.json', 'notary.json', 'mac-host-notary')]:
                name = f'amplifier-unified-{value["version"]}-{target}.{suffix}'
                shutil.copyfile(signed / original, staged / name)
                extras.append({'name': name, 'sha256': sha(staged / name), 'target': target, 'kind': kind})
            if 'setup' in row:
                setup = setup_selection(row['setup'])
                setup_folder = work / (target + '-setup')
                proof['setup'] = github.artifact(MAC, setup, workflows=MAC_SETUP_WORKFLOWS,
                    name='amplifier-unified-host-setup-' + target, destination=setup_folder)
                proof['setup']['composerSource'] = setup['composerSource']
                paths = original_mac_setup_files(setup_folder, version=value['version'], target=target)
                proof['setupQualification'] = verify_mac_setup(paths, setup=proof['setup'],
                    signed_host=proof['signedHost'], signed_receipt=signed / 'SIGNED-HOST-INFO.json',
                    host=host, source=value['source'], version=value['version'], target=target)
                for key, name in mac_setup_names(value['version'], target).items():
                    shutil.copyfile(paths[key], staged / name)
                    extras.append({'name': name, 'sha256': sha(staged / name), 'target': target, 'kind': 'mac-setup-' + key})
        from release_qualification import verify_native_consumer
        proof['graphQualification'] = {
            'record': qualified_host['qualification'],
            'files': retain_native_inputs(qualified_folder, staged, target=target, version=value['version']),
            'scope': verify_native_consumer(root, qualification['evidence'], qualification['candidate'],
                                           native_graph, qualification['receipts'])}
        producers.append(proof)
    chosen = work / 'hosts.json'
    chosen.write_text(json.dumps({'schemaVersion': 1, 'source': value['source'], 'version': value['version'], 'hosts': hosts}))
    receipt = assemble_hosts(chosen, staged, version=value['version'], revision=value['source'])
    receipt['nativeDelivery'] = {'schemaVersion': 1, 'kind': 'runtime-update', 'application': app,
                                 'producers': producers, 'assets': extras}
    verify_delivery(staged, receipt, root=root)
    (staged / 'complete-hosts.json').write_text(json.dumps(receipt, indent=2) + '\n')
    created, directories = [], []
    try:
        files = sorted(p for p in staged.iterdir() if p.is_file()
                       and p.name not in app['distributions'] and p.name != 'complete-hosts.json')
        for row in value['hosts']:
            files += sorted((staged / NATIVE_QUALIFICATION_DIR / row['target']).iterdir())
        if any(row['target'] == 'windows-x86_64' for row in value['hosts']):
            files += [staged / WINDOWS_SOURCE_DIR / name for name in WINDOWS_SOURCES]
            files.append(staged / windows_consumer_release.COMMAND_SOURCE)
        for path in [*files, staged / 'complete-hosts.json']:
            destination = dist / path.relative_to(staged)
            missing = []
            parent = destination.parent
            while not parent.exists():
                missing.append(parent)
                parent = parent.parent
            for parent in reversed(missing):
                parent.mkdir()
                directories.append(parent)
            with path.open('rb') as incoming, destination.open('xb') as outgoing:
                created.append(destination); shutil.copyfileobj(incoming, outgoing)
    except BaseException:
        for path in reversed(created): path.unlink()
        for path in reversed(directories): path.rmdir()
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
    parser.add_argument('--evidence', type=Path, required=True)
    parser.add_argument('--candidate')
    parser.add_argument('--receipts', type=Path)
    args = parser.parse_args()
    selected = selection(os.environ.get('CONSUMER_SELECTION', ''), root=args.root, version=args.version, source=args.source)
    if os.environ.get('GITHUB_OUTPUT'):
        with open(os.environ['GITHUB_OUTPUT'], 'a') as output:
            output.write('independent=' + str(independent_platforms(args.root)).lower() + '\n')
            output.write('enabled=' + str(selected is not None).lower() + '\n')
            output.write('windows_complete=' + str(bool(selected and any(row['target'] == 'windows-x86_64' for row in selected['hosts']))).lower() + '\n')
    if selected is None: return
    args.work.mkdir(parents=True, exist_ok=False)
    if args.operation == 'application':
        result = application(selected, dist=args.dist, work=args.work, github=Github(), evidence=args.evidence)
    else:
        if args.application_proof is None:
            raise ValueError('Reuse the original application handoff from preparation')
        result = assemble(selected, root=args.root, dist=args.dist, work=args.work, github=Github(),
                          application_proof=load(args.application_proof), evidence=args.evidence,
                          qualification=({'evidence': args.evidence, 'candidate': args.candidate, 'receipts': args.receipts}
                                         if args.candidate and args.receipts else None))
    (args.work / 'handoff.json').write_text(json.dumps(result, indent=2) + '\n')


if __name__ == '__main__':
    main()
