"""Recurring new-task schedules survive app/bundle updates while preserving real boundaries."""
import asyncio
import json
import shutil
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from amplifier_web.service import AppError
from amplifier_web.shared_settings import read_yaml, settings_paths, update_settings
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


async def test_missing_workspace_holds_schedule_for_review_without_recreating_folder(tmp_path, monkeypatch):
    project = tmp_path / 'project'
    project.mkdir()
    app, runtime, now, _ = await fixture(tmp_path, monkeypatch)
    try:
        await app.dispatch('session.create', {'title': 'Workspace owner', 'workspace': str(project)})
        sid = app._session()['id']
        record, _ = await create(app, sid, now[0], notificationPolicy='failures_only')
        shutil.rmtree(project)
        assert not project.exists()
        now[0] += 61
        await app.schedules.tick()
        assert not project.exists()
        saved = app.schedules.store.get(sid, record['id'])
        assert saved['status'] == 'needs_review'
        assert 'workspace folder is unavailable' in saved['reviewReason']
        assert not app.schedules.store.runs(sid)
        assert not runtime.inputs and not runtime.workers
        assert len(app.state['sessions']) == 2
    finally:
        await app.close()


@pytest.mark.parametrize('case', ['default_to_explicit', 'explicit_to_other'])
async def test_reviewed_selection_stays_bound_across_later_owner_changes(tmp_path, monkeypatch, case):
    app, runtime, now, sid = await fixture(tmp_path, monkeypatch)
    try:
        owner = app._session(sid)
        state_path = app.data_dir / 'sessions' / sid / 'control-state.json'
        if case == 'default_to_explicit':
            owner.pop('selection', None)
            state = json.loads(state_path.read_text())
            state.pop('selection', None)
            state_path.write_text(json.dumps(state))
        record, _ = await create(app, sid, now[0])
        if case == 'default_to_explicit':
            assert record['newTaskConfiguration']['selection'] is None
            owner['selection'] = {'instance': 'synthetic', 'model': 'later-model', 'effort': 'low'}
            state = json.loads(state_path.read_text())
            state['selection'] = dict(owner['selection'])
            state_path.write_text(json.dumps(state))
        else:
            assert record['newTaskConfiguration']['selection'] == {'instance': 'synthetic', 'model': 'test-model', 'effort': 'high'}
            owner['selection'] = {'instance': 'synthetic', 'model': 'other-model', 'effort': 'low'}
            state = json.loads(state_path.read_text())
            state['selection'] = dict(owner['selection'])
            state_path.write_text(json.dumps(state))
        now[0] += 61
        await app.schedules.tick()
        run, = app.schedules.store.runs(sid)
        assert run['phase'] == 'accepted' and run['creationConfirmed']
        target_id = run['destinationSessionId']
        target = app._session(target_id)
        target_controls = json.loads((app.data_dir / 'sessions' / target_id / 'control-state.json').read_text())
        if case == 'default_to_explicit':
            assert target.get('selection') is None
            assert target_controls.get('selection') is None
        else:
            assert target['selection'] == {'instance': 'synthetic', 'model': 'test-model', 'effort': 'high'}
            assert target_controls['selection'] == {'instance': 'synthetic', 'model': 'test-model', 'effort': 'high'}
    finally:
        await app.close()


async def test_preview_normalizes_null_effort_and_rejects_invalid_owner_selection(tmp_path, monkeypatch):
    app, runtime, now, sid = await fixture(tmp_path, monkeypatch)
    try:
        owner = app._session(sid)
        owner['selection'] = {'instance': 'synthetic', 'model': 'test-model', 'effort': None}
        record, _ = await create(app, sid, now[0])
        assert record['newTaskConfiguration']['selection'] == {'instance': 'synthetic', 'model': 'test-model'}
        owner['selection'] = {'instance': 'synthetic', 'model': 'test-model', 'unexpected': 'bad'}
        with pytest.raises(AppError):
            await create(app, sid, now[0])
    finally:
        await app.close()


@pytest.mark.parametrize('managed', [False, True])
async def test_new_task_preserves_session_file_denials_without_copying_allowlists(tmp_path, monkeypatch, managed):
    from pathlib import Path
    from amplifier_module_tool_filesystem.read import ReadTool
    from amplifier_module_tool_filesystem.write import WriteTool
    from amplifier_web.host.session import _apply_host_policy

    app, runtime, now, sid = await fixture(tmp_path, monkeypatch, managed=managed)
    try:
        owner = app._session(sid)
        source_ws = Path(owner['workspace']).resolve()
        extra_allowed = (tmp_path / 'extra-allowed').resolve()
        denied_write = (source_ws / 'private').resolve()
        denied_read = (source_ws / 'secret').resolve()
        for folder in (extra_allowed, denied_write, denied_read):
            folder.mkdir(parents=True, exist_ok=True)
        (denied_read / 'parent-secret.txt').write_text('no-read')

        owner_settings_path = settings_paths(source_ws, session_id=sid, global_only=managed)['session']
        update_settings(owner_settings_path, lambda s: s.update(overrides={
            'tool-filesystem': {'config': {
                'allowed_write_paths': [str(extra_allowed)],
                'denied_write_paths': [str(denied_write)],
                'denied_read_paths': [str(denied_read)],
            }},
            'tool-search': {'config': {
                'allowed_paths': [str(extra_allowed)],
                'denied_paths': [str(denied_read)],
                'grep': {'allowed_paths': [str(extra_allowed)], 'denied_paths': [str(denied_read)]},
                'glob': {'denied_paths': [str(denied_read)]},
            }},
        }))

        record, _ = await create(app, sid, now[0])
        now[0] += 61
        await app.schedules.tick()
        run, = app.schedules.store.runs(sid)
        assert run['phase'] == 'accepted' and run['creationConfirmed']
        target_id = run['destinationSessionId']
        target = app._session(target_id)
        target_ws = Path(target['workspace']).resolve()
        assert not (app.data_dir / 'sessions' / target_id / 'configuration.json').exists()

        child_settings_path = settings_paths(target_ws, session_id=target_id, global_only=managed)['session']
        child_settings = read_yaml(child_settings_path)
        fs_cfg = child_settings['overrides']['tool-filesystem']['config']
        search_cfg = child_settings['overrides']['tool-search']['config']
        assert 'allowed_write_paths' not in fs_cfg and 'allowed_read_paths' not in fs_cfg
        assert 'allowed_paths' not in search_cfg and 'allowed_paths' not in search_cfg.get('grep', {})
        assert str(denied_write) in fs_cfg['denied_write_paths']
        assert str(denied_read) in fs_cfg['denied_read_paths']
        assert str(denied_read) in search_cfg['denied_paths']
        assert str(denied_read) in search_cfg['grep']['denied_paths']
        assert str(denied_read) in search_cfg['glob']['denied_paths']
        if managed:
            assert str((target_ws / 'private').resolve()) in fs_cfg['denied_write_paths']
            assert str((target_ws / 'secret').resolve()) in fs_cfg['denied_read_paths']
            assert str((target_ws / 'secret').resolve()) in search_cfg['grep']['denied_paths']

        # Prove real WriteTool / ReadTool mounted with _apply_host_policy enforce the inherited denials.
        bundle = SimpleNamespace(
            tools=[
                {'module': 'tool-filesystem', 'config': {}},
                {'module': 'tool-search', 'config': {}},
            ],
            agents={},
        )
        _apply_host_policy(bundle, SimpleNamespace(workspace=str(target_ws), settings=child_settings, access_mode='ask'))
        mounted_fs = bundle.tools[0]['config']
        coordinator = SimpleNamespace(hooks=SimpleNamespace(emit=AsyncMock()))
        writer = WriteTool({**mounted_fs, 'working_dir': str(target_ws)}, coordinator)
        reader = ReadTool({**mounted_fs, 'working_dir': str(target_ws)}, coordinator)

        blocked_write = (target_ws / 'private' / 'blocked.txt') if managed else (denied_write / 'blocked.txt')
        blocked_write.parent.mkdir(parents=True, exist_ok=True)
        write_res = await writer.execute({'file_path': str(blocked_write), 'content': 'nope'})
        assert write_res.success is False
        assert not blocked_write.exists()

        read_res = await reader.execute({'file_path': str(denied_read / 'parent-secret.txt')})
        assert read_res.success is False
    finally:
        await app.close()
