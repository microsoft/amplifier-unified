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


async def test_workspace_deleted_after_admission_is_never_recreated(tmp_path, monkeypatch):
    project = tmp_path / 'project'
    project.mkdir()
    app, runtime, now, _ = await fixture(tmp_path, monkeypatch)
    try:
        await app.dispatch('session.create', {'title': 'Workspace owner', 'workspace': str(project)})
        sid = app._session()['id']
        record, _ = await create(app, sid, now[0], notificationPolicy='failures_only')
        original_finish = app.worktrees.finish_thread

        async def delete_before_prepare(func, *args, **kwargs):
            if project.exists():
                shutil.rmtree(project)
            return await original_finish(func, *args, **kwargs)

        monkeypatch.setattr(app.worktrees, 'finish_thread', delete_before_prepare)
        now[0] += 61
        await app.schedules.tick()
        assert not project.exists()
        saved = app.schedules.store.get(sid, record['id'])
        assert saved['status'] == 'needs_review'
        assert 'workspace folder is unavailable' in saved['reviewReason']
        run, = app.schedules.store.runs(sid)
        assert run['phase'] == 'skipped'
        assert not runtime.inputs
        assert len(app.state['sessions']) == 2
    finally:
        await app.close()


async def test_new_task_inherits_denials_from_configured_tools_and_named_instances(tmp_path, monkeypatch):
    from pathlib import Path
    from amplifier_web.host.session import _apply_host_policy

    app, runtime, now, sid = await fixture(tmp_path, monkeypatch)
    try:
        owner = app._session(sid)
        ws = Path(owner['workspace']).resolve()
        extra_allowed = (tmp_path / 'extra-allowed').resolve()
        mod_denied = (ws / 'mod-denied').resolve()
        cfg_denied = (ws / 'cfg-denied').resolve()
        inst_denied = (ws / 'inst-denied').resolve()
        search_denied = (ws / 'search-denied').resolve()
        for folder in (extra_allowed, mod_denied, cfg_denied, inst_denied, search_denied):
            folder.mkdir(parents=True, exist_ok=True)

        owner_settings_path = settings_paths(ws, session_id=sid)['session']
        update_settings(owner_settings_path, lambda s: s.update(
            modules={'tools': [{
                'module': 'tool-filesystem',
                'config': {'allowed_write_paths': [str(extra_allowed)], 'denied_write_paths': [str(mod_denied)]},
            }]},
            config={'tools': [
                {
                    'module': 'tool-filesystem',
                    'id': 'custom-fs',
                    'config': {'allowed_write_paths': [str(extra_allowed)], 'denied_write_paths': [str(cfg_denied)]},
                },
                {
                    'module': 'tool-search',
                    'id': 'custom-search',
                    'config': {'allowed_paths': [str(extra_allowed)], 'denied_paths': [str(search_denied)]},
                },
            ]},
            overrides={
                'custom-fs': {'config': {'denied_read_paths': [str(inst_denied)]}},
            },
        ))

        record, _ = await create(app, sid, now[0])
        now[0] += 61
        await app.schedules.tick()
        run, = app.schedules.store.runs(sid)
        assert run['phase'] == 'accepted' and run['creationConfirmed']
        target_id = run['destinationSessionId']
        child_settings = read_yaml(settings_paths(ws, session_id=target_id)['session'])
        overrides = child_settings['overrides']
        assert overrides['tool-filesystem']['config'] == {
            'denied_write_paths': [str(mod_denied), str(cfg_denied)],
            'denied_read_paths': [str(inst_denied)],
        }
        assert overrides['custom-fs']['config'] == {
            'denied_write_paths': [str(mod_denied), str(cfg_denied)],
            'denied_read_paths': [str(inst_denied)],
        }
        assert overrides['custom-search']['config'] == {'denied_paths': [str(search_denied)]}

        bundle = SimpleNamespace(
            tools=[
                {'module': 'tool-filesystem', 'id': 'custom-fs', 'config': {}},
                {'module': 'tool-search', 'id': 'custom-search', 'config': {}},
            ],
            agents={},
        )
        _apply_host_policy(bundle, SimpleNamespace(workspace=str(ws), settings=child_settings, access_mode='ask'))
        fs_cfg = bundle.tools[0]['config']
        search_cfg = bundle.tools[1]['config']
        assert str(cfg_denied) in fs_cfg['denied_write_paths']
        assert str(inst_denied) in fs_cfg['denied_read_paths']
        assert str(extra_allowed) not in fs_cfg['allowed_write_paths']
        assert str(search_denied) in search_cfg['grep']['denied_paths']
        assert str(search_denied) in search_cfg['glob']['denied_paths']
    finally:
        await app.close()


async def test_managed_relative_denials_preserve_both_source_and_destination_paths(tmp_path, monkeypatch):
    from pathlib import Path
    from amplifier_module_tool_filesystem.read import ReadTool
    from amplifier_module_tool_filesystem.write import WriteTool
    from amplifier_web.host.session import _apply_host_policy

    app, runtime, now, sid = await fixture(tmp_path, monkeypatch, managed=True)
    try:
        owner = app._session(sid)
        source_ws = Path(owner['workspace']).resolve()
        (source_ws / 'private').mkdir(parents=True, exist_ok=True)
        (source_ws / 'secret').mkdir(parents=True, exist_ok=True)
        (source_ws / 'secret' / 'parent.txt').write_text('parent-secret')

        owner_settings_path = settings_paths(source_ws, session_id=sid, global_only=True)['session']
        update_settings(owner_settings_path, lambda s: s.update(overrides={
            'tool-filesystem': {'config': {
                'denied_write_paths': ['private'],
                'denied_read_paths': ['secret'],
            }},
            'tool-search': {'config': {
                'denied_paths': 'secret',
                'grep': {'denied_paths': ['secret']},
                'glob': {'denied_paths': ['secret']},
            }},
        }))

        record, _ = await create(app, sid, now[0])
        now[0] += 61
        await app.schedules.tick()
        run, = app.schedules.store.runs(sid)
        assert run['phase'] == 'accepted' and run['creationConfirmed']
        target_id = run['destinationSessionId']
        target_ws = Path(app._session(target_id)['workspace']).resolve()
        (target_ws / 'private').mkdir(parents=True, exist_ok=True)
        (target_ws / 'secret').mkdir(parents=True, exist_ok=True)
        (target_ws / 'secret' / 'child.txt').write_text('child-secret')

        child_settings = read_yaml(settings_paths(target_ws, session_id=target_id, global_only=True)['session'])
        fs_cfg = child_settings['overrides']['tool-filesystem']['config']
        search_cfg = child_settings['overrides']['tool-search']['config']
        assert fs_cfg['denied_write_paths'] == [str(source_ws / 'private'), str(target_ws / 'private')]
        assert fs_cfg['denied_read_paths'] == [str(source_ws / 'secret'), str(target_ws / 'secret')]
        assert search_cfg['denied_paths'] == [str(source_ws / 'secret'), str(target_ws / 'secret')]
        assert search_cfg['grep']['denied_paths'] == [str(source_ws / 'secret'), str(target_ws / 'secret')]
        assert search_cfg['glob']['denied_paths'] == [str(source_ws / 'secret'), str(target_ws / 'secret')]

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

        for target_file in (source_ws / 'private' / 'a.txt', target_ws / 'private' / 'b.txt'):
            res = await writer.execute({'file_path': str(target_file), 'content': 'blocked'})
            assert res.success is False
            assert not target_file.exists()
        for secret_file in (source_ws / 'secret' / 'parent.txt', target_ws / 'secret' / 'child.txt'):
            res = await reader.execute({'file_path': str(secret_file)})
            assert res.success is False
    finally:
        await app.close()


async def test_legacy_null_effort_selection_in_saved_record_is_normalized_at_creation(tmp_path, monkeypatch):
    app, runtime, now, sid = await fixture(tmp_path, monkeypatch)
    try:
        record, _ = await create(app, sid, now[0])
        record['newTaskConfiguration']['selection'] = {'instance': 'synthetic', 'model': 'test-model', 'effort': None}
        app.schedules.store.put(record)
        now[0] += 61
        await app.schedules.tick()
        run, = app.schedules.store.runs(sid)
        assert run['phase'] == 'accepted' and run['creationConfirmed']
        target = app._session(run['destinationSessionId'])
        assert target['selection'] == {'instance': 'synthetic', 'model': 'test-model'}
    finally:
        await app.close()


async def test_worktree_executing_owner_rebinds_per_chat_denials_into_child_worktree(tmp_path, monkeypatch):
    from pathlib import Path
    from amplifier_module_tool_filesystem.read import ReadTool
    from amplifier_module_tool_filesystem.write import WriteTool
    from amplifier_web.host.session import _apply_host_policy

    repo = (tmp_path / 'repo').resolve()
    worktree = (tmp_path / 'repo-worktree').resolve()
    for folder in (repo / 'private', repo / 'secret', worktree / 'private', worktree / 'secret'):
        folder.mkdir(parents=True, exist_ok=True)
    (repo / 'secret' / 'a.txt').write_text('repo-secret')
    (worktree / 'secret' / 'b.txt').write_text('wt-secret')

    app, runtime, now, _ = await fixture(tmp_path, monkeypatch)
    try:
        await app.dispatch('session.create', {'title': 'Worktree owner', 'workspace': str(repo)})
        sid = app._session()['id']
        owner = app._session(sid)
        owner['workingDirectory'] = str(worktree)
        owner_settings_path = settings_paths(repo, session_id=sid)['session']
        update_settings(owner_settings_path, lambda s: s.update(overrides={
            'tool-filesystem': {'config': {
                'denied_write_paths': [str(repo / 'private')],
                'denied_read_paths': [str(repo / 'secret')],
            }},
            'tool-search': {'config': {'denied_paths': [str(repo / 'secret')]}},
        }))

        record, _ = await create(app, sid, now[0])
        assert Path(record['newTaskConfiguration']['workspace']).resolve() == worktree
        now[0] += 61
        await app.schedules.tick()
        run, = app.schedules.store.runs(sid)
        assert run['phase'] == 'accepted' and run['creationConfirmed']
        target_id = run['destinationSessionId']
        target_ws = Path(app._session(target_id)['workspace']).resolve()
        assert target_ws == worktree

        child_settings = read_yaml(settings_paths(target_ws, session_id=target_id)['session'])
        fs_cfg = child_settings['overrides']['tool-filesystem']['config']
        search_cfg = child_settings['overrides']['tool-search']['config']
        assert fs_cfg['denied_write_paths'] == [str(repo / 'private'), str(worktree / 'private')]
        assert fs_cfg['denied_read_paths'] == [str(repo / 'secret'), str(worktree / 'secret')]
        assert search_cfg['denied_paths'] == [str(repo / 'secret'), str(worktree / 'secret')]

        bundle = SimpleNamespace(
            tools=[{'module': 'tool-filesystem', 'config': {}}, {'module': 'tool-search', 'config': {}}],
            agents={},
        )
        _apply_host_policy(bundle, SimpleNamespace(workspace=str(worktree), settings=child_settings, access_mode='ask'))
        mounted_fs = bundle.tools[0]['config']
        coordinator = SimpleNamespace(hooks=SimpleNamespace(emit=AsyncMock()))
        writer = WriteTool({**mounted_fs, 'working_dir': str(worktree)}, coordinator)
        reader = ReadTool({**mounted_fs, 'working_dir': str(worktree)}, coordinator)

        blocked_write = worktree / 'private' / 'blocked.txt'
        assert (await writer.execute({'file_path': str(blocked_write), 'content': 'nope'})).success is False
        assert not blocked_write.exists()
        assert (await reader.execute({'file_path': str(worktree / 'secret' / 'b.txt')})).success is False
        assert (await reader.execute({'file_path': str(repo / 'secret' / 'a.txt')})).success is False
    finally:
        await app.close()


async def test_named_filesystem_declaration_without_matching_bundle_instance_still_enforces_denials(tmp_path, monkeypatch):
    from pathlib import Path
    from amplifier_web.host.session import _apply_host_policy

    app, runtime, now, sid = await fixture(tmp_path, monkeypatch)
    try:
        ws = Path(app._session(sid)['workspace']).resolve()
        extra_allowed = (tmp_path / 'extra-allowed').resolve()
        private = (ws / 'private').resolve()
        secret = (ws / 'secret').resolve()
        for folder in (extra_allowed, private, secret):
            folder.mkdir(parents=True, exist_ok=True)

        owner_settings_path = settings_paths(ws, session_id=sid)['session']
        update_settings(owner_settings_path, lambda s: s.update(
            config={'tools': [{
                'module': 'tool-filesystem',
                'id': 'custom-fs',
                'config': {
                    'allowed_write_paths': [str(extra_allowed)],
                    'denied_write_paths': [str(private)],
                    'denied_read_paths': [str(secret)],
                },
            }]},
        ))

        record, _ = await create(app, sid, now[0])
        now[0] += 61
        await app.schedules.tick()
        run, = app.schedules.store.runs(sid)
        assert run['phase'] == 'accepted' and run['creationConfirmed']
        target_id = run['destinationSessionId']
        child_settings = read_yaml(settings_paths(ws, session_id=target_id)['session'])

        # Fresh bundle does NOT declare custom-fs — only standard tools.
        bundle = SimpleNamespace(
            tools=[
                {'module': 'tool-filesystem', 'config': {}},
                {'module': 'tool-apply-patch', 'config': {}},
                {'module': 'tool-image', 'config': {}},
                {'module': 'tool-search', 'config': {}},
            ],
            agents={},
        )
        _apply_host_policy(bundle, SimpleNamespace(workspace=str(ws), settings=child_settings, access_mode='ask'))
        fs_cfg, patch_cfg, image_cfg, search_cfg = (tool['config'] for tool in bundle.tools)
        assert str(private) in fs_cfg['denied_write_paths']
        assert str(private) in patch_cfg['denied_write_paths']
        assert str(private) in image_cfg['denied_write_paths']
        assert str(extra_allowed) not in fs_cfg['allowed_write_paths']
        assert str(secret) in search_cfg['grep']['denied_paths']
        assert str(secret) in search_cfg['glob']['denied_paths']
    finally:
        await app.close()


async def test_env_referenced_relative_denial_rebinds_and_unset_env_fails_closed(tmp_path, monkeypatch):
    from pathlib import Path
    from amplifier_module_tool_filesystem.read import ReadTool
    from amplifier_module_tool_filesystem.write import WriteTool
    from amplifier_web.host.session import _apply_host_policy

    monkeypatch.delenv('SCHEDULE_TEST_PRIVATE_DIR', raising=False)
    monkeypatch.delenv('SCHEDULE_TEST_UNSET_REQUIRED_DIR', raising=False)
    app, runtime, now, sid = await fixture(tmp_path, monkeypatch, managed=True)
    try:
        source_ws = Path(app._session(sid)['workspace']).resolve()
        (source_ws / 'private').mkdir(parents=True, exist_ok=True)
        (source_ws / 'private' / 'parent.txt').write_text('secret')

        owner_settings_path = settings_paths(source_ws, session_id=sid, global_only=True)['session']
        update_settings(owner_settings_path, lambda s: s.update(overrides={
            'tool-filesystem': {'config': {
                'denied_write_paths': ['${SCHEDULE_TEST_PRIVATE_DIR:-private}'],
                'denied_read_paths': ['${SCHEDULE_TEST_PRIVATE_DIR:-private}'],
            }},
        }))

        record, _ = await create(app, sid, now[0])
        now[0] += 61
        await app.schedules.tick()
        run, = app.schedules.store.runs(sid)
        assert run['phase'] == 'accepted' and run['creationConfirmed']
        target_id = run['destinationSessionId']
        target_ws = Path(app._session(target_id)['workspace']).resolve()
        (target_ws / 'private').mkdir(parents=True, exist_ok=True)
        (target_ws / 'private' / 'child.txt').write_text('secret')

        child_settings = read_yaml(settings_paths(target_ws, session_id=target_id, global_only=True)['session'])
        fs_cfg = child_settings['overrides']['tool-filesystem']['config']
        assert fs_cfg['denied_write_paths'] == [str(source_ws / 'private'), str(target_ws / 'private')]
        assert fs_cfg['denied_read_paths'] == [str(source_ws / 'private'), str(target_ws / 'private')]

        bundle = SimpleNamespace(tools=[{'module': 'tool-filesystem', 'config': {}}], agents={})
        _apply_host_policy(bundle, SimpleNamespace(workspace=str(target_ws), settings=child_settings, access_mode='ask'))
        mounted_fs = bundle.tools[0]['config']
        coordinator = SimpleNamespace(hooks=SimpleNamespace(emit=AsyncMock()))
        writer = WriteTool({**mounted_fs, 'working_dir': str(target_ws)}, coordinator)
        reader = ReadTool({**mounted_fs, 'working_dir': str(target_ws)}, coordinator)
        assert (await writer.execute({'file_path': str(source_ws / 'private' / 'x.txt'), 'content': 'no'})).success is False
        assert (await writer.execute({'file_path': str(target_ws / 'private' / 'x.txt'), 'content': 'no'})).success is False
        assert (await reader.execute({'file_path': str(source_ws / 'private' / 'parent.txt')})).success is False
        assert (await reader.execute({'file_path': str(target_ws / 'private' / 'child.txt')})).success is False

        # Now verify an unset required env reference fails closed as skipped (never unknown)
        # without creating a session or managed chat folder, and resumes cleanly once fixed.
        app.schedules.store.transition(sid, run['id'], ['accepted'], 'completed', now[0])
        update_settings(owner_settings_path, lambda s: s.update(overrides={
            'tool-filesystem': {'config': {
                'denied_read_paths': ['${SCHEDULE_TEST_UNSET_REQUIRED_DIR}'],
            }},
        }))
        before_sessions = len(app.state['sessions'])
        chats_dir = app.data_dir / 'chats'
        before_folders = set(chats_dir.iterdir()) if chats_dir.exists() else set()
        now[0] = app.schedules.store.get(sid, record['id'])['nextDue']
        await app.schedules.tick()
        saved = app.schedules.store.get(sid, record['id'])
        assert saved['status'] == 'needs_review'
        assert 'unset environment variable' in saved['reviewReason']
        failed_run = app.schedules.store.runs(sid)[0]
        assert failed_run['phase'] == 'skipped'
        assert len(app.state['sessions']) == before_sessions
        assert (set(chats_dir.iterdir()) if chats_dir.exists() else set()) == before_folders

        # Fixing the environment variable allows normal reviewed resume without reconciliation.
        monkeypatch.setenv('SCHEDULE_TEST_UNSET_REQUIRED_DIR', 'env-secret')
        preview = (await app.dispatch('schedule.preview', {
            'sessionId': sid,
            **{key: saved[key] for key in (
                'prompt', 'spec', 'kind', 'missedRunPolicy', 'notificationPolicy',
                'destination', 'newTaskTitle', 'newTaskMaxTurns',
            )},
        }))['result']
        resumed = (await app.dispatch('schedule.resume', {
            'sessionId': sid, 'id': record['id'], 'expectedRevision': saved['revision'],
            'previewHash': preview['previewHash'],
        }))['result']['schedule']
        assert resumed['status'] == 'active'
        now[0] = resumed['nextDue']
        await app.schedules.tick()
        next_run = app.schedules.store.runs(sid)[0]
        assert next_run['id'] != failed_run['id']
        assert next_run['phase'] == 'accepted' and next_run['creationConfirmed']
        resumed_ws = Path(app._session(next_run['destinationSessionId'])['workspace']).resolve()
        resumed_settings = read_yaml(settings_paths(resumed_ws, session_id=next_run['destinationSessionId'], global_only=True)['session'])
        assert resumed_settings['overrides']['tool-filesystem']['config']['denied_read_paths'] == [
            str(source_ws / 'env-secret'), str(resumed_ws / 'env-secret'),
        ]
    finally:
        await app.close()


@pytest.mark.parametrize('case', ['global_managed', 'global_workspace', 'project_workspace'])
async def test_inherited_session_denials_never_shadow_global_or_workspace_denials(tmp_path, monkeypatch, case):
    from pathlib import Path
    from amplifier_module_tool_filesystem.read import ReadTool
    from amplifier_module_tool_filesystem.write import WriteTool
    from amplifier_web.host.config import read_config
    from amplifier_web.host.session import _apply_host_policy

    managed = case == 'global_managed'
    app, runtime, now, sid = await fixture(tmp_path, monkeypatch, managed=managed)
    try:
        ws = Path(app._session(sid)['workspace']).resolve()
        broader_secret = ((tmp_path / 'global-secret') if case.startswith('global_') else (ws / 'ws-secret')).resolve()
        chat_secret = (ws / 'chat-secret').resolve()
        for folder in (broader_secret, chat_secret):
            folder.mkdir(parents=True, exist_ok=True)
            (folder / 'data.txt').write_text('secret')

        paths = settings_paths(ws, session_id=sid, global_only=managed)
        broader_scope = 'global' if case.startswith('global_') else 'project'
        update_settings(paths[broader_scope], lambda s: s.update(overrides={
            'tool-filesystem': {'config': {
                'denied_write_paths': [str(broader_secret)],
                'denied_read_paths': [str(broader_secret)],
            }},
            'tool-search': {'config': {
                'denied_paths': [str(broader_secret)],
                'grep': {'denied_paths': [str(broader_secret)]},
                'glob': {'denied_paths': [str(broader_secret)]},
            }},
        }))
        update_settings(paths['session'], lambda s: s.update(
            config={'tools': [
                {
                    'module': 'tool-filesystem',
                    'id': 'custom-fs',
                    'config': {
                        'denied_write_paths': [str(chat_secret)],
                        'denied_read_paths': [str(chat_secret)],
                    },
                },
                {
                    'module': 'tool-search',
                    'id': 'custom-search',
                    'config': {
                        'denied_paths': [str(chat_secret)],
                        'grep': {'denied_paths': [str(chat_secret)]},
                        'glob': {'denied_paths': [str(chat_secret)]},
                    },
                },
            ]},
        ))

        record, _ = await create(app, sid, now[0])
        now[0] += 61
        await app.schedules.tick()
        run, = app.schedules.store.runs(sid)
        assert run['phase'] == 'accepted' and run['creationConfirmed']
        target_id = run['destinationSessionId']
        target_ws = Path(app._session(target_id)['workspace']).resolve()

        # Compose with real scoped read_config so global + workspace + session precedence runs verbatim
        # for both default and named filesystem/search instances.
        cfg = read_config(target_ws, home=app.data_dir, session_id=target_id, global_only=managed)
        bundle = SimpleNamespace(
            tools=[
                {'module': 'tool-filesystem', 'config': {}},
                {'module': 'tool-filesystem', 'id': 'custom-fs', 'config': {}},
                {'module': 'tool-search', 'config': {}},
                {'module': 'tool-search', 'id': 'custom-search', 'config': {}},
            ],
            agents={},
        )
        _apply_host_policy(bundle, cfg)
        coordinator = SimpleNamespace(hooks=SimpleNamespace(emit=AsyncMock()))
        for tool_idx in (0, 1):
            mounted_fs = bundle.tools[tool_idx]['config']
            writer = WriteTool({**mounted_fs, 'working_dir': str(target_ws)}, coordinator)
            reader = ReadTool({**mounted_fs, 'working_dir': str(target_ws)}, coordinator)
            for folder in (broader_secret, chat_secret):
                probe = folder / f'write-{tool_idx}.txt'
                assert (await writer.execute({'file_path': str(probe), 'content': 'blocked'})).success is False
                assert not probe.exists()
                assert (await reader.execute({'file_path': str(folder / 'data.txt')})).success is False
        for tool_idx in (2, 3):
            search_cfg = bundle.tools[tool_idx]['config']
            for folder in (broader_secret, chat_secret):
                assert str(folder) in search_cfg['grep']['denied_paths']
                assert str(folder) in search_cfg['glob']['denied_paths']
    finally:
        await app.close()


@pytest.mark.parametrize('managed', [False, True])
async def test_session_module_denial_never_shadows_broader_named_search_row(tmp_path, monkeypatch, managed):
    from pathlib import Path
    from amplifier_web.host.config import read_config
    from amplifier_web.host.session import _apply_host_policy, _apply_settings

    app, runtime, now, sid = await fixture(tmp_path, monkeypatch, managed=managed)
    try:
        ws = Path(app._session(sid)['workspace']).resolve()
        broader_search_secret = (tmp_path / 'broader-search-secret').resolve()
        chat_search_secret = (ws / 'chat-search-secret').resolve()
        for folder in (broader_search_secret, chat_search_secret):
            folder.mkdir(parents=True, exist_ok=True)

        paths = settings_paths(ws, session_id=sid, global_only=managed)
        update_settings(paths['global'], lambda s: s.update(
            config={'tools': [{
                'module': 'tool-search',
                'id': 'custom-search',
                'config': {'denied_paths': [str(broader_search_secret)]},
            }]},
        ))
        update_settings(paths['session'], lambda s: s.update(
            modules={'tools': [{
                'module': 'tool-search',
                'config': {'denied_paths': [str(chat_search_secret)]},
            }]},
        ))

        record, _ = await create(app, sid, now[0])
        now[0] += 61
        await app.schedules.tick()
        run, = app.schedules.store.runs(sid)
        assert run['phase'] == 'accepted' and run['creationConfirmed']
        target_id = run['destinationSessionId']
        target_ws = Path(app._session(target_id)['workspace']).resolve()

        cfg = read_config(target_ws, home=app.data_dir, session_id=target_id, global_only=managed)
        bundle = SimpleNamespace(
            session={}, providers=[], hooks=[], agents={}, context={}, _pending_context={},
            tools=[{'module': 'tool-search', 'id': 'custom-search', 'config': {}}],
        )
        _apply_settings(bundle, cfg)
        _apply_host_policy(bundle, cfg)
        search_cfg = next(t['config'] for t in bundle.tools if t.get('id') == 'custom-search')
        assert str(broader_search_secret) in search_cfg['grep']['denied_paths']
        assert str(broader_search_secret) in search_cfg['glob']['denied_paths']
        assert str(chat_search_secret) in search_cfg['grep']['denied_paths']
        assert str(chat_search_secret) in search_cfg['glob']['denied_paths']
    finally:
        await app.close()
