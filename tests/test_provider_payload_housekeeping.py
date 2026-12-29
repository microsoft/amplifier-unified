"""Tests for externalized provider payload reads, 12h expiry, and atomic aged events.jsonl stripping."""
from __future__ import annotations

import json
import os
from pathlib import Path
import time

import pytest
from test_provider_payloads import capture, index

from amplifier_web import app_housekeeping, event_log_view, event_window, storage_cleanup
from amplifier_web.provider_payload_housekeeping import (
    DEFAULT_KEEP_HOURS,
    _strip_single_events_file,
    prune_provider_payloads,
    strip_aged_inline_provider_payloads,
)
from amplifier_web.provider_payloads import DIRECTORY, save


def _write_session_ci(projects_root: Path, slug: str, sid: str) -> Path:
    ci = projects_root / slug / 'sessions' / sid / 'context-intelligence'
    ci.mkdir(parents=True, exist_ok=True)
    return ci


@pytest.mark.parametrize('event,field,raw_key', [
    ('llm:request', 'request', 'raw'),
    ('llm:response', 'response', 'raw_response'),
])
async def test_externalized_payload_reads_through_event_log_view_and_event_window(tmp_path, monkeypatch, event, field, raw_key):
    monkeypatch.setenv('AMPLIFIER_HOME', str(tmp_path / 'shared'))
    ci = _write_session_ci(tmp_path / 'shared' / 'projects', 'p', 's')
    data = await capture(ci, event, {'hello': 'world', 'api_key': 'secret-token'}, raw_key)
    assert raw_key not in data
    assert raw_key in data['provider_payloads']

    node = index(ci, event, data)
    ref = node['_eventFields'][field]
    # event_log_view.read_field resolves externalized payload transparently.
    loaded_text = event_log_view.read_field(ref)
    assert '"hello": "world"' in loaded_text
    assert 'secret-token' not in loaded_text

    # event_window.read_window + read_field also resolve externalized payload transparently.
    session = {'id': 's', 'nativeProject': 'p', 'nativeIdentity': 's', 'workspace': str(tmp_path)}
    win = event_window.read_window(session, window_key='event-window:s:1', cursor_key=b'k' * 32)
    assert win['status'] == 'ready' and len(win['items']) == 1
    item = win['items'][0]
    assert item[field + 'Recording']['sha256'] == data['provider_payloads'][raw_key]['sha256']
    page = event_window.read_field(session, item['_eventFields'][field], offset=0, limit=4096)
    assert '"hello": "world"' in page['text']
    assert 'secret-token' not in page['text']

    # After 12h expiry deletes the payload file, reads fail cleanly with unavailable error.
    payload_file = ci / DIRECTORY / (data['provider_payloads'][raw_key]['sha256'] + '.json')
    payload_file.unlink()
    with pytest.raises(ValueError, match='unavailable'):
        event_log_view.read_field(ref)
    with pytest.raises(ValueError, match='unavailable'):
        event_window.read_field(session, item['_eventFields'][field], offset=0, limit=4096)


def test_prune_provider_payloads_respects_12h_ttl_symlinks_and_tmp_files(tmp_path):
    projects = tmp_path / 'projects'
    ci = _write_session_ci(projects, '-proj', 'sess-1')
    now = 1_800_000_000.0

    old_info = save(ci, {'body': 'old-' + 'x' * 500})
    fresh_info = save(ci, {'body': 'fresh-' + 'y' * 500})
    old_path = ci / DIRECTORY / (old_info['sha256'] + '.json')
    fresh_path = ci / DIRECTORY / (fresh_info['sha256'] + '.json')
    stale_tmp = ci / DIRECTORY / 'tmp_orphaned'
    stale_tmp.write_bytes(b'partial')

    # External target symlink must never be unlinked or followed.
    outside = tmp_path / 'outside.json'
    outside.write_text('keep-me')
    link_path = ci / DIRECTORY / ('a' * 64 + '.json')
    link_path.symlink_to(outside)

    os.utime(old_path, (now - 13 * 3600, now - 13 * 3600))
    os.utime(fresh_path, (now - 2 * 3600, now - 2 * 3600))
    os.utime(stale_tmp, (now - 2 * 3600, now - 2 * 3600))

    res = prune_provider_payloads(projects, max_age_hours=DEFAULT_KEEP_HOURS, now=now)
    assert res['removed'] == 2
    assert res['reclaimedBytes'] == old_info['bytes'] + len(b'partial')
    assert not old_path.exists()
    assert not stale_tmp.exists()
    assert fresh_path.exists()
    assert outside.exists() and outside.read_text() == 'keep-me'
    assert link_path.is_symlink()


def test_strip_aged_inline_provider_payloads_is_atomic_preserves_mtime_and_skips_active(tmp_path):
    home = tmp_path / 'app'
    home.mkdir()
    projects = tmp_path / 'projects'
    now = 1_800_000_000.0
    old_mtime = now - 24 * 3600
    fresh_mtime = now - 2 * 3600

    aged_ci = _write_session_ci(projects, '-proj', 'aged-sess')
    aged_events = aged_ci / 'events.jsonl'
    raw_blob = 'R' * 20_000
    lines = [
        json.dumps({'event': 'session:start', 'workspace': 'w', 'timestamp': '2026-01-01T00:00:00Z', 'data': {'session_id': 'aged-sess'}}),
        json.dumps({'event': 'llm:request', 'workspace': 'w', 'timestamp': '2026-01-01T00:00:01Z',
                    'data': {'provider': 'openai', 'model': 'm1', 'raw': {'messages': [raw_blob]}, 'request_capture': {'redacted': True}}}),
        json.dumps({'event': 'llm:response', 'workspace': 'w', 'timestamp': '2026-01-01T00:00:02Z',
                    'data': {'provider': 'openai', 'model': 'm1', 'usage': {'input_tokens': 10}, 'raw_response': {'text': raw_blob}}}),
        json.dumps({'event': 'tool:post', 'workspace': 'w', 'timestamp': '2026-01-01T00:00:03Z',
                    'data': {'tool_name': 'read_file', 'result': 'keep-tool-result'}}),
        'malformed-line-must-stay-verbatim',
    ]
    aged_events.write_text('\n'.join(lines) + '\n', encoding='utf-8')
    os.utime(aged_events, (old_mtime, old_mtime))
    before_stat = aged_events.stat()

    # Active session >12h old must NOT be touched.
    active_ci = _write_session_ci(projects, '-proj', 'active-sess')
    active_events = active_ci / 'events.jsonl'
    active_events.write_text(aged_events.read_text(encoding='utf-8'), encoding='utf-8')
    os.utime(active_events, (old_mtime, old_mtime))

    # Recent (<12h) session must NOT be touched.
    fresh_ci = _write_session_ci(projects, '-proj', 'fresh-sess')
    fresh_events = fresh_ci / 'events.jsonl'
    fresh_events.write_text(aged_events.read_text(encoding='utf-8'), encoding='utf-8')
    os.utime(fresh_events, (fresh_mtime, fresh_mtime))

    # Fail-closed when active_session_ids is None.
    assert strip_aged_inline_provider_payloads(home, projects, None, now=now)['removed'] == 0

    res = strip_aged_inline_provider_payloads(home, projects, {'active-sess'}, max_age_hours=12, now=now)
    assert res['removed'] == 1
    assert res['reclaimedBytes'] > 35_000
    assert res['moreWork'] is False

    # Original mtime preserved so sidebar recency does not jump.
    after_stat = aged_events.stat()
    assert abs(after_stat.st_mtime - before_stat.st_mtime) < 0.01
    assert after_stat.st_size < before_stat.st_size - 35_000

    # All non-raw events, usage, tool results, and malformed lines remain intact.
    out_lines = aged_events.read_text(encoding='utf-8').splitlines()
    assert len(out_lines) == 5
    assert json.loads(out_lines[0])['event'] == 'session:start'
    req = json.loads(out_lines[1])['data']
    assert 'raw' not in req and req['model'] == 'm1' and req['request_capture']['rawStripped'] is True
    resp = json.loads(out_lines[2])['data']
    assert 'raw_response' not in resp and resp['usage'] == {'input_tokens': 10}
    assert json.loads(out_lines[3])['data']['result'] == 'keep-tool-result'
    assert out_lines[4] == 'malformed-line-must-stay-verbatim'

    # Active and fresh sessions untouched.
    assert raw_blob in active_events.read_text(encoding='utf-8')
    assert raw_blob in fresh_events.read_text(encoding='utf-8')

    # Second pass hits stamp cache and does zero rewrites.
    res2 = strip_aged_inline_provider_payloads(home, projects, {'active-sess'}, max_age_hours=12, now=now)
    assert res2 == {'removed': 0, 'reclaimedBytes': 0, 'moreWork': False}


def test_storage_cleanup_defaults_enable_12h_retention_for_new_and_legacy_installs():
    import sqlite3
    from types import SimpleNamespace

    assert storage_cleanup.DEFAULTS['providerPayloadKeepHours'] == 12
    assert storage_cleanup.LEGACY_SAVED_DEFAULTS['providerPayloadKeepHours'] == 12

    app = SimpleNamespace(db=sqlite3.connect(':memory:'))
    app.db.execute('CREATE TABLE commands(id TEXT PRIMARY KEY, fingerprint TEXT, receipt TEXT)')
    # Fresh installation gets 12h default.
    assert storage_cleanup.policy(app)['providerPayloadKeepHours'] == 12
    # Legacy installation with pre-existing saved policy also gets 12h default automatically.
    storage_cleanup.store(app, storage_cleanup.POLICY, {
        'revision': 2, 'enabled': True, 'keepDays': 7, 'maxUnusedBytes': 10 * 1024**3,
    })
    assert storage_cleanup.policy(app)['providerPayloadKeepHours'] == 12


def test_app_housekeeping_run_sync_runs_both_provider_payload_sweeps(tmp_path):
    home = tmp_path / 'app'
    home.mkdir()
    shared = tmp_path / 'shared'
    ci = _write_session_ci(shared / 'projects', '-proj', 'old-sess')
    info = save(ci, {'body': 'P' * 2000})
    pfile = ci / DIRECTORY / (info['sha256'] + '.json')
    old_ts = time.time() - 24 * 3600
    os.utime(pfile, (old_ts, old_ts))

    ev = ci / 'events.jsonl'
    ev.write_text(json.dumps({
        'event': 'llm:response', 'workspace': 'w', 'timestamp': '2026-01-01T00:00:00Z',
        'data': {'provider': 'openai', 'model': 'm1', 'raw': {'text': 'Q' * 10_000}},
    }) + '\n', encoding='utf-8')
    os.utime(ev, (old_ts, old_ts))

    summary = app_housekeeping.run_sync(
        home, shared_home=shared, active_session_ids=set(),
        provider_payload_keep_hours=12, budget_seconds=4.0,
    )
    assert summary['categories']['providerPayloads']['removed'] == 1
    assert summary['categories']['agedInlineProviderPayloads']['removed'] == 1
    assert not pfile.exists()
    assert 'Q' * 100 not in ev.read_text(encoding='utf-8')


def test_strip_single_events_file_aborts_on_toctou_append(tmp_path, monkeypatch):
    ev = tmp_path / 'events.jsonl'
    ev.write_text(json.dumps({
        'event': 'llm:response', 'data': {'raw': {'text': 'X' * 5000}},
    }) + '\n', encoding='utf-8')
    initial_stat = os.lstat(ev)

    real_fsync = os.fsync
    appended = False

    def append_during_fsync(fd):
        nonlocal appended
        real_fsync(fd)
        if not appended:
            appended = True
            with ev.open('a', encoding='utf-8') as f:
                f.write(json.dumps({'event': 'tool:post', 'data': {'result': 'live-append'}}) + '\n')

    monkeypatch.setattr(os, 'fsync', append_during_fsync)
    replaced, freed, _ = _strip_single_events_file(ev, initial_stat)
    assert replaced is False and freed == 0
    text = ev.read_text(encoding='utf-8')
    assert 'live-append' in text
    assert not list(tmp_path.glob('.events-strip-*'))

