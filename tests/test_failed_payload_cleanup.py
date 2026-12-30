"""Failed saves leave committed history usable after the original owner exits."""
import asyncio
import copy
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys

import pytest

from amplifier_web import state_records, resource_files
from amplifier_web.service import AppService
from test_automatic_history import app_factory, ObservedRuntime
from test_live_clients import command


async def _crash_after_failed_save(home, workspace):
    app = AppService(home, ObservedRuntime(), workspace=workspace)
    app.subscribe()
    app.clients.attach('web')
    created = await command(app, 'web', 'session.create', {'location':{'kind':'managed'}})
    sid = created['sessionId']
    row = app._session(sid)
    row['messages'] = [{'id':'m', 'role':'user', 'text':'ORIGINAL'+('x'*40000)}]
    app._publish()
    before = state_records.load(app.db)
    expected = copy.deepcopy(row['messages'])
    root = resource_files.root(app.db)
    existing = {p.name for p in root.glob('*.json')}
    row['messages'][0]['text'] = 'FAILED-UNIQUE'+('y'*40000)
    original = state_records.save
    def fail(*args, **kwargs):
        original(*args, **kwargs)
        raise sqlite3.OperationalError('after staged pointer')
    with pytest.MonkeyPatch.context() as m:
        m.setattr(state_records, 'save', fail)
        with pytest.raises(sqlite3.OperationalError):
            app._publish(session_ids={sid}, detail_only=True, record_only=True)
    assert state_records.load(app.db) == before
    indexed = {identity+'.json' for (identity,) in app.db.execute('SELECT id FROM state_resources')}
    new_unindexed = [p for p in root.glob('*.json') if p.name not in existing and p.name not in indexed]
    assert new_unindexed, 'The failed save must leave payloads to reconcile'
    assert not app.runtime.started and not app.runtime.sent
    print(json.dumps({'sessionId': sid, 'messages': expected,
                      'unindexed': [p.name for p in new_unindexed]}), flush=True)
    # Model process loss after rollback. A normal close would save the failed
    # in-memory message; closing publishing alone leaves maintenance and its
    # database writer alive while the replacement AppService initializes.
    os._exit(86)


async def test_failed_save_then_restart_and_delete_cleans_unindexed_payloads(app_factory, tmp_path):
    home, workspace = tmp_path / 'web-app', tmp_path / 'web-workspace'
    workspace.mkdir()
    crashed = subprocess.run(
        [sys.executable, str(Path(__file__).resolve()), str(home), str(workspace)],
        env={**os.environ, 'PYTHONPATH': os.pathsep.join(sys.path), 'AMPLIFIER_MESSAGE_STORE': 'json'},
        capture_output=True, text=True, timeout=20,
    )
    assert crashed.returncode == 86, crashed.stdout + crashed.stderr
    saved = json.loads(crashed.stdout)
    sid, expected = saved['sessionId'], saved['messages']
    # The child has exited: no old service task/connection can compete with
    # this new owner, and no graceful final save can hide the failed write.
    restored = app_factory(home=home, workspace=workspace)
    root = resource_files.root(restored.db)
    new_unindexed = [root / name for name in saved['unindexed']]
    assert restored._session(sid)['messages'] == expected
    stale = resource_files.collect(restored.db, restored._state)
    restored.db.commit()
    resource_files.remove_files(restored.db, stale)
    preview = (await command(restored, 'web', 'session.deletePreview', {'id':sid}))['result']
    deleted = await command(restored, 'web', 'session.delete', {'id':sid,'confirmationToken':preview['confirmationToken']})
    assert deleted['result']['deleted'] and not deleted['result']['cleanupPending']
    remaining = [p for p in new_unindexed if p.exists()]
    print('CLEANUP_OBSERVATION '+json.dumps({'newUnindexedAfterFailure':len(new_unindexed),
          'remainingAfterRestartGCAndDelete':len(remaining),'remainingBytes':sum(p.stat().st_size for p in remaining),
          'oldCommittedMessagesPreserved':True,'deleteReportedComplete':True}))
    assert not remaining, 'Failed transaction left unindexed payload files after GC and managed deletion'
    assert not restored.runtime.started and not restored.runtime.sent


if __name__ == '__main__':
    asyncio.run(_crash_after_failed_save(Path(sys.argv[1]), Path(sys.argv[2])))
