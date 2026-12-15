"""Tests for Track 2 storage hygiene: contained symlinks, app-managed workspaces,
archived Tier-1 cache stripping, CI event payload cap/prune, and orphan container reaping."""
from __future__ import annotations

import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import time
from types import SimpleNamespace

import pytest

from amplifier_web import managed_deletion
from amplifier_web import session_files
from amplifier_web import storage_hygiene as hygiene


def _age(path: Path, seconds: float) -> None:
    ts = time.time() - seconds
    os.utime(path, (ts, ts))


def test_managed_deletion_allows_contained_node_modules_and_venv_symlinks_but_refuses_external(tmp_path):
    root = tmp_path / 'chat'
    (root / 'node_modules/pkg/bin').mkdir(parents=True)
    (root / 'node_modules/.bin').mkdir(parents=True)
    script = root / 'node_modules/pkg/bin/cli.js'
    script.write_text('#!/usr/bin/env node\n')
    (root / 'node_modules/.bin/cli').symlink_to('../pkg/bin/cli.js')

    venv_bin = root / '.venv/bin'
    venv_bin.mkdir(parents=True)
    (root / '.venv/pyvenv.cfg').write_text('home = /usr/bin\n')
    (venv_bin / 'python3').symlink_to(sys.executable)
    (root / '.venv/lib').mkdir()
    (root / '.venv/lib64').symlink_to('lib')

    inv = managed_deletion._inventory(root)
    assert inv is not None
    assert inv['fileCount'] == 2  # cli.js and pyvenv.cfg

    # Arbitrary external symlink must STILL be refused.
    outside = tmp_path / 'outside'
    outside.mkdir()
    (root / 'escape').symlink_to(outside)
    with pytest.raises(ValueError, match='symbolic link'):
        managed_deletion._inventory(root)


def test_append_event_bounds_oversized_string_fields_without_mutating_caller(tmp_path, monkeypatch):
    monkeypatch.setenv('AMPLIFIER_HOME', str(tmp_path / 'shared'))
    big = 'A' * (session_files.MAX_EVENT_FIELD_BYTES + 10_000)
    payload = {
        'event_id': 'evt-1',
        'timestamp': '2026-12-15T00:00:00Z',
        'tool_name': 'read_file',
        'output': big,
    }
    ref = session_files.append_event(tmp_path / 'ws', 'sess-1', 'tool:post', payload)
    assert len(payload['output']) == len(big)  # Caller dict untouched
    loaded = session_files.read_event(ref)
    assert loaded['data']['event_id'] == 'evt-1'
    assert loaded['data']['output'].endswith('[truncated 10000 bytes]')
    assert len(loaded['data']['output']) < len(big)


def test_prune_archived_managed_caches_respects_undo_window_git_tracking_and_writes_receipt(tmp_path):
    chat_id = '11111111-1111-1111-1111-111111111111'
    recent_id = '22222222-2222-2222-2222-222222222222'
    chat_root = tmp_path / 'chats' / chat_id
    files = chat_root / 'files'
    files.mkdir(parents=True)
    (chat_root / 'managed-chat.json').write_text(json.dumps({'id': chat_id}))

    # Node project with node_modules
    node_proj = files / 'web'
    (node_proj / 'node_modules/pkg').mkdir(parents=True)
    (node_proj / 'package.json').write_text('{}')
    (node_proj / 'node_modules/pkg/index.js').write_bytes(b'x' * 500)

    # Python venv with pyvenv.cfg
    (files / '.venv/lib').mkdir(parents=True)
    (files / '.venv/pyvenv.cfg').write_text('uv = 0.5\n')
    (files / '.venv/lib/mod.py').write_bytes(b'y' * 300)

    # Unverified 'target' dir without Cargo.toml must be KEPT
    (files / 'target').mkdir()
    (files / 'target/user-notes.txt').write_text('keep me')

    # Git repo with a tracked file inside __pycache__ must be KEPT
    repo = files / 'repo'
    repo.mkdir()
    subprocess.run(['git', 'init', '-q', str(repo)], check=True)
    subprocess.run(['git', '-C', str(repo), 'config', 'user.email', 't@t.local'], check=True)
    subprocess.run(['git', '-C', str(repo), 'config', 'user.name', 't'], check=True)
    (repo / '__pycache__').mkdir()
    (repo / '__pycache__/tracked.pyc').write_bytes(b'tracked')
    subprocess.run(['git', '-C', str(repo), 'add', '-f', '__pycache__/tracked.pyc'], check=True)

    _age(files, 10 * 86400)

    # Recently archived chat inside Undo grace window must be untouched
    recent_root = tmp_path / 'chats' / recent_id
    (recent_root / 'files/node_modules/a').mkdir(parents=True)
    (recent_root / 'managed-chat.json').write_text(json.dumps({'id': recent_id}))
    (recent_root / 'files/package.json').write_text('{}')

    res = hygiene.prune_archived_managed_caches(tmp_path, {chat_id, recent_id})
    assert res['removed'] == 2
    assert res['reclaimedBytes'] >= 800
    assert not (node_proj / 'node_modules').exists()
    assert not (files / '.venv').exists()
    assert (files / 'target/user-notes.txt').exists()
    assert (repo / '__pycache__/tracked.pyc').exists()
    assert (recent_root / 'files/node_modules/a').exists()

    receipt = json.loads((chat_root / '.amplifier-cleaned-caches.json').read_text())
    assert len(receipt['removed']) == 2
    assert {row['kind'] for row in receipt['removed']} == {'node_modules', '.venv'}


def test_prune_old_ci_events_preserves_metadata_transcript_active_and_pending_deliveries(tmp_path):
    home = tmp_path / 'home'
    shared = tmp_path / 'shared'
    diag = home / 'diagnostics'
    diag.mkdir(parents=True)

    with sqlite3.connect(diag / 'events.sqlite3') as db:
        db.executescript('''
            CREATE TABLE records(seq INTEGER PRIMARY KEY, id TEXT, session TEXT);
            CREATE TABLE deliveries(record_id TEXT, destination TEXT, status TEXT);
            INSERT INTO records VALUES(1, 'r1', 'pending-sess');
            INSERT INTO deliveries VALUES('r1', 'dest1', 'pending');
        ''')

    def make_sess(sid: str, age_days: float, size: int = 1000) -> Path:
        sdir = shared / 'projects/p1/sessions' / sid
        ci = sdir / 'context-intelligence'
        ci.mkdir(parents=True)
        (sdir / 'transcript.jsonl').write_text('{"role":"user","content":"searchable"}\n')
        (ci / 'metadata.json').write_text('{"format":"context-intelligence","version":"1.0.0"}')
        ev = ci / 'events.jsonl'
        ev.write_bytes(b'e' * size)
        _age(ev, age_days * 86400)
        return sdir

    old_s = make_sess('old-sess', 45, 2000)
    pending_s = make_sess('pending-sess', 45, 2000)
    active_s = make_sess('active-sess', 45, 2000)
    fresh_s = make_sess('fresh-sess', 5, 2000)

    res = hygiene.prune_old_ci_events(home, shared, {'active-sess'}, max_age_days=30, max_total_bytes=100_000)
    assert res['removed'] == 1
    assert res['reclaimedBytes'] == 2000
    assert not (old_s / 'context-intelligence/events.jsonl').exists()
    assert (old_s / 'context-intelligence/metadata.json').exists()
    assert (old_s / 'transcript.jsonl').exists()
    assert (pending_s / 'context-intelligence/events.jsonl').exists()
    assert (active_s / 'context-intelligence/events.jsonl').exists()
    assert (fresh_s / 'context-intelligence/events.jsonl').exists()


def test_prune_orphan_containers_scopes_to_home_and_stopped_only(tmp_path, monkeypatch):
    home = tmp_path / 'home'
    home.mkdir()
    other = tmp_path / 'other-install'
    other.mkdir()

    ps_lines = '\n'.join([
        json.dumps({
            'ID': 'c_owned_old',
            'Labels': f'com.docker.compose.project=dtu-op-{"a"*32},io.amplifier.owner-root={home}/dtu',
        }),
        json.dumps({
            'ID': 'c_foreign',
            'Labels': f'com.docker.compose.project=dtu-op-{"b"*32},io.amplifier.owner-root={other}/dtu',
        }),
        json.dumps({
            'ID': 'c_owned_recent',
            'Labels': f'com.docker.compose.project=dtu-op-{"c"*32},io.amplifier.owner-root={home}/dtu',
        }),
        json.dumps({
            'ID': 'c_non_dtu',
            'Labels': f'com.docker.compose.project=my-app,io.amplifier.owner-root={home}',
        }),
    ])

    removed_ids = []

    def fake_run(cmd, **kwargs):
        if cmd[:2] == ['docker', 'ps']:
            return SimpleNamespace(returncode=0, stdout=ps_lines + '\n')
        if cmd[:2] == ['docker', 'inspect']:
            cid = cmd[-1]
            if cid == 'c_owned_old':
                return SimpleNamespace(returncode=0, stdout='false 2020-01-01T00:00:00Z\n')
            return SimpleNamespace(returncode=0, stdout='false 2099-01-01T00:00:00Z\n')
        if cmd[:2] == ['docker', 'rm']:
            removed_ids.append(cmd[-1])
            return SimpleNamespace(returncode=0, stdout='')
        raise AssertionError(cmd)

    monkeypatch.setattr(hygiene.shutil, 'which', lambda name: '/usr/bin/docker')
    monkeypatch.setattr(hygiene.subprocess, 'run', fake_run)

    res = hygiene.prune_orphan_containers(home)
    assert res['removed'] == 1
    assert removed_ids == ['c_owned_old']


async def test_app_managed_workspace_with_starter_amplifier_dir_can_be_deleted(tmp_path, monkeypatch):
    from amplifier_web.service import AppService

    monkeypatch.setenv('AMPLIFIER_HOME', str(tmp_path / 'cli'))
    app = AppService(tmp_path / 'app', workspace=tmp_path / 'initial')
    try:
        managed_ws = app.data_dir / 'workspaces' / 'starter-ws'
        (managed_ws / '.amplifier').mkdir(parents=True)
        (managed_ws / '.amplifier' / 'AGENTS.md').write_text('# Starter\n')
        (managed_ws / 'notes.txt').write_text('hello')
        await app.dispatch('workspace.add', {'path': str(managed_ws)})
        wid = next(row['id'] for row in app.state['workspaces'] if row.get('path') == str(managed_ws))

        preview = (await app.dispatch('workspace.deleteFilesPreview', {'id': wid}))['result']
        assert preview['managed'] is True
        assert preview['inventory']['fileCount'] == 2

        result = (await app.dispatch('workspace.deleteFiles', {
            'id': wid,
            'confirmationToken': preview['token'],
            'confirmationPath': str(managed_ws),
        }))['result']
        assert result['status'] == 'completed'
        assert not managed_ws.exists()
    finally:
        await app.close()

