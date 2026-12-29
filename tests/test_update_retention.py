import asyncio
import json
import os
from pathlib import Path
from types import SimpleNamespace
import pytest
from amplifier_web import update_retention as retention


def manager_fixture(tmp_path, monkeypatch):
    home = tmp_path / 'app'
    directory = home / 'updates'
    directory.mkdir(parents=True)
    names = [str(i) * 32 for i in range(1, 5)]
    project = home / ('runtime/q-' + 'a' * 32)
    project.mkdir(parents=True)
    for name in names:
        folder = directory / 'releases' / name
        folder.mkdir(parents=True)
        (folder / 'validated.json').write_text(json.dumps({'hostVersion': '0.1.0', 'sources': 1}))
        (folder / 'runtime-installed.json').write_text('[]')
        (folder / 'runtime-project.json').write_text(json.dumps({'project': project.name}))
    (directory / 'active.json').write_text(json.dumps({'current': names[0], 'previous': names[1]}))
    # A worker still using an older generation protects it independently of the pointer.
    from amplifier_web.generation_leases import acquire
    acquire(home, names[1], os.getpid())
    state = {'updates': {}}
    lifecycle = asyncio.Lock()
    manager = SimpleNamespace(home=home, directory=directory, service=SimpleNamespace(
        state=state, runtime_lifecycle=lambda: lifecycle, runtime_lifecycle_lock=lifecycle),
        busy=lambda: False, awaiting_restart=lambda: False)
    # Keep an otherwise unprotected generation through an external reference.
    state['referenced'] = str(directory / 'releases' / names[2])
    monkeypatch.setattr(retention, 'process_references', lambda home: '')
    monkeypatch.setattr(retention, 'configuration_references', lambda manager: state['referenced'])
    async def inspect(manager, *, timeout):
        return retention.process_references(manager.home) + retention.configuration_references(manager)
    async def verify(project, folder, *, timeout):
        pass
    monkeypatch.setattr(retention, 'inspect_references', inspect)
    monkeypatch.setattr(retention, 'verify_generation', verify)
    return manager, names, project


async def test_cleanup_keeps_current_live_worker_referenced_and_shared_runtime(tmp_path, monkeypatch):
    manager, names, project = manager_fixture(tmp_path, monkeypatch)
    result = await retention.reclaim(manager)
    assert result == {'removed': 1, 'retained': 3, 'generationCursor': names[3]}
    assert project.exists()
    for name in names[:3]:
        assert (manager.directory / 'releases' / name).exists()
    assert not (manager.directory / 'releases' / names[3]).exists()


async def test_cleanup_preview_completes_while_runtime_admission_is_occupied(tmp_path, monkeypatch):
    manager, names, project = manager_fixture(tmp_path, monkeypatch)
    async with manager.service.runtime_lifecycle():
        result = await asyncio.wait_for(retention.reclaim(manager, inspect_only=True), 2)
    assert result['complete'] is True
    assert [row['id'] for row in result['candidates']] == [names[3]]
    assert result['removed'] == 0
    assert all((manager.directory / 'releases' / name).exists() for name in names)
    assert project.exists()
    assert not (manager.directory / 'retired').exists()


@pytest.mark.parametrize('protection', ['active', 'configuration'])
async def test_cleanup_preview_never_authorizes_later_removal(tmp_path, monkeypatch, protection):
    manager, names, project = manager_fixture(tmp_path, monkeypatch)
    preview = await retention.reclaim(manager, inspect_only=True)
    selected = {row['id'] for row in preview['candidates']}
    assert selected == {names[3]}
    if protection == 'active':
        (manager.directory / 'active.json').write_text(json.dumps({
            'current': names[3], 'previous': names[0]}))
    else:
        manager.service.state['referenced'] += '\n' + str(manager.directory / 'releases' / names[3])
    result = await retention.reclaim(manager, selected=selected)
    assert result['removed'] == 0
    assert all((manager.directory / 'releases' / name).exists() for name in names)
    assert project.exists()


async def test_unknown_references_or_modified_receipts_never_trigger_removal(tmp_path, monkeypatch):
    manager, names, project = manager_fixture(tmp_path, monkeypatch)
    def unavailable(home):
        raise ValueError('cannot inspect processes')
    monkeypatch.setattr(retention, 'process_references', unavailable)
    result = await retention.reclaim(manager)
    assert result['removed'] == 0
    monkeypatch.setattr(retention, 'process_references', lambda home: str(manager.directory / 'releases' / names[3]))
    assert (await retention.reclaim(manager))['removed'] == 0
    monkeypatch.setattr(retention, 'process_references', lambda home: '')
    (manager.directory / 'releases' / names[3] / 'validated.json').write_text('unknown receipt')
    assert (await retention.reclaim(manager))['removed'] == 0
    assert project.exists()


@pytest.mark.parametrize(('failure', 'stage', 'reason'), [
    (TimeoutError('private timeout detail'), 'inspection', 'timeout'),
    (retention.ProbeFailure('process-failed'), 'inspection', 'process-failed'),
    (retention.ProbeFailure('invalid-response'), 'inspection', 'invalid-response'),
    (ValueError('private configuration path'), 'inspection', 'unavailable'),
    (ValueError('private generation path'), 'protected-generations', 'unavailable'),
])
async def test_reference_failure_keeps_storage_and_reports_only_bounded_facts(
        tmp_path, monkeypatch, failure, stage, reason):
    manager, names, project = manager_fixture(tmp_path, monkeypatch)
    async def inspect(*args, **kwargs):
        raise failure
    def protect(*args):
        raise failure
    monkeypatch.setattr(retention, 'inspect_references' if stage == 'inspection' else 'protected_generations',
                        inspect if stage == 'inspection' else protect)
    result = await retention.reclaim(manager, inspect_only=True)
    detail = result['referenceFailure']
    assert (detail['stage'], detail['reason']) == (stage, reason)
    assert 0 <= detail['elapsedMs'] < 2000
    assert result['complete'] is False and result['candidates'] == []
    assert 'private' not in json.dumps(result)
    assert all((manager.directory / 'releases' / name).is_dir() for name in names)
    assert project.exists()


async def test_live_generation_lease_prevents_cleanup_while_unrelated_work_continues(tmp_path, monkeypatch):
    import os
    from amplifier_web.generation_leases import acquire
    manager, names, project = manager_fixture(tmp_path, monkeypatch)
    manager.busy = lambda: True
    folder=manager.directory/'releases'/names[3]
    marker=json.loads((folder/'validated.json').read_text())
    marker['generationSchema']=1
    (folder/'validated.json').write_text(json.dumps(marker))
    lease=acquire(manager.home,names[3],os.getpid())
    assert (await retention.reclaim(manager))['removed']==0
    lease.unlink()
    assert (await retention.reclaim(manager))['removed']==1
    assert project.exists()


async def test_retained_environment_keeps_earlier_editable_sources(tmp_path, monkeypatch):
    manager,names,project=manager_fixture(tmp_path,monkeypatch)
    current=manager.directory/'releases'/names[0]
    earlier=manager.directory/'releases'/names[3]
    (current/'runtime-installed.json').write_text(json.dumps([{'path':str(earlier/'foundation/cache/module')}]))
    assert (await retention.reclaim(manager))['removed']==0
    assert earlier.exists()


async def test_slow_qualification_does_not_block_activation_and_new_pointer_is_kept(tmp_path, monkeypatch):
    manager, names, project = manager_fixture(tmp_path, monkeypatch)
    inspecting, proceed = asyncio.Event(), asyncio.Event()
    async def verify(project, folder, *, timeout):
        inspecting.set()
        await proceed.wait()
    monkeypatch.setattr(retention, 'verify_generation', verify)
    cleanup = asyncio.create_task(retention.reclaim(manager))
    await asyncio.wait_for(inspecting.wait(), 1)
    async with asyncio.timeout(1):
        async with manager.service.runtime_lifecycle():
            (manager.directory / 'active.json').write_text(json.dumps({
                'current': names[3], 'previous': names[0]}))
    proceed.set()
    result = await asyncio.wait_for(cleanup, 1)
    assert result['removed'] == 0
    assert (manager.directory / 'releases' / names[3]).exists()


async def test_scheduled_retirement_does_not_wrap_inspection_in_lifecycle(tmp_path, monkeypatch):
    from amplifier_web.updates import UpdateManager
    manager, names, project = manager_fixture(tmp_path, monkeypatch)
    manager.closed = False
    published = []
    async def no_delay(seconds):
        pass
    async def verify(project, folder, *, timeout):
        assert not manager.service.runtime_lifecycle_lock.locked()
    async def publish(**values):
        published.append(values)
    from amplifier_web import storage_cleanup
    async def policy_run(service, identity, *, automatic):
        assert service is manager.service and automatic
        return await retention.reclaim(manager)
    monkeypatch.setattr(storage_cleanup, 'run', policy_run)
    monkeypatch.setattr(retention, 'verify_generation', verify)
    monkeypatch.setattr(asyncio, 'sleep', no_delay)
    manager.publish = publish
    await UpdateManager.retire_storage(manager)
    assert published[0]['storage']['removed'] == 1
    assert published[0]['storage']['durationMs'] >= 0


@pytest.mark.parametrize('pending', ['pendingRelease', 'pendingApp', 'pendingSmartTools'])
async def test_pending_update_defers_all_storage_inspection(tmp_path, monkeypatch, pending):
    manager, names, project = manager_fixture(tmp_path, monkeypatch)
    manager.service.state['updates'][pending] = names[3]
    async def unexpected(*args, **kwargs):
        pytest.fail('Pending update must take precedence over historical inspection')
    monkeypatch.setattr(retention, 'inspect_references', unexpected)
    assert (await retention.reclaim(manager))['removed'] == 0
    assert all((manager.directory / 'releases' / name).exists() for name in names)


@pytest.mark.parametrize('protection', ['pending', 'lease', 'configuration', 'process', 'graph', 'receipt'])
async def test_new_protection_during_inspection_is_rechecked_before_removal(tmp_path, monkeypatch, protection):
    manager, names, project = manager_fixture(tmp_path, monkeypatch)
    folder = manager.directory / 'releases' / names[3]
    async def verify(project, candidate, *, timeout):
        assert not manager.service.runtime_lifecycle_lock.locked()
        if protection == 'pending':
            manager.service.state['updates']['pendingRelease'] = names[3]
        elif protection == 'lease':
            from amplifier_web.generation_leases import acquire
            acquire(manager.home, names[3], os.getpid())
        elif protection == 'configuration':
            manager.service.state['referenced'] += str(folder)
        elif protection == 'process':
            monkeypatch.setattr(retention, 'process_references', lambda home: str(folder))
        elif protection == 'graph':
            current = manager.directory / 'releases' / names[0]
            (current / 'runtime-installed.json').write_text(json.dumps([{'path': str(folder / 'source')}]))
        else:
            (folder / 'validated.json').write_text('{}')
    monkeypatch.setattr(retention, 'verify_generation', verify)
    assert (await retention.reclaim(manager))['removed'] == 0
    assert folder.exists()


async def test_final_reference_timeout_retains_candidate_and_releases_admission(tmp_path, monkeypatch):
    manager, names, project = manager_fixture(tmp_path, monkeypatch)
    async def inspect(manager, *, timeout):
        if manager.service.runtime_lifecycle_lock.locked():
            assert timeout <= retention.REFERENCE_SECONDS
            raise TimeoutError()
        return manager.service.state['referenced']
    monkeypatch.setattr(retention, 'inspect_references', inspect)
    assert (await retention.reclaim(manager))['removed'] == 0
    assert (manager.directory / 'releases' / names[3]).exists()
    assert not manager.service.runtime_lifecycle_lock.locked()


@pytest.mark.parametrize('delayed_call', [2, 3])
async def test_delayed_final_reference_snapshot_cannot_retire_newly_used_copy(
        tmp_path, monkeypatch, delayed_call):
    manager, names, project = manager_fixture(tmp_path, monkeypatch)
    folder = manager.directory / 'releases' / names[3]
    calls, now = 0, 100.0
    monkeypatch.setattr(retention, 'time', SimpleNamespace(monotonic=lambda: now))

    async def inspect(manager, *, timeout):
        nonlocal calls, now
        calls += 1
        snapshot = manager.service.state['referenced']
        if calls == delayed_call:
            assert manager.service.runtime_lifecycle_lock.locked()
            # The worker completed before this reference appeared, but host
            # delivery exceeded the final check's original end-to-end budget.
            manager.service.state['referenced'] += str(folder)
            now += timeout + .1
        return snapshot

    monkeypatch.setattr(retention, 'inspect_references', inspect)
    assert (await retention.reclaim(manager))['removed'] == 0
    assert calls == delayed_call and folder.exists() and project.exists()
    assert not manager.service.runtime_lifecycle_lock.locked()


async def test_batch_limit_advances_past_unverifiable_generations(tmp_path, monkeypatch):
    manager, names, project = manager_fixture(tmp_path, monkeypatch)
    manager.service.state['referenced'] = ''
    monkeypatch.setattr(retention, 'MAX_CANDIDATES', 1)
    verified = []
    async def verify(project, folder, *, timeout):
        verified.append(folder.name)
        raise TimeoutError()
    monkeypatch.setattr(retention, 'verify_generation', verify)
    assert (await retention.reclaim(manager))['removed'] == 0
    assert verified == [names[2]]
    assert (await retention.reclaim(manager))['removed'] == 0
    assert verified == names[2:]


async def test_slow_removal_does_not_block_admission_and_cancelled_removal_resumes(tmp_path, monkeypatch):
    manager, names, project = manager_fixture(tmp_path, monkeypatch)
    entered, proceed = asyncio.Event(), asyncio.Event()
    remove = retention.remove_retired
    async def delayed(manager, entry, *, timeout):
        entered.set()
        await proceed.wait()
        await remove(manager, entry, timeout=timeout)
    monkeypatch.setattr(retention, 'remove_retired', delayed)
    cleanup = asyncio.create_task(retention.reclaim(manager))
    await asyncio.wait_for(entered.wait(), 2)
    async with asyncio.timeout(1):
        async with manager.service.runtime_lifecycle():
            pass  # Runtime activation remains admissible during recursive deletion.
    cleanup.cancel()
    with pytest.raises(asyncio.CancelledError):
        await cleanup
    assert not manager.service.runtime_lifecycle_lock.locked()
    assert not (manager.directory / 'releases' / names[3]).exists()
    entries = list((manager.directory / 'retired').iterdir())
    assert len(entries) == 1
    assert (entries[0] / 'payload' / 'release').is_dir()
    assert json.loads((entries[0] / 'retirement.json').read_text())['phase'] == 'retired'
    assert project.exists()  # Shared with protected generations; never renamed.
    monkeypatch.setattr(retention, 'remove_retired', remove)
    assert (await retention.reclaim(manager))['removed'] == 1
    assert not entries[0].exists()


async def test_partial_retirement_keeps_payload_and_original_runtime(tmp_path, monkeypatch):
    manager, names, project = manager_fixture(tmp_path, monkeypatch)
    folder = manager.directory / 'releases' / names[3]
    unique = project.parent / ('q-' + 'b' * 32)
    unique.mkdir()
    (folder / 'runtime-project.json').write_text(json.dumps({'project': unique.name}))
    rename = Path.rename
    def fail_runtime(path, target):
        if path == unique:
            raise OSError('Synthetic rename failure')
        return rename(path, target)
    monkeypatch.setattr(Path, 'rename', fail_runtime)
    assert (await retention.reclaim(manager))['removed'] == 0
    assert unique.exists()
    entries = list((manager.directory / 'retired').iterdir())
    assert len(entries) == 1
    assert (entries[0] / 'payload' / 'release').is_dir()
    assert json.loads((entries[0] / 'retirement.json').read_text())['phase'] == 'retiring'
    assert (await retention.reclaim(manager))['removed'] == 0
    assert entries[0].exists()
    assert unique.exists()


async def test_retirement_removes_only_unshared_runtime_and_keeps_protected_projects(tmp_path, monkeypatch):
    manager, names, project = manager_fixture(tmp_path, monkeypatch)
    folder = manager.directory / 'releases' / names[3]
    unique = project.parent / ('q-' + 'b' * 32)
    unique.mkdir()
    (unique / 'payload').write_text('synthetic installed package')
    (folder / 'runtime-project.json').write_text(json.dumps({'project': unique.name}))
    result = await retention.reclaim(manager)
    assert result['removed'] == 1
    assert not folder.exists()
    assert not unique.exists()
    assert project.exists()
    assert all((manager.directory / 'releases' / name).exists() for name in names[:3])
    assert not list((manager.directory / 'retired').iterdir())


async def test_incomplete_retirements_do_not_starve_later_storage_after_restart(tmp_path, monkeypatch):
    manager, names, project = manager_fixture(tmp_path, monkeypatch)
    retired = manager.directory / 'retired'
    for digit in ('1', '2'):
        entry = retired / (digit * 32)
        entry.mkdir(parents=True)
        (entry / 'retirement.json').write_text(json.dumps({'schema': 1, 'phase': 'retiring'}))
    folder = manager.directory / 'releases' / names[3]
    entry = retention.retire(manager, folder, project, remove_project=False)
    # Give the complete entry a stable identity after both incomplete entries.
    entry = entry.rename(retired / ('f' * 32))
    monkeypatch.setattr(retention, 'MAX_CANDIDATES', 1)
    for _ in range(2):
        result = await retention.reclaim(manager)
        assert result['removed'] == 0
        manager.service.state['updates']['storage'] = result
        del manager._retired_cursor  # Restart reconstructs the saved cursor.
    assert (await retention.reclaim(manager))['removed'] == 1
    assert not entry.exists()
    assert (retired / ('1' * 32)).exists()
    assert (retired / ('2' * 32)).exists()


async def test_incomplete_retirements_leave_budget_for_unretired_generations(tmp_path, monkeypatch):
    manager, names, project = manager_fixture(tmp_path, monkeypatch)
    retired = manager.directory / 'retired'
    for index in range(retention.MAX_CANDIDATES):
        entry = retired / f'{index:032x}'
        entry.mkdir(parents=True)
        (entry / 'retirement.json').write_text(json.dumps({'schema': 1, 'phase': 'retiring'}))
    result = await retention.reclaim(manager)
    assert result['removed'] == 1
    assert not (manager.directory / 'releases' / names[3]).exists()
    assert len(list(retired.iterdir())) == retention.MAX_CANDIDATES
    assert all((manager.directory / 'releases' / name).exists() for name in names[:3])
    assert project.exists()


@pytest.mark.parametrize('late', [False, True])
async def test_modern_runtime_still_respects_external_project_references(tmp_path, monkeypatch, late):
    manager, names, project = manager_fixture(tmp_path, monkeypatch)
    folder = manager.directory / 'releases' / names[3]
    data = json.loads((folder / 'validated.json').read_text())
    data['generationSchema'] = 1
    (folder / 'validated.json').write_text(json.dumps(data))
    if late:
        async def verify(project, folder, *, timeout):
            manager.service.state['referenced'] += str(project)
        monkeypatch.setattr(retention, 'verify_generation', verify)
    else:
        manager.service.state['referenced'] += str(project)
    assert (await retention.reclaim(manager))['removed'] == 0
    assert folder.exists()
    assert project.exists()


@pytest.mark.parametrize('cancel', [False, True])
async def test_readonly_probe_is_terminated_on_timeout_or_cancellation(tmp_path, monkeypatch, cancel):
    import sys
    original = asyncio.create_subprocess_exec
    created, spawned = asyncio.Event(), []
    parent_loop = asyncio.get_running_loop()
    async def create(*args, **kwargs):
        proc = await original(sys.executable, '-c', 'import time; time.sleep(60)', **kwargs)
        spawned.append(proc)
        parent_loop.call_soon_threadsafe(created.set)
        return proc
    monkeypatch.setattr(asyncio, 'create_subprocess_exec', create)
    task = asyncio.create_task(retention._probe('generation', {}, timeout=60 if cancel else 0.1))
    await asyncio.wait_for(created.wait(), 2)
    if cancel:
        task.cancel()
    with pytest.raises(asyncio.CancelledError if cancel else TimeoutError):
        await asyncio.wait_for(task, 2)
    assert spawned[0].returncode is not None


async def test_real_probe_checks_receipts_and_private_configuration(tmp_path, monkeypatch):
    home, shared = tmp_path / 'app', tmp_path / 'shared'
    monkeypatch.setenv('AMPLIFIER_HOME', str(shared))
    settings = home / 'config' / 'settings.yaml'
    settings.parent.mkdir(parents=True)
    paths = [home / 'updates/releases' / ('b' * 32), home / 'runtime' / ('q-' + 'c' * 32),
             home / 'smart-tools/installs' / ('d' * 24)]
    paths.append(home / 'runtime' / 'legacy.project-name')
    for path in paths:
        path.mkdir(parents=True)
    settings.write_text(json.dumps({'paths': [str(path / 'subdir') for path in paths],
                                    'private': 'unrelated-private-setting'}))
    result = await retention._probe('references', {'home': str(home), 'workspaces': []}, timeout=3)
    assert result == sorted(map(str, paths))
    folder = tmp_path / 'receipt'
    folder.mkdir()
    (folder / 'runtime-installed.json').write_text('[]')
    await retention._probe('generation', {'project': str(tmp_path / 'empty'), 'folder': str(folder)}, timeout=3)
    (folder / 'runtime-installed.json').write_text('[{"name": "missing"}]')
    with pytest.raises(ValueError, match='could not be verified'):
        await retention._probe('generation', {'project': str(tmp_path / 'empty'), 'folder': str(folder)}, timeout=3)


@pytest.mark.parametrize('plan_name', ['configuration.json', 'effective-configuration.json'])
async def test_saved_session_module_source_protects_generation_from_retirement(tmp_path, monkeypatch, plan_name):
    manager, names, project = manager_fixture(tmp_path, monkeypatch)
    folder = manager.directory / 'releases' / names[3]
    tools = folder / 'foundation/cache' / 'example' / 'modules/read-only'
    tools.mkdir(parents=True)
    override = manager.home / 'sessions' / 'saved-original' / plan_name
    override.parent.mkdir(parents=True)
    override.write_text(json.dumps({'tools': [{'module': 'read-only', 'source': str(tools),
                                              'config': {'private': 'not-probe-output'}}]}))
    monkeypatch.setenv('AMPLIFIER_HOME', str(tmp_path / 'shared'))
    async def actual(manager, *, timeout):
        return await retention._probe('references', {'home': str(manager.home), 'workspaces': []}, timeout=timeout)
    monkeypatch.setattr(retention, 'inspect_references', actual)
    result = await retention.reclaim(manager, selected={names[3]})
    assert result['removed'] == 0 and tools.is_dir()
    references = await actual(manager, timeout=3)
    assert str(folder) in references
    assert 'not-probe-output' not in str(references) and str(tools) not in str(references)
    # Moving the saved reference frees the old generation independently.
    override.write_text(json.dumps({'tools': [{'module': 'read-only', 'source': 'git+https://example.invalid/read-only'}]}))
    assert (await retention.reclaim(manager, selected={names[3]}))['removed'] == 1
    assert not folder.exists() and project.is_dir()


@pytest.mark.parametrize('malformed', [False, True])
async def test_release_retirement_rechecks_new_session_plan_before_removal(tmp_path, monkeypatch, malformed):
    manager, names, _ = manager_fixture(tmp_path, monkeypatch)
    folder = manager.directory / 'releases' / names[3]
    monkeypatch.setenv('AMPLIFIER_HOME', str(tmp_path / 'shared'))

    async def actual(manager, *, timeout):
        return await retention._probe('references', {'home': str(manager.home), 'workspaces': []}, timeout=timeout)

    async def add_plan(project, candidate, *, timeout):
        assert candidate == folder
        plan = manager.home / 'sessions' / 'new-fork' / 'configuration.json'
        plan.parent.mkdir(parents=True)
        plan.write_text('private-incomplete-plan' if malformed else json.dumps({
            'hooks': [{'module': 'local-hook', 'source': (folder / 'local-hook').as_uri()}]}))

    monkeypatch.setattr(retention, 'inspect_references', actual)
    monkeypatch.setattr(retention, 'verify_generation', add_plan)
    result = await retention.reclaim(manager, selected={names[3]})
    assert result['removed'] == 0 and folder.is_dir()
    assert 'private-incomplete-plan' not in str(result)


@pytest.mark.parametrize('spelling', ['file-uri', 'file-subdirectory', 'dot-segment', 'home', 'workspace'])
async def test_plan_aliases_protect_the_exact_candidate(tmp_path, monkeypatch, spelling):
    home = tmp_path / 'app with spaces'
    workspace = tmp_path / 'workspace'
    folder = home / 'updates/releases' / ('a' * 32)
    folder.mkdir(parents=True)
    workspace.mkdir()
    monkeypatch.setenv('HOME', str(tmp_path))
    monkeypatch.setenv('USERPROFILE', str(tmp_path))
    monkeypatch.setenv('AMPLIFIER_HOME', str(tmp_path / 'shared'))
    source = {
        'file-uri': (folder / 'module').as_uri(),
        'file-subdirectory': home.as_uri() + '#subdirectory=updates/releases/' + folder.name + '/module',
        'dot-segment': str(tmp_path / 'workspace' / '..' / folder.relative_to(tmp_path)),
        'home': str(Path('~') / folder.relative_to(tmp_path)),
        'workspace': os.path.relpath(folder, workspace),
    }[spelling]
    saved = home / 'sessions/original/configuration.json'
    saved.parent.mkdir(parents=True)
    saved.write_text(json.dumps({'tools': [{'module': 'old-tool', 'source': source}]}))
    assert await retention._probe('references', {'home': str(home), 'workspaces': [str(workspace)]},
                                  timeout=3) == [str(folder)]


def test_case_insensitive_probe_returns_the_storage_owners_spelling(tmp_path, monkeypatch):
    import ntpath
    folder = tmp_path / 'runtime' / 'Legacy.PreQualified'
    folder.mkdir(parents=True)
    short = folder.with_name('Legacy')
    short.mkdir()
    # Test the Windows comparison policy in the POSIX qualification guest.
    monkeypatch.setattr(os.path, 'normcase', ntpath.normcase)
    monkeypatch.setattr(retention, 'process_references', lambda home: '')
    monkeypatch.setattr(retention, 'configuration_references', lambda manager: str(folder).upper() + '/source')
    assert retention.storage_references(SimpleNamespace(home=tmp_path)) == sorted(map(str, (short, folder)))


@pytest.mark.parametrize('link_target', ['old-module', 'loop'])
async def test_saved_module_link_keeps_generation_until_repointed(tmp_path, monkeypatch, link_target):
    manager, names, _ = manager_fixture(tmp_path, monkeypatch)
    old = manager.directory / 'releases' / names[3]
    module = old / 'tool'
    module.mkdir()
    link = tmp_path / 'workspace' / 'pinned-tool'
    link.parent.mkdir()
    link.symlink_to(module if link_target == 'old-module' else link, target_is_directory=True)
    plan = manager.home / 'sessions/chat/configuration.json'
    plan.parent.mkdir(parents=True)
    plan.write_text(json.dumps({'tools': [{'module': 'pinned', 'source': str(link)}]}))
    monkeypatch.setenv('AMPLIFIER_HOME', str(tmp_path / 'shared'))

    async def actual(manager, *, timeout):
        return await retention._probe('references', {'home': str(manager.home), 'workspaces': []}, timeout=timeout)
    monkeypatch.setattr(retention, 'inspect_references', actual)
    assert (await retention.reclaim(manager, selected={old.name}))['removed'] == 0
    assert module.is_dir()
    replacement = tmp_path / 'replacement'
    replacement.mkdir()
    link.unlink()
    link.symlink_to(replacement, target_is_directory=True)
    # Unrelated data may contain an invalid link; only declared module
    # sources are resolved against the filesystem.
    unrelated = tmp_path / 'unrelated'
    unrelated.symlink_to(unrelated, target_is_directory=True)
    plan.write_text(json.dumps({'tools': [{'module': 'pinned', 'source': str(link),
                                          'config': {'path': str(unrelated)}}]}))
    assert (await retention.reclaim(manager, selected={old.name}))['removed'] == 1
    assert link.resolve() == replacement and not old.exists()


async def test_previous_pointer_and_old_rollback_intent_do_not_retain_unused_generation(tmp_path, monkeypatch):
    manager, names, project = manager_fixture(tmp_path, monkeypatch)
    lease, = (manager.directory / 'worker-leases').glob('*.json')
    lease.unlink()
    manager.service.state['updates']['pendingRollback'] = names[1]
    result = await retention.reclaim(manager)
    assert result['removed'] == 2 and result['retained'] == 2
    assert not (manager.directory / 'releases' / names[1]).exists()
    assert (manager.directory / 'releases' / names[0]).exists()
    assert (manager.directory / 'releases' / names[2]).exists()
    assert project.exists()


async def test_dormant_native_session_settings_protects_generation(tmp_path, monkeypatch):
    manager, names, _ = manager_fixture(tmp_path, monkeypatch)
    old = manager.directory / 'releases' / names[3]
    shared = tmp_path / 'shared'
    dormant = shared / 'projects' / '-dormant-cli-workspace' / 'sessions' / 'cli-session-1' / 'settings.yaml'
    dormant.parent.mkdir(parents=True)
    dormant.write_text(f'module_source: {old}/foundation/cache/mod\n')
    monkeypatch.setenv('AMPLIFIER_HOME', str(shared))

    async def actual(mgr, *, timeout):
        return await retention._probe('references', {'home': str(mgr.home), 'workspaces': []}, timeout=timeout)

    monkeypatch.setattr(retention, 'inspect_references', actual)
    res = await retention.reclaim(manager, selected={old.name})
    assert 'referenceFailure' not in res
    assert res['removed'] == 0
    assert old.exists()


async def test_real_inspect_references_probe_populates_and_reuses_plan_cache(tmp_path, monkeypatch):
    real_inspect = retention.inspect_references
    manager, names, _ = manager_fixture(tmp_path, monkeypatch)
    old = manager.directory / 'releases' / names[3]
    plan = manager.home / 'sessions' / 'chat-cache' / 'configuration.json'
    plan.parent.mkdir(parents=True)
    plan.write_text(json.dumps({'bundle': 'work', 'note': 'clean'}))
    monkeypatch.setenv('AMPLIFIER_HOME', str(tmp_path / 'shared'))
    manager._reference_plan_cache = {}
    try:
        first = await real_inspect(manager, timeout=retention.INITIAL_REFERENCE_SECONDS)
        assert first == []
        assert str(plan) in manager._reference_plan_cache
        # Reusing the populated cache through the real subprocess probe detects a newly edited plan.
        plan.write_text(json.dumps({'bundle': 'work', 'pin': str(old) + '/module'}))
        second = await real_inspect(manager, timeout=retention.INITIAL_REFERENCE_SECONDS)
        assert str(old) in second
    finally:
        manager._reference_plan_cache = None


async def test_initial_reference_inspection_uses_initial_budget_and_final_keeps_two_second_budget(tmp_path, monkeypatch):
    manager, names, _ = manager_fixture(tmp_path, monkeypatch)
    seen = []

    async def inspect(mgr, *, timeout):
        seen.append((mgr.service.runtime_lifecycle_lock.locked(), timeout))
        return mgr.service.state['referenced']

    monkeypatch.setattr(retention, 'inspect_references', inspect)
    result = await retention.reclaim(manager, selected={names[3]})
    assert result['removed'] == 1
    assert len(seen) == 3
    assert seen[0][0] is False and retention.REFERENCE_SECONDS < seen[0][1] <= retention.INITIAL_REFERENCE_SECONDS
    assert all(locked and timeout <= retention.REFERENCE_SECONDS for locked, timeout in seen[1:])


def test_per_pass_plan_cache_skips_unchanged_json_parses_and_tracks_changes(tmp_path, monkeypatch):
    home = tmp_path / 'home'
    old = home / 'updates' / 'releases' / ('a' * 32)
    old.mkdir(parents=True)
    link = tmp_path / 'workspace' / 'tool-link'
    target_a = tmp_path / 'safe-target'
    target_a.mkdir(parents=True)
    link.parent.mkdir(parents=True)
    link.symlink_to(target_a, target_is_directory=True)
    plan_a = home / 'sessions' / 'chat-1' / 'configuration.json'
    plan_b = home / 'sessions' / 'chat-2' / 'effective-configuration.json'
    plan_a.parent.mkdir(parents=True)
    plan_b.parent.mkdir(parents=True)
    plan_a.write_text(json.dumps({'tools': [{'module': 't', 'source': str(link)}]}))
    plan_b.write_text(json.dumps({'bundle': 'work', 'notes': 'no storage refs'}))
    monkeypatch.setenv('AMPLIFIER_HOME', str(tmp_path / 'shared'))
    monkeypatch.setattr(retention, 'process_references', lambda _home: '')
    monkeypatch.setattr(retention, 'configuration_references', lambda _mgr: '')

    parse_calls = 0
    real_loads = json.loads

    def counting_loads(text, *args, **kwargs):
        nonlocal parse_calls
        parse_calls += 1
        return real_loads(text, *args, **kwargs)

    monkeypatch.setattr(retention.json, 'loads', counting_loads)
    mgr = SimpleNamespace(home=home, service=SimpleNamespace(state={'sessions': []}))

    # Pass 1: parses both saved plans once and caches them.
    first = retention.storage_references(mgr, plan_cache={})
    assert first['references'] == [] and parse_calls == 2
    cache = first['planCache']

    # Pass 2: unchanged plans -> zero json.loads calls, yet repointing symlink is detected!
    link.unlink()
    link.symlink_to(old, target_is_directory=True)
    second = retention.storage_references(mgr, plan_cache=cache)
    assert second['references'] == [str(old)] and parse_calls == 2
    cache = second['planCache']

    # Pass 3: modifying plan_b invalidates only plan_b (1 parse, not 2).
    plan_b.write_text(json.dumps({'bundle': 'work', 'extra': str(old) + '/sub'}))
    third = retention.storage_references(mgr, plan_cache=cache)
    assert third['references'] == [str(old)] and parse_calls == 3
    cache = third['planCache']

    # Pass 3b: repointing link away still replays plan_b's cached match with zero parses.
    link.unlink()
    link.symlink_to(target_a, target_is_directory=True)
    replayed = retention.storage_references(mgr, plan_cache=cache)
    assert replayed['references'] == [str(old)] and parse_calls == 3
    cache = replayed['planCache']

    # Pass 4: adding a new candidate release invalidates the candidate key so plans re-scan.
    new_rel = home / 'updates' / 'releases' / ('b' * 32)
    new_rel.mkdir(parents=True)
    fourth = retention.storage_references(mgr, plan_cache=cache)
    assert parse_calls == 5 and str(old) in fourth['references']


def test_windows_process_references_delegates_to_application_process_text(tmp_path, monkeypatch):
    from amplifier_web import application_retention

    home = tmp_path / 'AppHome'
    home.mkdir()
    resolved = str(home.resolve())
    sample = f'C:\\Other\\unrelated.exe --flag\n{resolved}\\updates\\releases\\aaa\\python.exe --run\n'
    monkeypatch.setattr(retention, 'os', SimpleNamespace(name='nt', path=os.path))
    monkeypatch.setattr(application_retention, 'process_text', lambda: sample)
    monkeypatch.setattr(retention.subprocess, 'run', lambda *a, **k: pytest.fail('Must not invoke ps on Windows'))

    matched = retention.process_references(home)
    assert matched == f'{resolved}\\updates\\releases\\aaa\\python.exe --run'


def test_retire_passes_owned_root_and_cleans_empty_entry_on_receipt_failure(tmp_path, monkeypatch):
    from amplifier_web import deployment

    home = tmp_path / 'app'
    updates = home / 'updates'
    src = updates / 'a' / ('a' * 32) / 'payload'
    src.mkdir(parents=True)
    (src / 'item.txt').write_text('ok')
    manager = SimpleNamespace(home=home, directory=updates)

    seen_owned = []
    real_write = deployment.write_private

    def failing_write(path, text, *, owned_root=None):
        seen_owned.append(owned_root)
        raise OSError('simulated receipt failure')

    monkeypatch.setattr(deployment, 'write_private', failing_write)
    with pytest.raises(OSError, match='simulated receipt failure'):
        retention.retire(
            manager, src, None, remove_project=False,
            generation='a' * 32, measurement={'stamp': '0' * 64}, kind='application',
        )
    assert seen_owned == [home]
    assert src.exists()
    assert list((updates / 'retired').iterdir()) == []

    # Success path also forwards owned_root.
    seen_owned.clear()

    def tracking_write(path, text, *, owned_root=None):
        seen_owned.append(owned_root)
        return real_write(path, text, owned_root=owned_root)

    monkeypatch.setattr(deployment, 'write_private', tracking_write)
    entry = retention.retire(
        manager, src, None, remove_project=False,
        generation='a' * 32, measurement={'stamp': '0' * 64}, kind='application',
    )
    assert seen_owned == [home]
    assert (entry / 'retirement.json').is_file()


def test_protected_generations_matches_windows_equivalent_path_spellings():
    root = r'C:\Users\Owner\AppData\Local\Amplifier\app\updates\releases'
    pattern = retention._generation_source_pattern(root, windows=True)
    gen_a, gen_b, gen_c, gen_d = 'a' * 32, 'b' * 32, 'c' * 32, 'd' * 32
    text = '\n'.join([
        rf'{root}\{gen_a}\src',
        rf'c:\users\owner\appdata\local\amplifier\app\updates\releases\{gen_b}\src',
        f'C:/Users/Owner/AppData/Local/Amplifier/app/updates/releases/{gen_c}/src',
        json.dumps({'path': rf'{root}\{gen_d}\src'}),
        rf'C:\Other\updates\releases\{"f" * 32}\src',
    ])
    found = {m.lower() for m in pattern.findall(text)}
    assert found == {gen_a, gen_b, gen_c, gen_d}


def test_windows_process_references_and_storage_references_match_json_escaped_command_lines(tmp_path, monkeypatch):
    from amplifier_web import application_retention

    home = tmp_path / 'AppHome'
    gen = 'a' * 32
    release = home / 'updates/releases' / gen
    release.mkdir(parents=True)
    shared = tmp_path / 'Shared'
    shared.mkdir()

    resolved_release = str(release.resolve()).replace('/', '\\')
    escaped_line = json.dumps({'module': f'{resolved_release.upper()}\\src\\pkg.py'})
    monkeypatch.setattr(retention, 'os', SimpleNamespace(name='nt', path=os.path, sep=os.sep))
    monkeypatch.setattr(application_retention, 'process_text', lambda: f'other.exe\n{escaped_line}\n')
    monkeypatch.setattr('amplifier_web.session_files.amplifier_home', lambda: shared)

    prefiltered = retention.process_references(home)
    assert escaped_line in prefiltered

    mgr = SimpleNamespace(home=home, service=SimpleNamespace(state={'sessions': []}))
    refs = retention.storage_references(mgr)
    assert str(release) in refs
