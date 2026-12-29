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


def test_watch_release_tracks_three_stage_chain_and_verifies_channels_json():
    sha = 'b' * 40
    tick = {'n': 0}
    channels_doc = {
        'channels': {
            'experimental': {
                'linux-x86_64': {'url': 'https://github.com/microsoft/amplifier-unified/releases/download/v0.145.10/r.json'},
                'darwin-aarch64': {'url': 'https://github.com/microsoft/amplifier-unified/releases/download/v0.145.10/r2.json'},
            },
            'preview': {
                'linux-x86_64': {'url': 'https://github.com/microsoft/amplifier-unified/releases/download/v0.145.9/r.json'},
            },
            'recommended': {
                'linux-x86_64': {'url': 'https://github.com/microsoft/amplifier-unified/releases/download/v0.145.9/r.json'},
            },
        }
    }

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
            return {'content': base64.b64encode(json.dumps(channels_doc).encode()).decode()}
        raise AssertionError(path)

    events: list[dict] = []
    res = wr.watch_release('0.145.10', interval=1.0, timeout=60.0, api=fake_api, sleep=lambda _: None, emit=events.append)
    assert res['ok'] is True
    assert res['tag'] == 'v0.145.10'
    assert res['channels']['verified'] is True
    assert res['channels']['channel'] == 'experimental'
    assert res['channels']['tags'] == ['v0.145.10']
    assert res['channels']['recommendedTags'] == ['v0.145.9']
    assert res['channels']['channelTags']['experimental'] == ['v0.145.10']
    assert res['stages']['deliver']['runId'] == 3

    # Explicit channel check against recommended reports verified=False while v0.145.10 is only in experimental.
    rec = wr.watch_release('0.145.10', channel='recommended', interval=1.0, timeout=60.0, api=fake_api, sleep=lambda _: None, emit=lambda _: None)
    assert rec['channels']['channel'] == 'recommended'
    assert rec['channels']['verified'] is False
    assert rec['channels']['tags'] == ['v0.145.9']
