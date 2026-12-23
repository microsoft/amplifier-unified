"""Recurring new-task schedules survive app/bundle updates without tripping needs_review."""
import asyncio
import json

import pytest

from test_schedule_new_tasks import create, fixture


@pytest.mark.parametrize('legacy_record', [False, True])
async def test_bundle_plan_updates_do_not_block_or_pause_new_task_schedules(tmp_path, monkeypatch, legacy_record):
    app, runtime, now, sid = await fixture(tmp_path, monkeypatch)
    try:
        record, _ = await create(app, sid, now[0], notificationPolicy='failures_only')
        if legacy_record:
            # Older saved schedules may still carry stale configurationHash/configurationParts.
            record['newTaskConfiguration']['configurationHash'] = 'a' * 64
            record['newTaskConfiguration']['configurationParts'] = {'plan.agents': 'b' * 64}
            app.schedules.store.put(record)
        path = app.data_dir / 'sessions' / sid / 'effective-configuration.json'
        plan = json.loads(path.read_text())
        plan.update(
            agents={'updated-agent': {'description': 'from new release'}},
            hooks=[{'module': 'updated-hook'}],
            tools=[{'module': 'updated-tool'}],
        )
        path.write_text(json.dumps(plan))
        now[0] += 61
        await asyncio.gather(app.schedules.tick(), app.schedules.tick())
        await app.schedules.tick()
        run, = app.schedules.store.runs(sid)
        assert run['dueAt'] == record['nextDue']
        assert run['phase'] == 'accepted' and run['creationConfirmed']
        assert app.schedules.store.get(sid, record['id'])['status'] == 'active'
        target = run['destinationSessionId']
        assert not (app.data_dir / 'sessions' / target / 'configuration.json').exists()
        assert len(runtime.inputs) == 1 and runtime.inputs[0][0] == target
    finally:
        await app.close()


async def test_stop_still_holds_new_task_schedule_for_review_without_waking_worker(tmp_path, monkeypatch):
    app, runtime, now, sid = await fixture(tmp_path, monkeypatch)
    try:
        record, _ = await create(app, sid, now[0], notificationPolicy='failures_only')
        source = app._session(sid)
        source['interruptionRevision'] = record['interruptionRevision'] + 1
        now[0] += 61
        await app.schedules.tick()
        saved = app.schedules.store.get(sid, record['id'])
        assert saved['status'] == 'needs_review'
        assert 'stopped' in saved['reviewReason']
        assert not app.schedules.store.runs(sid) and not app.state.get('scheduleNotifications')
        assert not runtime.inputs and not runtime.workers
    finally:
        await app.close()
