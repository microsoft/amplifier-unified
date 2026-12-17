"""Unit tests for scheduled zero-token Mac channel feed synchronization."""
from __future__ import annotations

import base64
import hashlib
import json
from pathlib import Path
import sys

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'scripts'))
import sync_mac_channel_feeds as sync  # noqa: E402


TAG = 'v0.1.29'
PREV_TAG = 'v0.1.28'


def digest(data: bytes) -> str:
    return 'sha256:' + hashlib.sha256(data).hexdigest()


def signed(content: bytes) -> bytes:
    signature = base64.b64encode(bytes(range(64)))
    return (
        content
        + b'<!-- sparkle-signatures:\nedSignature: '
        + signature
        + b'\nlength: '
        + str(len(content)).encode()
        + b'\n-->\n'
    )


def feed(name: str, version: str = '0.1.29', build: str = '30') -> bytes:
    target = sync.TARGETS[sync.FEEDS.index(name)]
    return signed(
        f'''<?xml version="1.0" encoding="UTF-8"?>
<rss xmlns:sparkle="http://www.andymatuschak.org/xml-namespaces/sparkle" version="2.0">
<channel><item><title>Amplifier — synthetic fixture</title>
<sparkle:shortVersionString>{version}</sparkle:shortVersionString>
<sparkle:version>{build}</sparkle:version>
<enclosure url="https://github.com/{sync.SOURCE_REPO}/releases/download/v{version}/Amplifier-macOS-full-{target}.zip" />
</item></channel></rss>
'''.encode()
    )


def release_payload(tag: str = TAG, version: str = '0.1.29', build: str = '30', *, draft: bool = False, prerelease: bool = False, include_feeds: bool = True) -> dict:
    assets = []
    if include_feeds:
        for index, name in enumerate(sync.FEEDS, start=1):
            data = feed(name, version=version, build=build)
            assets.append({'id': index, 'name': name, 'digest': digest(data)})
    return {'tag_name': tag, 'draft': draft, 'prerelease': prerelease, 'assets': assets}


class FakeGitHub:
    """In-memory GitHub Git Data API + Actions API for release-channels testing."""

    def __init__(self, initial_files: dict[str, bytes] | None = None, active_delivery_runs: list[dict] | None = None):
        self.blobs: dict[str, bytes] = {}
        self.trees: dict[str, dict[str, dict]] = {}
        self.commits: dict[str, dict] = {}
        self.refs: dict[str, str] = {}
        self.active_delivery_runs = active_delivery_runs or []
        self.calls: list[tuple] = []

        root_entries: dict[str, dict] = {}
        for path, raw in (initial_files or {}).items():
            sha = sync.git_blob_sha(raw)
            self.blobs[sha] = raw
            root_entries[path] = {'path': path, 'mode': '100644', 'type': 'blob', 'sha': sha}
        base_tree_sha = 't' * 40
        self.trees[base_tree_sha] = root_entries
        base_commit_sha = 'c' * 40
        self.commits[base_commit_sha] = {'sha': base_commit_sha, 'tree': {'sha': base_tree_sha}, 'parents': []}
        self.refs[sync.TARGET_BRANCH] = base_commit_sha

    def api(self, *args, payload=None):
        self.calls.append((args, payload))
        if args[0] != 'api':
            raise AssertionError(f'Unexpected gh command: {args}')
        if args[1] == '--method':
            method, path = args[2], args[3]
        else:
            method, path = 'GET', args[1]
        prefix = f'repos/{sync.TARGET_REPO}/'
        assert path.startswith(prefix), f'Unexpected API path: {path}'
        rel = path[len(prefix):]

        if method == 'GET' and rel == f'git/ref/heads/{sync.TARGET_BRANCH}':
            return {'object': {'sha': self.refs[sync.TARGET_BRANCH]}}
        if method == 'GET' and rel.startswith('git/commits/'):
            return self.commits[rel.split('/')[-1]]
        if method == 'GET' and rel.startswith('git/trees/') and rel.endswith('?recursive=1'):
            sha = rel.split('/')[-1].split('?')[0]
            return {'sha': sha, 'truncated': False, 'tree': list(self.trees[sha].values())}
        if method == 'GET' and rel.startswith('git/blobs/'):
            sha = rel.split('/')[-1]
            return {'sha': sha, 'encoding': 'base64', 'content': base64.b64encode(self.blobs[sha]).decode('ascii')}
        if method == 'GET' and rel.startswith(f'actions/workflows/{sync.DELIVERY_WORKFLOW}/runs'):
            return {'workflow_runs': self.active_delivery_runs}

        if method == 'POST' and rel == 'git/blobs':
            assert payload['encoding'] == 'base64'
            raw = base64.b64decode(payload['content'])
            sha = sync.git_blob_sha(raw)
            self.blobs[sha] = raw
            return {'sha': sha}
        if method == 'POST' and rel == 'git/trees':
            entries = dict(self.trees[payload['base_tree']])
            for item in payload['tree']:
                entries[item['path']] = dict(item)
            tree_sha = hashlib.sha1(json.dumps(sorted(entries.items())).encode()).hexdigest()
            self.trees[tree_sha] = entries
            return {'sha': tree_sha}
        if method == 'POST' and rel == 'git/commits':
            commit_sha = hashlib.sha1(json.dumps(payload, sort_keys=True).encode()).hexdigest()
            self.commits[commit_sha] = {
                'sha': commit_sha,
                'message': payload['message'],
                'tree': {'sha': payload['tree']},
                'parents': payload['parents'],
            }
            return {'sha': commit_sha}
        if method == 'PATCH' and rel == f'git/refs/heads/{sync.TARGET_BRANCH}':
            assert payload['force'] is False
            commit = self.commits[payload['sha']]
            if self.refs[sync.TARGET_BRANCH] not in commit['parents']:
                raise RuntimeError('Not a fast-forward update')
            self.refs[sync.TARGET_BRANCH] = payload['sha']
            return {'object': {'sha': payload['sha']}}

        raise AssertionError(f'Unhandled API request: {method} {rel}')


def test_verify_feed_enforces_digest_signature_version_build_and_enclosure():
    for name in sync.FEEDS:
        data = feed(name)
        assert sync.verify_feed(data, digest(data), TAG, name) == 30
        for bad_digest in ('', 'sha256:' + '0' * 64, 'sha512:' + 'a' * 64):
            with pytest.raises(ValueError, match='SHA-256'):
                sync.verify_feed(data, bad_digest, TAG, name)
        content = data.split(b'<!-- sparkle-signatures:')[0]
        for damaged in (content, data.replace(b'length: ', b'length: 1'), data + b'<!-- extra -->'):
            with pytest.raises(ValueError, match='sparkle-signatures'):
                sync.verify_feed(damaged, digest(damaged), TAG, name)
    with pytest.raises(ValueError, match='archive'):
        wrong_arch = feed(sync.FEEDS[1])
        sync.verify_feed(wrong_arch, digest(wrong_arch), TAG, sync.FEEDS[0])


def test_discover_release_skips_drafts_prereleases_and_non_full_releases():
    releases = [
        release_payload(tag='v0.1.32', version='0.1.32', build='33', draft=True),
        release_payload(tag='v0.1.31', version='0.1.31', build='32', prerelease=True),
        release_payload(tag='v0.1.30', version='0.1.30', build='31', include_feeds=False),
        release_payload(tag=TAG, version='0.1.29', build='30', include_feeds=True),
    ]
    chosen = sync.discover_release(api=lambda *a, **k: releases)
    assert chosen is not None and chosen['tag_name'] == TAG


def test_load_feeds_verifies_both_architectures_and_matching_build():
    rel = release_payload(TAG, '0.1.29', '30')
    raw_feeds = [feed(name, '0.1.29', '30') for name in sync.FEEDS]
    calls = iter(raw_feeds)
    tag, build, loaded = sync.load_feeds(rel, raw_api=lambda *a, **k: next(calls))
    assert tag == TAG and build == 30
    assert loaded == {name: feed(name, '0.1.29', '30') for name in sync.FEEDS}

    mismatched_assets = [
        {'id': 1, 'name': sync.FEEDS[0], 'digest': digest(feed(sync.FEEDS[0], '0.1.29', '30'))},
        {'id': 2, 'name': sync.FEEDS[1], 'digest': digest(feed(sync.FEEDS[1], '0.1.29', '31'))},
    ]
    bad_rel = {'tag_name': TAG, 'draft': False, 'prerelease': False, 'assets': mismatched_assets}
    bad_calls = iter([feed(sync.FEEDS[0], '0.1.29', '30'), feed(sync.FEEDS[1], '0.1.29', '31')])
    with pytest.raises(ValueError, match='same native build'):
        sync.load_feeds(bad_rel, raw_api=lambda *a, **k: next(bad_calls))


def test_publish_feeds_writes_exact_bytes_preserves_other_files_and_is_idempotent():
    prev_files = {'channels.json': b'{"channels":{}}\n'}
    for channel in sync.CHANNELS:
        for name in sync.FEEDS:
            prev_files[f'macos/{channel}/{name}'] = feed(name, version='0.1.28', build='29')
    gh = FakeGitHub(initial_files=prev_files)
    new_feeds = {name: feed(name, version='0.1.29', build='30') for name in sync.FEEDS}

    result = sync.publish_feeds(new_feeds, TAG, 30, api=gh.api)
    assert result['status'] == 'published'
    head = gh.refs[sync.TARGET_BRANCH]
    assert result['commit'] == head
    assert gh.commits[head]['message'] == 'Publish signed Mac 0.1.29 update feeds'
    tree = gh.trees[gh.commits[head]['tree']['sha']]
    assert gh.blobs[tree['channels.json']['sha']] == b'{"channels":{}}\n'
    for channel in sync.CHANNELS:
        for name, expected in new_feeds.items():
            assert gh.blobs[tree[f'macos/{channel}/{name}']['sha']] == expected

    # Second run with identical feeds performs zero writes.
    gh.calls.clear()
    second = sync.publish_feeds(new_feeds, TAG, 30, api=gh.api)
    assert second['status'] == 'up_to_date'
    assert gh.refs[sync.TARGET_BRANCH] == head
    assert not any('--method' in args for args, _ in gh.calls)


def test_publish_feeds_refuses_downgrade_or_mutated_same_build():
    current_files = {
        f'macos/{channel}/{name}': feed(name, version='0.1.29', build='30')
        for channel in sync.CHANNELS
        for name in sync.FEEDS
    }
    gh = FakeGitHub(initial_files=current_files)
    before = gh.refs[sync.TARGET_BRANCH]

    for bad_version, bad_build in (('0.1.28', 29), ('0.1.29', 30)):
        mutated = {
            name: feed(name, version=bad_version, build=str(bad_build)).replace(b'synthetic', b'mutated')
            for name in sync.FEEDS
        }
        # Re-sign only to isolate the monotonic build guard.
        mutated = {name: signed(data.split(b'<!-- sparkle-signatures:')[0]) for name, data in mutated.items()}
        with pytest.raises(ValueError, match='backward or changed same-build'):
            sync.publish_feeds(mutated, f'v{bad_version}', bad_build, api=gh.api)
        assert gh.refs[sync.TARGET_BRANCH] == before


def test_publish_feeds_defers_when_application_delivery_is_active():
    prev_files = {
        f'macos/{channel}/{name}': feed(name, version='0.1.28', build='29')
        for channel in sync.CHANNELS
        for name in sync.FEEDS
    }
    gh = FakeGitHub(initial_files=prev_files, active_delivery_runs=[{'id': 999, 'status': 'in_progress'}])
    before = gh.refs[sync.TARGET_BRANCH]
    new_feeds = {name: feed(name, version='0.1.29', build='30') for name in sync.FEEDS}

    result = sync.publish_feeds(new_feeds, TAG, 30, api=gh.api)
    assert result['status'] == 'deferred_delivery_active'
    assert result['activeDeliveryRuns'] == [999]
    assert gh.refs[sync.TARGET_BRANCH] == before
    assert not any('--method' in args for args, _ in gh.calls)


def test_dry_run_validates_without_writing():
    prev_files = {
        f'macos/{channel}/{name}': feed(name, version='0.1.28', build='29')
        for channel in sync.CHANNELS
        for name in sync.FEEDS
    }
    gh = FakeGitHub(initial_files=prev_files)
    new_feeds = {name: feed(name, version='0.1.29', build='30') for name in sync.FEEDS}

    result = sync.publish_feeds(new_feeds, TAG, 30, dry_run=True, api=gh.api)
    assert result['status'] == 'dry_run_update_available'
    assert len(result['changedPaths']) == 6
    assert not any('--method' in args for args, _ in gh.calls)


def test_workflow_uses_zero_pat_pinned_actions_and_safe_concurrency():
    workflow = yaml.safe_load((ROOT / '.github/workflows/sync-mac-channel-feeds.yml').read_text())
    triggers = workflow.get('on') or workflow.get(True)
    assert 'schedule' in triggers and 'workflow_dispatch' in triggers and 'pull_request' in triggers
    assert workflow['permissions'] == {'contents': 'read'}
    assert 'application-delivery' not in str(workflow['concurrency']['group'])

    sync_job = workflow['jobs']['sync']
    assert sync_job['permissions'] == {'contents': 'write', 'actions': 'read'}
    assert "github.repository == 'microsoft/amplifier-unified'" in sync_job['if']
    assert "github.ref == 'refs/heads/main'" in sync_job['if']
    raw = (ROOT / '.github/workflows/sync-mac-channel-feeds.yml').read_text()
    assert 'RELEASE_CHANNELS_TOKEN' not in raw
    assert 'secrets.' not in raw
    assert "inputs.channels || 'experimental'" in raw
    for job in workflow['jobs'].values():
        for step in job['steps']:
            uses = step.get('uses')
            if uses:
                _, ref = uses.split('@', 1)
                assert len(ref) == 40 and all(ch in '0123456789abcdef' for ch in ref)
            if uses and uses.startswith('actions/checkout@'):
                assert step['with']['persist-credentials'] is False


def _thin_feed(name: str, version: str = '0.1.30', build: str = '31') -> bytes:
    return signed(
        f'''<?xml version="1.0" encoding="UTF-8"?>
<rss xmlns:sparkle="http://www.andymatuschak.org/xml-namespaces/sparkle" version="2.0">
<channel><item><title>Amplifier — synthetic thin fixture</title>
<sparkle:shortVersionString>{version}</sparkle:shortVersionString>
<sparkle:version>{build}</sparkle:version>
<enclosure url="https://github.com/{sync.SOURCE_REPO}/releases/download/v{version}/Amplifier-macOS-thin.zip" />
</item></channel></rss>
'''.encode()
    )


def test_verify_feed_accepts_universal_thin_zip_and_blocks_fat_over_thin():
    for name in sync.FEEDS:
        data = _thin_feed(name, version='0.1.30', build='31')
        assert sync.verify_feed(data, digest(data), 'v0.1.30', name) == 31

    prev_thin = {
        f'macos/experimental/{name}': _thin_feed(name, version='0.1.30', build='31')
        for name in sync.FEEDS
    }
    gh = FakeGitHub(initial_files=prev_thin)
    fat_next = {name: feed(name, version='0.1.31', build='32') for name in sync.FEEDS}
    with pytest.raises(ValueError, match='refusing to replace a thin Mac feed'):
        sync.publish_feeds(fat_next, 'v0.1.31', 32, selected_channels=('experimental',), api=gh.api)

    thin_next = {name: _thin_feed(name, version='0.1.31', build='32') for name in sync.FEEDS}
    result = sync.publish_feeds(thin_next, 'v0.1.31', 32, selected_channels=('experimental',), api=gh.api)
    assert result['status'] == 'published'


def _mac_receipt(version: str = '0.1.33', *, sha_char: str = 'a', size: int = 155_319_774, notarized: bool = True) -> dict:
    return {
        'schemaVersion': 1,
        'kind': 'thin-shell-build',
        'product': 'amplifier-client-macos',
        'version': version,
        'source': sha_char * 40,
        'manifestSha256': sha_char * 64,
        'packageKind': 'macos-universal-thin-dmg',
        'notarized': notarized,
        'installer': {
            'filename': sync.THIN_DMG,
            'sha256': sha_char * 64,
            'size': size,
        },
    }


def test_load_shell_receipt_verifies_digest_and_dmg_binding():
    receipt = _mac_receipt('0.1.33', sha_char='b', size=155_319_774)
    raw = json.dumps(receipt).encode('utf-8')
    release = {
        'tag_name': 'v0.1.33',
        'draft': False,
        'prerelease': False,
        'assets': [
            {'id': 10, 'name': sync.SHELL_RECEIPT, 'digest': digest(raw)},
            {'id': 11, 'name': sync.THIN_DMG, 'size': 155_319_774, 'digest': 'sha256:' + ('b' * 64)},
        ],
    }
    loaded = sync.load_shell_receipt(release, raw_api=lambda *a, **kw: raw)
    assert loaded['version'] == '0.1.33'
    assert loaded['installer']['url'] == f'https://github.com/{sync.SOURCE_REPO}/releases/download/v0.1.33/{sync.THIN_DMG}'
    assert loaded['installer']['size'] == 155_319_774

    # Mismatched DMG digest must fail closed.
    bad_release = {**release, 'assets': [release['assets'][0], {**release['assets'][1], 'digest': 'sha256:' + ('0' * 64)}]}
    with pytest.raises(ValueError, match='SHA-256'):
        sync.load_shell_receipt(bad_release, raw_api=lambda *a, **kw: raw)

    # Unnotarized receipt must fail closed.
    unnotarized = json.dumps(_mac_receipt('0.1.33', notarized=False)).encode('utf-8')
    unnotarized_rel = {**release, 'assets': [{'id': 10, 'name': sync.SHELL_RECEIPT, 'digest': digest(unnotarized)}, release['assets'][1]]}
    with pytest.raises(ValueError, match='unnotarized'):
        sync.load_shell_receipt(unnotarized_rel, raw_api=lambda *a, **kw: unnotarized)


def test_publish_feeds_atomically_syncs_shells_json_and_self_heals_drift():
    import publish_shells

    # Seed shells.json at v0.1.31 (seq 3) plus an existing Windows entry that must be preserved.
    base_shells = publish_shells.empty_catalog()
    base_shells = publish_shells.apply_shell_update(
        base_shells,
        targets=['windows-x86_64'],
        selected_channels=['experimental', 'preview', 'recommended'],
        version='0.1.0-preview.5',
        source='9' * 40,
        manifest_sha256='8' * 64,
        package_kind='windows-inno-thin-installer',
        installer={
            'url': 'https://github.com/microsoft/amplifier/releases/download/v1.0.1/AmplifierSetup-1.0.1-windows-x86_64.exe',
            'sha256': '7' * 64,
            'size': 202_000_000,
        },
        preview=False,
    )
    for target, preview in (('darwin-aarch64', False), ('darwin-x86_64', True)):
        base_shells = publish_shells.apply_shell_update(
            base_shells,
            targets=[target],
            selected_channels=['experimental', 'preview', 'recommended'],
            version='0.1.31',
            source='1' * 40,
            manifest_sha256='2' * 64,
            package_kind='macos-universal-thin-dmg',
            installer={
                'url': f'https://github.com/{sync.SOURCE_REPO}/releases/download/v0.1.31/{sync.THIN_DMG}',
                'sha256': '3' * 64,
                'size': 155_001_313,
            },
            preview=preview,
        )

    # Simulate today's drift: Sparkle experimental is ALREADY on v0.1.33, while shells.json is still on v0.1.31.
    initial = {
        sync.SHELLS_PATH: publish_shells.encoded(base_shells),
        **{f'macos/experimental/{name}': _thin_feed(name, version='0.1.33', build='34') for name in sync.FEEDS},
        **{f'macos/{ch}/{name}': _thin_feed(name, version='0.1.31', build='32') for ch in ('preview', 'recommended') for name in sync.FEEDS},
    }
    gh = FakeGitHub(initial_files=initial)
    incoming_feeds = {name: _thin_feed(name, version='0.1.33', build='34') for name in sync.FEEDS}
    receipt = {
        'version': '0.1.33',
        'source': 'b' * 40,
        'manifestSha256': 'c' * 64,
        'packageKind': 'macos-universal-thin-dmg',
        'installer': {
            'url': f'https://github.com/{sync.SOURCE_REPO}/releases/download/v0.1.33/{sync.THIN_DMG}',
            'sha256': 'd' * 64,
            'size': 155_319_774,
        },
    }

    # 1. Self-heal experimental shells.json even though Sparkle experimental was already on 0.1.33.
    healed = sync.publish_feeds(incoming_feeds, 'v0.1.33', 34, shell_receipt=receipt, selected_channels=('experimental',), api=gh.api)
    assert healed['status'] == 'published'
    assert healed['changedPaths'] == [sync.SHELLS_PATH]
    tree_after = gh.trees[gh.commits[healed['commit']]['tree']['sha']]
    shells_after = json.loads(gh.blobs[tree_after[sync.SHELLS_PATH]['sha']].decode('utf-8'))
    assert shells_after['channels']['experimental']['darwin-aarch64']['version'] == '0.1.33'
    assert shells_after['channels']['experimental']['darwin-aarch64'].get('preview', False) is False
    assert shells_after['channels']['experimental']['darwin-x86_64']['preview'] is True
    assert shells_after['channels']['recommended']['darwin-aarch64']['version'] == '0.1.31'
    assert shells_after['channels']['recommended']['windows-x86_64']['version'] == '0.1.0-preview.5'
    exp_seq = shells_after['channels']['experimental']['darwin-aarch64']['sequence']

    # 2. Promote experimental -> preview,recommended in one command: updates Sparkle + shells.json atomically and preserves seq.
    promoted = sync.publish_feeds(
        incoming_feeds,
        'v0.1.33',
        34,
        shell_receipt=receipt,
        selected_channels=('experimental', 'preview', 'recommended'),
        api=gh.api,
    )
    assert promoted['status'] == 'published'
    assert sync.SHELLS_PATH in promoted['changedPaths']
    assert 'macos/recommended/appcast-full-darwin-aarch64.xml' in promoted['changedPaths']
    tree_final = gh.trees[gh.commits[promoted['commit']]['tree']['sha']]
    shells_final = json.loads(gh.blobs[tree_final[sync.SHELLS_PATH]['sha']].decode('utf-8'))
    for ch in ('experimental', 'preview', 'recommended'):
        assert shells_final['channels'][ch]['darwin-aarch64']['version'] == '0.1.33'
        assert shells_final['channels'][ch]['darwin-aarch64']['sequence'] == exp_seq
        assert shells_final['channels'][ch]['darwin-x86_64']['sequence'] == exp_seq
        assert shells_final['channels'][ch]['darwin-x86_64']['preview'] is True
