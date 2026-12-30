"""Unit tests for scripts/watch_release.py durable change-only CI & release watcher."""
from __future__ import annotations

import base64
import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'scripts'))
import watch_release as wr  # noqa: E402


def test_watch_pr_emits_only_state_changes_and_exits_cleanly():
    sha = 'a' * 40
    tick = {'n': 0}

    def fake_api(path: str) -> dict:
        if path == 'pulls/42':
            return {'head': {'sha': sha}, 'html_url': 'https://example/pull/42'}
        if path == f'commits/{sha}/check-runs?per_page=100':
            tick['n'] += 1
            if tick['n'] <= 2:
                return {'check_runs': [{'name': 'Fast release checks', 'status': 'in_progress', 'conclusion': None}]}
            return {'check_runs': [{'name': 'Fast release checks', 'status': 'completed', 'conclusion': 'success'}]}
        if path == f'commits/{sha}/status':
            return {'statuses': [{'context': 'license/cla', 'state': 'success'}]}
        raise AssertionError(path)

    events: list[dict] = []
    res = wr.watch_pr(42, interval=1.0, timeout=60.0, api=fake_api, sleep=lambda _: None, emit=events.append)
    assert res['ok'] is True
    assert res['passed'] == ['Fast release checks', 'license/cla']
    # Two polls in_progress must emit only ONE check_update for Fast release checks before completion.
    fast_updates = [e for e in events if e.get('event') == 'check_update' and e.get('name') == 'Fast release checks']
    assert len(fast_updates) == 2
    assert [e['status'] for e in fast_updates] == ['in_progress', 'completed']


def test_watch_run_tracks_job_transitions_and_reports_failed_jobs():
    polls = {'n': 0}

    def fake_api(path: str) -> dict:
        if path == 'actions/runs/900':
            polls['n'] += 1
            if polls['n'] == 1:
                return {'name': 'Verify thin shells', 'status': 'in_progress', 'conclusion': None, 'html_url': 'https://example/runs/900'}
            return {'name': 'Verify thin shells', 'status': 'completed', 'conclusion': 'failure', 'html_url': 'https://example/runs/900'}
        if path == 'actions/runs/900/jobs?per_page=100':
            if polls['n'] == 1:
                return {'jobs': [{'name': 'ubuntu', 'status': 'completed', 'conclusion': 'success'}, {'name': 'windows', 'status': 'in_progress', 'conclusion': None}]}
            return {'jobs': [{'name': 'ubuntu', 'status': 'completed', 'conclusion': 'success'}, {'name': 'windows', 'status': 'completed', 'conclusion': 'failure'}]}
        raise AssertionError(path)

    events: list[dict] = []
    res = wr.watch_run(900, interval=1.0, timeout=60.0, api=fake_api, sleep=lambda _: None, emit=events.append)
    assert res['ok'] is False
    assert res['failedJobs'] == ['windows']
    assert any(e.get('event') == 'job_update' and e.get('job') == 'windows' and e.get('conclusion') == 'failure' for e in events)


def _make_target_artifact(tag: str, target: str, *, repo: str = wr.DEFAULT_REPO, sha256: str | None = None, size: int = 1024) -> dict:
    return {
        'url': f'https://github.com/{repo}/releases/download/{tag}/amplifier-release-{tag[1:]}-{target}-1.json',
        'sha256': sha256 if sha256 is not None else ('a' * 64),
        'size': size,
    }


def _all_targets_map(tag: str, *, repo: str = wr.DEFAULT_REPO) -> dict[str, dict]:
    return {
        target: _make_target_artifact(tag, target, repo=repo)
        for target in wr.DEFAULT_DECLARED_TARGETS
    }


def _make_release_api(sha: str, channels_fn):
    tick = {'n': 0}

    def fake_api(path: str) -> dict:
        if path == 'git/ref/tags/v0.145.10':
            return {'object': {'type': 'commit', 'sha': sha}}
        if path == 'actions/workflows/release.yml/runs?per_page=15':
            tick['n'] += 1
            return {'workflow_runs': [{'id': 1, 'head_sha': sha, 'status': 'completed', 'conclusion': 'success', 'html_url': 'https://example/1'}]}
        if path == 'actions/workflows/post-release.yml/runs?per_page=15':
            st = 'in_progress' if tick['n'] == 1 else 'completed'
            return {'workflow_runs': [{'id': 2, 'head_sha': sha, 'status': st, 'conclusion': None if st == 'in_progress' else 'success', 'html_url': 'https://example/2'}]}
        if path == 'actions/workflows/release-delivery.yml/runs?per_page=15':
            if tick['n'] == 1:
                return {'workflow_runs': []}
            return {'workflow_runs': [{'id': 3, 'head_sha': sha, 'status': 'completed', 'conclusion': 'success', 'html_url': 'https://example/3'}]}
        if path == 'contents/channels.json?ref=release-channels':
            doc = channels_fn()
            return {'content': base64.b64encode(json.dumps(doc).encode()).decode()}
        raise AssertionError(path)

    return fake_api


def test_watch_release_tracks_three_stage_chain_and_verifies_channels_json():
    sha = 'b' * 40
    channels_doc = {
        'channels': {
            'experimental': _all_targets_map('v0.145.10'),
            'preview': _all_targets_map('v0.145.9'),
            'recommended': _all_targets_map('v0.145.9'),
        }
    }
    now = [0.0]

    def fake_sleep(seconds: float) -> None:
        now[0] += max(seconds, 1.0)

    events: list[dict] = []
    res = wr.watch_release(
        '0.145.10',
        interval=5.0,
        timeout=60.0,
        api=_make_release_api(sha, lambda: channels_doc),
        sleep=fake_sleep,
        clock=lambda: now[0],
        emit=events.append,
    )
    assert res['ok'] is True
    assert res['tag'] == 'v0.145.10'
    assert res['channels']['verified'] is True
    assert res['channels']['channel'] == 'experimental'
    assert res['channels']['tags'] == ['v0.145.10']
    assert res['channels']['missingTargets'] == []
    assert res['channels']['malformedTargets'] == []
    assert res['channels']['recommendedTags'] == ['v0.145.9']
    assert res['channels']['channelTags']['experimental'] == ['v0.145.10']
    assert res['stages']['deliver']['runId'] == 3


def test_watch_release_retries_transient_channel_readback_within_deadline():
    sha = 'b' * 40
    reads = {'n': 0}
    now = [0.0]

    def channels_fn():
        reads['n'] += 1
        if reads['n'] == 1:
            raise RuntimeError('transient GitHub 502')
        if reads['n'] == 2:
            return {'channels': {'experimental': _all_targets_map('v0.145.9')}}
        return {'channels': {'experimental': _all_targets_map('v0.145.10')}}

    events: list[dict] = []
    res = wr.watch_release(
        '0.145.10',
        interval=5.0,
        timeout=60.0,
        api=_make_release_api(sha, channels_fn),
        sleep=lambda s: now.__setitem__(0, now[0] + max(s, 1.0)),
        clock=lambda: now[0],
        emit=events.append,
    )
    assert reads['n'] == 3
    assert res['ok'] is True
    assert res['channels']['verified'] is True
    assert any(e.get('event') == 'channels_update' and e.get('verified') is False for e in events)


def test_watch_release_channel_verification_failures_return_not_ok_and_nonzero_exit(monkeypatch):
    sha = 'b' * 40

    # 1. Wrong version on requested channel (recommended still at v0.145.9).
    wrong_ver_doc = {
        'channels': {
            'experimental': _all_targets_map('v0.145.10'),
            'recommended': _all_targets_map('v0.145.9'),
        }
    }
    now = [0.0]
    rec = wr.watch_release(
        '0.145.10',
        channel='recommended',
        interval=5.0,
        timeout=10.0,
        api=_make_release_api(sha, lambda: wrong_ver_doc),
        sleep=lambda s: now.__setitem__(0, now[0] + max(s, 1.0)),
        clock=lambda: now[0],
        emit=lambda _: None,
    )
    assert rec['ok'] is False
    assert rec['channels']['verified'] is False
    assert rec['channels']['tags'] == ['v0.145.9']

    # 2. Missing declared target (only 5 of 6 targets present).
    partial_targets = _all_targets_map('v0.145.10')
    del partial_targets['windows-aarch64']
    partial_doc = {'channels': {'experimental': partial_targets}}
    now = [0.0]
    partial = wr.watch_release(
        '0.145.10',
        interval=5.0,
        timeout=10.0,
        api=_make_release_api(sha, lambda: partial_doc),
        sleep=lambda s: now.__setitem__(0, now[0] + max(s, 1.0)),
        clock=lambda: now[0],
        emit=lambda _: None,
    )
    assert partial['ok'] is False
    assert partial['channels']['verified'] is False
    assert partial['channels']['missingTargets'] == ['windows-aarch64']

    # 3. Malformed target entry must never be skipped; CLI main() exits non-zero.
    malformed_targets = _all_targets_map('v0.145.10')
    malformed_targets['darwin-x86_64'] = {'url': 'https://example.invalid/no-download-segment'}
    malformed_doc = {'channels': {'experimental': malformed_targets}}
    now = [0.0]
    malformed = wr.watch_release(
        '0.145.10',
        interval=5.0,
        timeout=10.0,
        api=_make_release_api(sha, lambda: malformed_doc),
        sleep=lambda s: now.__setitem__(0, now[0] + max(s, 1.0)),
        clock=lambda: now[0],
        emit=lambda _: None,
    )
    assert malformed['ok'] is False
    assert malformed['channels']['verified'] is False
    assert malformed['channels']['malformedTargets'] == ['darwin-x86_64']

    # Verify CLI exit code is 1 when channel verification fails.
    now = [0.0]
    monkeypatch.setattr(wr, 'gh_api_json', lambda path, repo=wr.DEFAULT_REPO: _make_release_api(sha, lambda: malformed_doc)(path))
    monkeypatch.setattr(wr.time, 'sleep', lambda s: now.__setitem__(0, now[0] + max(s, 1.0)))
    monkeypatch.setattr(wr.time, 'monotonic', lambda: now[0])
    assert wr.main(['release', '0.145.10', '--interval', '5', '--timeout', '10']) == 1


def _run_experimental_channel_check(sha: str, entries: dict, *, repo: str = wr.DEFAULT_REPO) -> dict:
    doc = {'channels': {'experimental': entries}}
    now = [0.0]
    return wr.watch_release(
        '0.145.10',
        repo=repo,
        interval=5.0,
        timeout=10.0,
        api=_make_release_api(sha, lambda: doc),
        sleep=lambda s: now.__setitem__(0, now[0] + max(s, 1.0)),
        clock=lambda: now[0],
        emit=lambda _: None,
    )


def test_watch_release_rejects_wrong_target_binding_and_wrong_repository(monkeypatch):
    sha = 'c' * 40

    # 1. Wrong target binding: all 6 targets point at darwin-aarch64's recipe.
    same_artifact = _make_target_artifact('v0.145.10', 'darwin-aarch64')
    all_same_platform = {target: dict(same_artifact) for target in wr.DEFAULT_DECLARED_TARGETS}
    res_binding = _run_experimental_channel_check(sha, all_same_platform)
    assert res_binding['ok'] is False
    assert res_binding['channels']['verified'] is False
    assert res_binding['channels']['malformedTargets'] == [
        t for t in wr.DEFAULT_DECLARED_TARGETS if t != 'darwin-aarch64'
    ]
    # CLI must also exit 1 for wrong target binding.
    now = [0.0]
    monkeypatch.setattr(
        wr,
        'gh_api_json',
        lambda path, repo=wr.DEFAULT_REPO: _make_release_api(
            sha, lambda: {'channels': {'experimental': all_same_platform}}
        )(path),
    )
    monkeypatch.setattr(wr.time, 'sleep', lambda s: now.__setitem__(0, now[0] + max(s, 1.0)))
    monkeypatch.setattr(wr.time, 'monotonic', lambda: now[0])
    assert wr.main(['release', '0.145.10', '--interval', '5', '--timeout', '10']) == 1

    # 2. Wrong repository in artifact URL (fork/spoofed repo).
    wrong_repo = _all_targets_map('v0.145.10')
    wrong_repo['linux-x86_64'] = _make_target_artifact('v0.145.10', 'linux-x86_64', repo='evil/amplifier-unified')
    res_wrong_repo = _run_experimental_channel_check(sha, wrong_repo)
    assert res_wrong_repo['ok'] is False
    assert res_wrong_repo['channels']['verified'] is False
    assert res_wrong_repo['channels']['malformedTargets'] == ['linux-x86_64']

    # Also fails when watch_release is configured for a different expected repo.
    res_repo_mismatch = _run_experimental_channel_check(
        sha, _all_targets_map('v0.145.10'), repo='other/amplifier-unified'
    )
    assert res_repo_mismatch['ok'] is False
    assert res_repo_mismatch['channels']['verified'] is False
    assert res_repo_mismatch['channels']['malformedTargets'] == list(wr.DEFAULT_DECLARED_TARGETS)


def test_watch_release_rejects_malformed_artifacts_and_invalid_sha256_or_size():
    sha = 'd' * 40

    # Malformed artifacts: missing sha256/size, extra keys, noncanonical filename, tag/version mismatch.
    missing_fields = _all_targets_map('v0.145.10')
    missing_fields['windows-x86_64'] = {'url': missing_fields['windows-x86_64']['url']}
    res_missing_fields = _run_experimental_channel_check(sha, missing_fields)
    assert res_missing_fields['ok'] is False
    assert res_missing_fields['channels']['verified'] is False
    assert res_missing_fields['channels']['malformedTargets'] == ['windows-x86_64']

    extra_key = _all_targets_map('v0.145.10')
    extra_key['linux-aarch64'] = {**extra_key['linux-aarch64'], 'extra': True}
    res_extra_key = _run_experimental_channel_check(sha, extra_key)
    assert res_extra_key['ok'] is False
    assert res_extra_key['channels']['malformedTargets'] == ['linux-aarch64']

    noncanonical_name = _all_targets_map('v0.145.10')
    noncanonical_name['darwin-x86_64'] = {
        'url': 'https://github.com/microsoft/amplifier-unified/releases/download/v0.145.10/not-a-recipe.json',
        'sha256': 'a' * 64,
        'size': 512,
    }
    res_noncanonical = _run_experimental_channel_check(sha, noncanonical_name)
    assert res_noncanonical['ok'] is False
    assert res_noncanonical['channels']['malformedTargets'] == ['darwin-x86_64']

    tag_version_mismatch = _all_targets_map('v0.145.10')
    tag_version_mismatch['windows-aarch64'] = {
        'url': 'https://github.com/microsoft/amplifier-unified/releases/download/v0.145.10/amplifier-release-0.145.9-windows-aarch64-1.json',
        'sha256': 'a' * 64,
        'size': 512,
    }
    res_tag_mismatch = _run_experimental_channel_check(sha, tag_version_mismatch)
    assert res_tag_mismatch['ok'] is False
    assert res_tag_mismatch['channels']['malformedTargets'] == ['windows-aarch64']

    # Invalid sha256 (wrong length, uppercase, non-hex, empty).
    for bad_sha in ('short', 'A' * 64, 'g' * 64, ''):
        bad_sha_map = _all_targets_map('v0.145.10')
        bad_sha_map['darwin-aarch64'] = _make_target_artifact('v0.145.10', 'darwin-aarch64', sha256=bad_sha)
        res_sha = _run_experimental_channel_check(sha, bad_sha_map)
        assert res_sha['ok'] is False
        assert res_sha['channels']['verified'] is False
        assert res_sha['channels']['malformedTargets'] == ['darwin-aarch64']

    # Invalid size (zero, negative, bool, string, oversized).
    for bad_size in (0, -10, True, '1024', wr.channels.MAX_METADATA + 1):
        bad_size_map = _all_targets_map('v0.145.10')
        bad_size_map['linux-x86_64'] = {
            **_make_target_artifact('v0.145.10', 'linux-x86_64'),
            'size': bad_size,
        }
        res_size = _run_experimental_channel_check(sha, bad_size_map)
        assert res_size['ok'] is False
        assert res_size['channels']['verified'] is False
        assert res_size['channels']['malformedTargets'] == ['linux-x86_64']
