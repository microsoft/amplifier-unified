"""Assemble original complete host ZIPs into the ordinary release asset set.

Native producers and their signing/acceptance owners select the inputs. This
offline handoff binds every payload to the exact release source and original
application wheel. It never resolves packages, rebuilds ZIPs, publishes, or
claims native acceptance from an inventory check.
"""
from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
import re
import shutil
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from amplifier_web.consumer_bundles import MAX_MANIFEST_BYTES, TARGETS, _object, stage_archive

RECEIPT = "complete-hosts.json"


def sha(path):
    if path.is_symlink() or not path.is_file():
        raise ValueError("Release inputs must be regular files")
    with path.open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def identity(version, revision):
    if not re.fullmatch(r'\d+\.\d+\.\d+', version) or not re.fullmatch(r'[a-f0-9]{40}', revision):
        raise ValueError('Use the exact release version and source revision')


def selected_rows(value, version, revision):
    identity(version, revision)
    if (not isinstance(value, dict) or value.get('schemaVersion') != 1
            or value.get('version') != version or value.get('source') != revision):
        raise ValueError('Complete host selection differs from the release identity')
    rows = value.get('hosts')
    if not isinstance(rows, list) or not 1 <= len(rows) <= len(TARGETS):
        raise ValueError('Select a nonempty, bounded set of complete host payloads')
    seen = set()
    for row in rows:
        if not isinstance(row, dict) or row.get('target') not in TARGETS or row['target'] in seen:
            raise ValueError('Complete host targets must be supported and unique')
        seen.add(row['target'])
        for key in ('sha256', 'manifestSha256'):
            if not isinstance(row.get(key), str) or not re.fullmatch(r'[a-f0-9]{64}', row[key]):
                raise ValueError('Select both original complete host digests')
    return rows


def checked_payload(archive, *, row, version, revision, wheel_sha, temporary):
    staged = stage_archive(archive, temporary / 'payload', expected_archive_sha256=row['sha256'],
                           expected_sha256=row['manifestSha256'], target=row['target'])
    raw = (temporary / 'payload/bundle.json').read_bytes()
    manifest = json.loads(raw, object_pairs_hook=_object)
    wheels = [item for item in manifest.get('build_inputs', {}).get('wheels', [])
              if item.get('name') == 'amplifier-unified']
    if (staged['source'] != revision or staged['version'] != version
            or len(wheels) != 1 or wheels[0].get('version') != version
            or wheels[0].get('sha256') != wheel_sha):
        raise ValueError('Complete payload does not contain this release source and original wheel')
    return raw


def assemble(selection: Path, dist: Path, *, version: str, revision: str):
    """Add verified originals, with the receipt last; preserve existing artifacts."""
    selection, dist = selection.resolve(strict=True), dist.resolve(strict=True)
    if selection.stat().st_size > 64 * 1024:
        raise ValueError('Complete host selection is too large')
    value = json.loads(selection.read_bytes(), object_pairs_hook=_object)
    rows = selected_rows(value, version, revision)
    wheel = dist / f'amplifier_unified-{version}-py3-none-any.whl'
    wheel_sha = sha(wheel)
    if (dist / RECEIPT).exists():
        raise ValueError('A complete host selection already exists')
    created = []
    receipt = {'schemaVersion': 1, 'version': version, 'source': revision,
               'applicationWheelSha256': wheel_sha, 'hosts': [],
               'qualification': 'Original bytes and inventory only; native acceptance is separate'}
    try:
        for row in rows:
            name = f"amplifier-unified-{version}-{row['target']}"
            archive = Path(row['archive'])
            if not archive.is_absolute():
                archive = selection.parent / archive
            if archive.name != name + '.zip':
                raise ValueError('Select the canonical original host archive name')
            sha(archive)  # Reject links before copying; stage_archive checks the copied bytes.
            with tempfile.TemporaryDirectory(prefix='.release-host-', dir=dist.parent) as work:
                temporary = Path(work)
                copied = temporary / archive.name
                shutil.copyfile(archive, copied)
                raw = checked_payload(copied, row=row, version=version, revision=revision,
                                      wheel_sha=wheel_sha, temporary=temporary)
                manifest_name = name + '.manifest.json'
                for output, source in ((dist / archive.name, copied), (dist / manifest_name, None)):
                    with output.open('xb') as outgoing:
                        created.append(output)
                        if source is None:
                            outgoing.write(raw)
                        else:
                            with source.open('rb') as incoming:
                                shutil.copyfileobj(incoming, outgoing)
                receipt['hosts'].append({'target': row['target'], 'archive': archive.name,
                                        'manifest': manifest_name, 'sha256': row['sha256'],
                                        'manifestSha256': row['manifestSha256']})
        with (dist / RECEIPT).open('x') as stream:
            created.append(dist / RECEIPT)
            stream.write(json.dumps(receipt, indent=2) + '\n')
        return receipt
    except BaseException:
        for path in reversed(created):
            path.unlink()
        raise


def verify(dist: Path, *, version: str, revision: str, root: Path | None = None):
    """Recheck the handoff immediately before the canonical publisher uses it."""
    import zipfile
    path = dist / RECEIPT
    if not path.exists():
        return []
    sys.path.insert(0, str(ROOT / 'scripts'))
    from consumer_release_handoff import load, verify_delivery
    # This includes every target's original native proof, not just the small
    # host selection. Use the handoff owner's existing producer-receipt bound.
    value = load(path)
    rows = selected_rows(value, version, revision)
    wheel_sha = sha(dist / f'amplifier_unified-{version}-py3-none-any.whl')
    if value.get('applicationWheelSha256') != wheel_sha:
        raise ValueError('The qualified application wheel changed after host assembly')
    files = [path]
    for row in rows:
        name = f"amplifier-unified-{version}-{row['target']}"
        if row.get('archive') != name + '.zip' or row.get('manifest') != name + '.manifest.json':
            raise ValueError('Noncanonical complete host release name')
        archive, sidecar = dist / row['archive'], dist / row['manifest']
        if sha(archive) != row['sha256'] or sha(sidecar) != row['manifestSha256']:
            raise ValueError('Complete host bytes changed after assembly')
        if sidecar.stat().st_size > MAX_MANIFEST_BYTES:
            raise ValueError('Complete host manifest exceeds its bound')
        raw = sidecar.read_bytes()
        manifest = json.loads(raw, object_pairs_hook=_object)
        if (manifest.get('product') != 'amplifier-unified' or manifest.get('source') != revision
                or manifest.get('version') != version or manifest.get('target') != row['target']):
            raise ValueError('Complete host manifest identity changed')
        with zipfile.ZipFile(archive) as zipped:
            if zipped.namelist().count('bundle.json') != 1:
                raise ValueError('Complete archive has no unique manifest')
            if zipped.getinfo('bundle.json').file_size > MAX_MANIFEST_BYTES or zipped.read('bundle.json') != raw:
                raise ValueError('Complete archive differs from its manifest sidecar')
        files.extend((archive, sidecar))
    if 'nativeDelivery' in value:
        files.extend(verify_delivery(dist, value, root=ROOT if root is None else root))
    return files


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--selection', type=Path, required=True)
    parser.add_argument('--dist', type=Path, required=True)
    parser.add_argument('--version', required=True)
    parser.add_argument('--revision', required=True)
    args = parser.parse_args()
    print(json.dumps(assemble(args.selection, args.dist, version=args.version, revision=args.revision), indent=2))
