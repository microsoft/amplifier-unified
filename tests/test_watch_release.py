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


def _all_targets_map(tag: str) -> dict[str, dict]:
    return {
        target: {'url': f'https://github.com/microsoft/amplifier-unified/releases/download/{tag}/amplifier-release-{tag[1:]}-{target}-1.json'}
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
