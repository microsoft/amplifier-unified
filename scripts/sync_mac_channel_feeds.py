#!/usr/bin/env python3
"""Sync original signed full-Mac Sparkle feeds into the release-channels branch.

Pulls published stable releases from microsoft/amplifier-client-macos using only
public GitHub release metadata/assets and updates microsoft/amplifier-unified's
release-channels branch via the GitHub Git Data API (no cross-repo PAT needed).

Remote inputs are bound to GitHub Release asset digests and checked for a valid
Sparkle signature block, exact version/build/architecture enclosure URL, and
strictly monotonic build progression. Bytes are uploaded as base64 Git blobs so
signed feed bytes are preserved verbatim.
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import xml.etree.ElementTree as ET


SOURCE_REPO = 'microsoft/amplifier-client-macos'
TARGET_REPO = 'microsoft/amplifier-unified'
TARGET_BRANCH = 'release-channels'
DELIVERY_WORKFLOW = 'release-delivery.yml'
CHANNELS = ('experimental', 'preview', 'recommended')
TARGETS = ('darwin-aarch64', 'darwin-x86_64')
FEEDS = tuple(f'appcast-full-{target}.xml' for target in TARGETS)
SHELL_RECEIPT = 'shell-build-receipt.json'
SHELLS_PATH = 'shells.json'
THIN_DMG = 'Amplifier-macOS-thin.dmg'
SPARKLE = '{http://www.andymatuschak.org/xml-namespaces/sparkle}'
TAG_RE = re.compile(r'v[0-9]+\.[0-9]+\.[0-9]+')
SIGNATURE_RE = re.compile(
    rb'<!-- sparkle-signatures:\nedSignature: ([A-Za-z0-9+/=]+)\nlength: ([0-9]+)\n-->\n?\Z'
)
ACTIVE_RUN_STATUSES = frozenset({'queued', 'in_progress', 'waiting', 'pending', 'requested'})


def version(tag: str) -> str:
    if not isinstance(tag, str) or not TAG_RE.fullmatch(tag):
        raise ValueError('Select a stable release tag, such as v0.1.29')
    return tag[1:]


def channels_arg(value: str) -> list[str]:
    selected = value.split(',')
    if not selected or len(set(selected)) != len(selected) or any(c not in CHANNELS for c in selected):
        raise argparse.ArgumentTypeError('Select distinct channels from ' + ','.join(CHANNELS))
    return selected


def repository_arg(value: str) -> str:
    if not re.fullmatch(r'[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+', value):
        raise argparse.ArgumentTypeError('Expected a GitHub owner/repository')
    return value


def git_blob_sha(data: bytes) -> str:
    return hashlib.sha1(f'blob {len(data)}\0'.encode('ascii') + data).hexdigest()


def verify_feed(data: bytes, expected_digest: str, tag: str, name: str, repo: str = SOURCE_REPO) -> int:
    """Return the native build only after digest, identity and signature-block checks."""
    release_version = version(tag)
    if (
        not isinstance(expected_digest, str)
        or not re.fullmatch(r'sha256:[a-f0-9]{64}', expected_digest)
        or 'sha256:' + hashlib.sha256(data).hexdigest() != expected_digest
    ):
        raise ValueError(f'{name}: SHA-256 digest mismatch or missing digest')
    signature = SIGNATURE_RE.search(data)
    if (
        data.count(b'<!-- sparkle-signatures:') != 1
        or signature is None
        or int(signature[2]) != signature.start()
        or len(base64.b64decode(signature[1], validate=True)) != 64
    ):
        raise ValueError(f'{name}: missing or damaged sparkle-signatures block')
    root = ET.fromstring(data)
    items = root.findall('./channel/item')
    if len(items) != 1:
        raise ValueError(f'{name}: expected one full-app update')
    item = items[0]
    build = item.findtext(SPARKLE + 'version', '')
    if (
        len(item.findall(SPARKLE + 'shortVersionString')) != 1
        or item.findtext(SPARKLE + 'shortVersionString') != release_version
        or len(item.findall(SPARKLE + 'version')) != 1
        or not re.fullmatch('[1-9][0-9]*', build)
    ):
        raise ValueError(f'{name}: release version/build does not match {tag}')
    target = TARGETS[FEEDS.index(name)]
    enclosures = item.findall('enclosure')
    allowed_urls = {
        f'https://github.com/{repo}/releases/download/{tag}/Amplifier-macOS-full-{target}.zip',
        f'https://github.com/{repo}/releases/download/{tag}/Amplifier-macOS-thin.zip',
    }
    if len(enclosures) != 1 or enclosures[0].get('url') not in allowed_urls:
        raise ValueError(f'{name}: archive must match this release and architecture')
    return int(build)


def gh_raw(*args: str, payload: dict | None = None) -> bytes:
    command = ['gh', *args]
    stdin_bytes = None
    if payload is not None:
        command += ['--input', '-']
        stdin_bytes = json.dumps(payload).encode('utf-8')
    return subprocess.check_output(command, input=stdin_bytes)


def gh_json(*args: str, payload: dict | None = None):
    return json.loads(gh_raw(*args, payload=payload).decode('utf-8'))


def _is_stable_full_mac_release(release: dict) -> bool:
    if not isinstance(release, dict):
        return False
    tag = release.get('tag_name', '')
    if not isinstance(tag, str) or not TAG_RE.fullmatch(tag):
        return False
    if release.get('draft') is not False or release.get('prerelease') is not False:
        return False
    assets = release.get('assets') or []
    asset_names = {asset.get('name') for asset in assets if isinstance(asset, dict)}
    return set(FEEDS).issubset(asset_names)


def discover_release(source_repo: str = SOURCE_REPO, tag: str | None = None, *, api=gh_json) -> dict | None:
    """Return the selected release metadata, or the newest stable full-Mac release."""
    if tag:
        version(tag)
        release = api('api', f'repos/{source_repo}/releases/tags/{tag}')
        if (
            release.get('tag_name') != tag
            or release.get('draft') is not False
            or release.get('prerelease') is not False
        ):
            raise ValueError('Expected the exact published stable release')
        return release
    releases = api('api', f'repos/{source_repo}/releases?per_page=20')
    if not isinstance(releases, list):
        raise ValueError('Unexpected releases response from GitHub API')
    for release in releases:
        if _is_stable_full_mac_release(release):
            return release
    return None


def load_feeds(release: dict, source_repo: str = SOURCE_REPO, *, raw_api=gh_raw) -> tuple[str, int, dict[str, bytes]]:
    """Download and cryptographically verify both full-Mac feed XML assets."""
    tag = release.get('tag_name', '')
    version(tag)
    if release.get('draft') is not False or release.get('prerelease') is not False:
        raise ValueError('Expected the exact published stable release')
    rows = release.get('assets') or []
    feeds: dict[str, bytes] = {}
    builds: set[int] = set()
    for name in FEEDS:
        matches = [asset for asset in rows if isinstance(asset, dict) and asset.get('name') == name]
        if len(matches) != 1 or type(matches[0].get('id')) is not int or matches[0]['id'] < 1:
            raise ValueError(f'{name}: expected one published asset')
        asset = matches[0]
        data = raw_api(
            'api',
            f'repos/{source_repo}/releases/assets/{asset["id"]}',
            '-H',
            'Accept: application/octet-stream',
        )
        build = verify_feed(data, asset.get('digest', ''), tag, name, source_repo)
        feeds[name] = data
        builds.add(build)
    if len(builds) != 1:
        raise ValueError('Both architectures must have the same native build')
    return tag, next(iter(builds)), feeds


def load_shell_receipt(release: dict, source_repo: str = SOURCE_REPO, *, raw_api=gh_raw) -> dict | None:
    """Download and verify shell-build-receipt.json when present on a thin Mac release."""
    rows = release.get('assets') or []
    matches = [a for a in rows if isinstance(a, dict) and a.get('name') == SHELL_RECEIPT]
    if not matches:
        return None
    if len(matches) != 1 or type(matches[0].get('id')) is not int or matches[0]['id'] < 1:
        raise ValueError(f'{SHELL_RECEIPT}: expected one published asset')
    asset = matches[0]
    raw = raw_api(
        'api',
        f'repos/{source_repo}/releases/assets/{asset["id"]}',
        '-H',
        'Accept: application/octet-stream',
    )
    expected_digest = asset.get('digest', '')
    if (
        not isinstance(expected_digest, str)
        or not re.fullmatch(r'sha256:[a-f0-9]{64}', expected_digest)
        or 'sha256:' + hashlib.sha256(raw).hexdigest() != expected_digest
    ):
        raise ValueError(f'{SHELL_RECEIPT}: SHA-256 digest mismatch or missing digest')

    receipt = json.loads(raw.decode('utf-8'))
    tag = release.get('tag_name', '')
    expected_version = version(tag)
    installer = receipt.get('installer') if isinstance(receipt, dict) else None
    if (
        not isinstance(receipt, dict)
        or receipt.get('kind') != 'thin-shell-build'
        or receipt.get('notarized') is not True
        or receipt.get('version') != expected_version
        or receipt.get('packageKind') != 'macos-universal-thin-dmg'
        or not isinstance(receipt.get('source'), str)
        or not re.fullmatch(r'[0-9a-f]{40}', receipt['source'])
        or not isinstance(receipt.get('manifestSha256'), str)
        or not re.fullmatch(r'[0-9a-f]{64}', receipt['manifestSha256'])
        or not isinstance(installer, dict)
        or installer.get('filename') != THIN_DMG
        or not isinstance(installer.get('sha256'), str)
        or not re.fullmatch(r'[0-9a-f]{64}', installer['sha256'])
        or type(installer.get('size')) is not int
        or installer['size'] < 1
    ):
        raise ValueError(f'{SHELL_RECEIPT}: invalid or unnotarized thin Mac shell receipt')

    dmg_matches = [a for a in rows if isinstance(a, dict) and a.get('name') == THIN_DMG]
    if len(dmg_matches) != 1:
        raise ValueError(f'{THIN_DMG}: expected one published asset matching {SHELL_RECEIPT}')
    dmg_asset = dmg_matches[0]
    if dmg_asset.get('size') != installer['size']:
        raise ValueError(f'{THIN_DMG}: release asset size does not match {SHELL_RECEIPT}')
    dmg_digest = dmg_asset.get('digest')
    if dmg_digest is not None and dmg_digest != 'sha256:' + installer['sha256']:
        raise ValueError(f'{THIN_DMG}: release asset SHA-256 does not match {SHELL_RECEIPT}')

    return {
        'version': expected_version,
        'source': receipt['source'],
        'manifestSha256': receipt['manifestSha256'],
        'packageKind': receipt['packageKind'],
        'installer': {
            'url': f'https://github.com/{source_repo}/releases/download/{tag}/{THIN_DMG}',
            'sha256': installer['sha256'],
            'size': installer['size'],
        },
    }


def _build_updated_shells(
    existing_entries: dict[str, dict],
    selected_channels: tuple[str, ...] | list[str],
    shell_receipt: dict,
    prefix: str,
    *,
    api,
) -> bytes | None:
    """Compute updated shells.json bytes for both Mac targets, or None if already up to date."""
    scripts_dir = str(Path(__file__).resolve().parent)
    if scripts_dir not in sys.path:
        sys.path.insert(0, scripts_dir)
    import publish_shells

    entry = existing_entries.get(SHELLS_PATH)
    if entry is None:
        current = publish_shells.empty_catalog()
    else:
        if entry.get('type') != 'blob' or entry.get('mode') == '120000':
            raise ValueError(f'{SHELLS_PATH}: must be a regular file, not {entry.get("type")}/{entry.get("mode")}')
        blob = api('api', f'{prefix}/git/blobs/{entry["sha"]}')
        if blob.get('encoding') != 'base64':
            raise ValueError(f'{SHELLS_PATH}: unexpected Git blob encoding {blob.get("encoding")!r}')
        current = json.loads(base64.b64decode(blob['content']).decode('utf-8'))

    updated = current
    for target, preview in (('darwin-aarch64', False), ('darwin-x86_64', True)):
        updated = publish_shells.apply_shell_update(
            updated,
            targets=[target],
            selected_channels=list(selected_channels),
            version=shell_receipt['version'],
            source=shell_receipt['source'],
            manifest_sha256=shell_receipt['manifestSha256'],
            package_kind=shell_receipt['packageKind'],
            installer=shell_receipt['installer'],
            preview=preview,
        )
    desired_bytes = publish_shells.encoded(updated)
    if entry is not None and entry.get('sha') == git_blob_sha(desired_bytes):
        return None
    return desired_bytes


def delivery_is_active(target_repo: str = TARGET_REPO, *, api=gh_json) -> list[int]:
    """Return active Deliver application release run IDs so we never race release-channels."""
    data = api('api', f'repos/{target_repo}/actions/workflows/{DELIVERY_WORKFLOW}/runs?per_page=10')
    runs = data.get('workflow_runs') if isinstance(data, dict) else []
    if not isinstance(runs, list):
        return []
    active = []
    for run in runs:
        if isinstance(run, dict) and run.get('status') in ACTIVE_RUN_STATUSES and isinstance(run.get('id'), int):
            active.append(run['id'])
    return active


def _is_thin_feed(data: bytes) -> bool:
    enclosure = ET.fromstring(data).find('./channel/item/enclosure')
    url = enclosure.get('url', '') if enclosure is not None else ''
    return url.endswith('/Amplifier-macOS-thin.zip')


def _diff_channel_feeds(
    existing_entries: dict[str, dict],
    desired_paths: list[tuple[str, str]],
    expected_shas: dict[str, str],
    incoming_build: int,
    prefix: str,
    *,
    incoming_feeds: dict[str, bytes] | None = None,
    api,
) -> list[tuple[str, str]]:
    """Return channel paths needing update after enforcing regular-file, monotonic-build, and no-fat-over-thin checks."""
    changed: list[tuple[str, str]] = []
    for path, name in desired_paths:
        entry = existing_entries.get(path)
        if entry is None:
            changed.append((path, name))
            continue
        if entry.get('type') != 'blob' or entry.get('mode') == '120000':
            raise ValueError(f'{path}: channel feed must be a regular file, not {entry.get("type")}/{entry.get("mode")}')
        if entry.get('sha') == expected_shas[name]:
            continue
        blob = api('api', f'{prefix}/git/blobs/{entry["sha"]}')
        if blob.get('encoding') != 'base64':
            raise ValueError(f'{path}: unexpected Git blob encoding {blob.get("encoding")!r}')
        previous_bytes = base64.b64decode(blob['content'])
        previous_build = ET.fromstring(previous_bytes).findtext('./channel/item/' + SPARKLE + 'version', '')
        if not previous_build.isdigit() or int(previous_build) >= incoming_build:
            raise ValueError(f'{path}: refusing a backward or changed same-build feed')
        if incoming_feeds and _is_thin_feed(previous_bytes) and not _is_thin_feed(incoming_feeds[name]):
            raise ValueError(f'{path}: refusing to replace a thin Mac feed with a legacy full feed')
        changed.append((path, name))
    return changed


def _commit_channel_feeds(
    blobs_by_name: dict[str, bytes],
    expected_shas: dict[str, str],
    desired_paths: list[tuple[str, str]],
    changed_paths: list[tuple[str, str]],
    release_version: str,
    prefix: str,
    branch: str,
    current_sha: str,
    base_tree_sha: str,
    *,
    api,
) -> str:
    """Upload base64 blobs, create one fast-forward commit, and read back both ref and tree."""
    changed_names = {name for _, name in changed_paths}
    uploaded_shas: dict[str, str] = {}
    for name, data in blobs_by_name.items():
        if name not in changed_names:
            continue
        blob_resp = api(
            'api',
            '--method',
            'POST',
            f'{prefix}/git/blobs',
            payload={'content': base64.b64encode(data).decode('ascii'), 'encoding': 'base64'},
        )
        if blob_resp.get('sha') != expected_shas[name]:
            raise ValueError(f'{name}: uploaded Git blob SHA mismatch; nothing was published')
        uploaded_shas[name] = blob_resp['sha']

    tree_entries = [
        {'path': path, 'mode': '100644', 'type': 'blob', 'sha': uploaded_shas[name]}
        for path, name in changed_paths
    ]
    new_tree_sha = api(
        'api',
        '--method',
        'POST',
        f'{prefix}/git/trees',
        payload={'base_tree': base_tree_sha, 'tree': tree_entries},
    )['sha']
    commit_sha = api(
        'api',
        '--method',
        'POST',
        f'{prefix}/git/commits',
        payload={
            'message': f'Publish signed Mac {release_version} update feeds',
            'tree': new_tree_sha,
            'parents': [current_sha],
        },
    )['sha']

    failure = None
    try:
        api(
            'api',
            '--method',
            'PATCH',
            f'{prefix}/git/refs/heads/{branch}',
            payload={'sha': commit_sha, 'force': False},
        )
    except Exception as error:  # noqa: BLE001 - inspect observed ref before reporting failure
        failure = error

    observed_sha = api('api', f'{prefix}/git/ref/heads/{branch}')['object']['sha']
    if observed_sha != commit_sha:
        raise RuntimeError(
            f'Fast-forward update of {branch} was not confirmed (expected {commit_sha}, observed {observed_sha}).'
        ) from failure

    verify_tree = api('api', f'{prefix}/git/trees/{new_tree_sha}?recursive=1')
    verify_entries = {entry['path']: entry for entry in verify_tree.get('tree', []) if isinstance(entry, dict)}
    for path, name in desired_paths:
        if (verify_entries.get(path) or {}).get('sha') != expected_shas[name]:
            raise RuntimeError(f'Post-publish verification failed for {path}')
    return commit_sha


def publish_feeds(
    feeds: dict[str, bytes],
    tag: str,
    incoming_build: int,
    *,
    shell_receipt: dict | None = None,
    target_repo: str = TARGET_REPO,
    branch: str = TARGET_BRANCH,
    selected_channels: tuple[str, ...] | list[str] = CHANNELS,
    dry_run: bool = False,
    api=gh_json,
) -> dict:
    """Atomically publish exact signed feed bytes (and shells.json when thin) via the GitHub Git Data API."""
    release_version = version(tag)
    if set(feeds) != set(FEEDS):
        raise ValueError('Both full-Mac feeds are required')
    channels_arg(','.join(selected_channels))
    if not re.fullmatch(r'[A-Za-z0-9._/-]+', branch) or '..' in branch or branch.startswith('/') or branch.endswith('/'):
        raise ValueError(f'Invalid target branch name: {branch}')

    prefix = f'repos/{target_repo}'
    current_sha = api('api', f'{prefix}/git/ref/heads/{branch}')['object']['sha']
    base_tree_sha = api('api', f'{prefix}/git/commits/{current_sha}')['tree']['sha']
    tree_resp = api('api', f'{prefix}/git/trees/{base_tree_sha}?recursive=1')
    if tree_resp.get('truncated'):
        raise RuntimeError(f'Git tree listing for {branch} was truncated; refusing partial inspection')
    existing_entries = {
        entry['path']: entry
        for entry in tree_resp.get('tree', [])
        if isinstance(entry, dict) and isinstance(entry.get('path'), str)
    }

    blobs_by_name = dict(feeds)
    expected_shas = {name: git_blob_sha(data) for name, data in blobs_by_name.items()}
    desired_paths = [(f'macos/{channel}/{name}', name) for channel in selected_channels for name in FEEDS]
    changed_paths = _diff_channel_feeds(
        existing_entries, desired_paths, expected_shas, incoming_build, prefix, incoming_feeds=feeds, api=api
    )

    if shell_receipt is not None:
        shells_bytes = _build_updated_shells(existing_entries, selected_channels, shell_receipt, prefix, api=api)
        if shells_bytes is not None:
            blobs_by_name[SHELLS_PATH] = shells_bytes
            expected_shas[SHELLS_PATH] = git_blob_sha(shells_bytes)
            desired_paths.append((SHELLS_PATH, SHELLS_PATH))
            changed_paths.append((SHELLS_PATH, SHELLS_PATH))

    if not changed_paths:
        return {
            'status': 'up_to_date',
            'tag': tag,
            'version': release_version,
            'build': incoming_build,
            'channels': list(selected_channels),
            'commit': current_sha,
        }

    if dry_run:
        return {
            'status': 'dry_run_update_available',
            'tag': tag,
            'version': release_version,
            'build': incoming_build,
            'channels': list(selected_channels),
            'changedPaths': [path for path, _ in changed_paths],
            'baseCommit': current_sha,
        }

    active_runs = delivery_is_active(target_repo, api=api)
    if active_runs:
        return {
            'status': 'deferred_delivery_active',
            'tag': tag,
            'version': release_version,
            'build': incoming_build,
            'activeDeliveryRuns': active_runs,
        }

    commit_sha = _commit_channel_feeds(
        blobs_by_name,
        expected_shas,
        desired_paths,
        changed_paths,
        release_version,
        prefix,
        branch,
        current_sha,
        base_tree_sha,
        api=api,
    )
    return {
        'status': 'published',
        'tag': tag,
        'version': release_version,
        'build': incoming_build,
        'channels': list(selected_channels),
        'changedPaths': [path for path, _ in changed_paths],
        'commit': commit_sha,
    }


def write_step_summary(result: dict) -> None:
    summary_path = os.environ.get('GITHUB_STEP_SUMMARY')
    if not summary_path:
        return
    status = result.get('status')
    lines = ['### Mac update feed sync']
    if status == 'no_release':
        lines.append('No published stable full-Mac release with signed feeds was found.')
    elif status == 'up_to_date':
        lines.append(
            f'Signed Mac feeds for `{result["tag"]}` (build `{result["build"]}`) are already up to date '
            f'on `{TARGET_BRANCH}` (`{result["commit"][:7]}`).'
        )
    elif status == 'published':
        lines.append(
            f'Published signed Mac feeds for `{result["tag"]}` (build `{result["build"]}`) to '
            f'{", ".join(result["channels"])} (`{result["commit"][:7]}`).'
        )
    elif status == 'deferred_delivery_active':
        lines.append(
            f'Deferred publishing `{result["tag"]}` because `Deliver application release` is currently active '
            f'(runs: {", ".join(str(r) for r in result["activeDeliveryRuns"])}). Will retry on the next run.'
        )
    elif status == 'dry_run_update_available':
        lines.append(
            f'Dry run validated `{result["tag"]}` (build `{result["build"]}`); '
            f'{len(result["changedPaths"])} channel feed files would be updated.'
        )
    with open(summary_path, 'a', encoding='utf-8') as handle:
        handle.write('\n'.join(lines) + '\n')


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--tag', default='', help='Optional exact Mac release tag (e.g. v0.1.29); defaults to latest')
    parser.add_argument('--channels', type=channels_arg, default=list(CHANNELS))
    parser.add_argument('--source-repo', type=repository_arg, default=SOURCE_REPO)
    parser.add_argument('--target-repo', type=repository_arg, default=TARGET_REPO)
    parser.add_argument('--target-branch', default=TARGET_BRANCH)
    parser.add_argument('--dry-run', action='store_true', help='Validate feeds and inspect target branch without writing')
    args = parser.parse_args(argv)

    tag_arg = args.tag.strip() or None
    release = discover_release(args.source_repo, tag=tag_arg)
    if release is None:
        result = {'status': 'no_release', 'sourceRepo': args.source_repo}
        print(json.dumps(result, indent=2))
        write_step_summary(result)
        return 0

    tag, build, feeds = load_feeds(release, args.source_repo)
    shell_receipt = load_shell_receipt(release, args.source_repo)
    result = publish_feeds(
        feeds,
        tag,
        build,
        shell_receipt=shell_receipt,
        target_repo=args.target_repo,
        branch=args.target_branch,
        selected_channels=args.channels,
        dry_run=args.dry_run,
    )
    print(json.dumps(result, indent=2))
    write_step_summary(result)
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
