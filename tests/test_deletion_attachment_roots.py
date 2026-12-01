"""Attachment deletion follows retained roots, not obsolete resource indexes."""
import base64
import copy
import json
import sqlite3
from types import SimpleNamespace

import pytest

from amplifier_web import attachments, managed_deletion, resource_files


@pytest.mark.parametrize('retainer', ['orphan', 'live-artifact', 'disconnected-client', 'nested-output'])
def test_deletion_attachment_plan_uses_reachable_resources(tmp_path, monkeypatch, retainer):
    home = tmp_path / 'app'
    home.mkdir()
    workspace = tmp_path / 'workspace'
    workspace.mkdir()
    with sqlite3.connect(home / 'app.sqlite3') as db:
        db.execute('CREATE TABLE state_resources(id TEXT PRIMARY KEY,value TEXT NOT NULL)')
        db.execute('CREATE TABLE client_views(id TEXT PRIMARY KEY,value TEXT NOT NULL)')
        db.execute('CREATE TABLE output_records(id TEXT PRIMARY KEY,session_id TEXT,value TEXT NOT NULL)')
        upload = attachments.save(home, 'synthetic.txt', base64.b64encode(b'synthetic owned bytes').decode())
        removed = {'id': 'owned', 'title': 'Synthetic owned chat', 'workspace': str(workspace),
                   'messages': [{'role': 'user', 'text': 'Synthetic', 'attachments': [upload]}]}
        state = {'sessions': [removed], 'canvasArtifacts': []}
        app = SimpleNamespace(db=db, data_dir=home, _state=state, state=state,
                              clients=SimpleNamespace(records={}))
        # Scope allocation/lock ownership is covered by managed-deletion tests.
        # This case exercises the real planner's resource and file accounting
        # with SQLite and private files, not an invented retention algorithm.
        marker = {'id': 'owned', 'workspace': str(workspace)}
        monkeypatch.setattr(managed_deletion, '_scope',
                            lambda _app, _sid: (removed, marker, [removed], {'owned'}))
        monkeypatch.setattr(managed_deletion, '_paths',
                            lambda *_args: ([], 'synthetic-project', {'owned'}, set()))
        monkeypatch.setattr(managed_deletion, '_cold_roots', lambda *_args: ([], []))
        snapshot = resource_files.put(db, {'attachments': [upload], 'state': 'old snapshot'})
        if retainer == 'live-artifact':
            state['canvasArtifacts'].append({'id': 'other-artifact', 'sessionId': 'other', 'body': snapshot})
        elif retainer == 'disconnected-client':
            client = {'canvas': {'body': snapshot}}
            app.clients.records['disconnected'] = client
            db.execute('INSERT INTO client_views VALUES (?,?)', ('disconnected', json.dumps(client)))
        elif retainer == 'nested-output':
            parent = resource_files.put(db, {'nested': snapshot})
            db.execute('INSERT INTO output_records VALUES (?,?,?)', (
                'retained-output', 'other', json.dumps({'sessionId': 'other', 'body': parent})))
        db.commit()
        before_state, before_changes = copy.deepcopy(state), db.total_changes
        plan = managed_deletion.plan(app, 'owned')
        assert plan['attachmentIds'] == ([upload['id']] if retainer == 'orphan' else [])
        assert plan['summary']['attachmentCount'] == (1 if retainer == 'orphan' else 0)
        assert state == before_state and db.total_changes == before_changes
        assert attachments.file_path(home, upload['id'])[0].read_bytes() == b'synthetic owned bytes'


def test_missing_retained_resource_refuses_plan_without_removing_attachment(tmp_path):
    home = tmp_path / 'app'
    home.mkdir()
    with sqlite3.connect(home / 'app.sqlite3') as db:
        db.execute('CREATE TABLE state_resources(id TEXT PRIMARY KEY,value TEXT NOT NULL)')
        upload = attachments.save(home, 'synthetic.txt', base64.b64encode(b'preserve on doubt').decode())
        app = SimpleNamespace(db=db, _delete_removed_values=set())
        before = db.total_changes
        with pytest.raises(ValueError, match='resource is unavailable'):
            managed_deletion._resources(app, [], {'body': {'$resource': 'a' * 64}})
        assert db.total_changes == before
        assert attachments.file_path(home, upload['id'])[0].read_bytes() == b'preserve on doubt'