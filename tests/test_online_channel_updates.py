from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from amplifier_web import app_updates, consumer_updates, release_channels
from test_release_channels import artifact, recipe


@pytest.fixture
def installed_application(monkeypatch):
    # These cases model an installed package even when pytest itself runs from
    # an editable checkout. Keep application_state's editable refusal real.
    monkeypatch.setattr(app_updates.metadata, 'distribution', lambda name:
        SimpleNamespace(read_text=lambda filename: '{"archive_info":{}}'))


@pytest.fixture
def ready_launcher(monkeypatch, installed_application):
    monkeypatch.setattr(app_updates, '_composed_bootstrap_ready', AsyncMock(return_value=True))


async def test_app_check_uses_one_public_recipe_without_registry_git_or_api(monkeypatch, ready_launcher):
    chosen = recipe(version=app_updates.__version__, sequence=10)
    seen = []
    def resolve(name):
        seen.append(name)
        return {"channel": name, "recipe": chosen, "artifact": artifact("release.json")}
    monkeypatch.setattr(release_channels, "resolve", resolve)
    monkeypatch.setattr(consumer_updates, "current_delivery", lambda: None)
    monkeypatch.setattr(app_updates, "github_read", lambda *a, **k: pytest.fail("No API"))
    monkeypatch.setattr(app_updates, "process", lambda *a, **k: pytest.fail("No Git/resolver"))
    value = await app_updates.check(channel="preview")
    assert value["channel"] == "preview" and value["status"] == "update"
    assert value["consumerBundle"]["recipe"] == chosen
    assert seen == ["preview"]


async def test_same_app_new_runtime_and_older_channel(monkeypatch, ready_launcher):
    old = recipe(version=app_updates.__version__, sequence=10)
    new = recipe(version=app_updates.__version__, sequence=11)
    new['runtime'] = artifact('new-runtime.zip', b'new runtime')
    monkeypatch.setattr(consumer_updates, "current_delivery", lambda: {"recipe": old})
    monkeypatch.setattr(release_channels, "resolve", lambda name: {"channel": name, "recipe": new, "artifact": artifact("release.json")})
    value = await app_updates.check()
    assert value["status"] == "update" and value["releaseSequence"] == 11
    assert app_updates.supersedes_staged(value, {"latest": old["version"], "revision": old["revision"], "releaseSequence": 10})
    monkeypatch.setattr(consumer_updates, "current_delivery", lambda: {"recipe": new})
    monkeypatch.setattr(release_channels, "resolve", lambda name: {"channel": name, "recipe": old, "artifact": artifact("release.json")})
    value = await app_updates.check()
    assert value["status"] == "current" and value["releaseBehind"]


@pytest.mark.parametrize('change', ['sequence', 'native'])
async def test_unchanged_host_selection_does_not_offer_or_prepare_host_update(monkeypatch, installed_application, change):
    from test_release_channels import native_recipe
    from amplifier_web import consumer_online_setup, windows_consumer_upgrade
    old = {**native_recipe(sequence=10), 'version': app_updates.__version__}
    selected = {**old, 'sequence': 11}
    if change == 'native':
        selected['native'] = {**old['native'], 'version': '0.1.1', 'source': 'd' * 40,
                              'manifestSha256': 'e' * 64}
    before = release_channels.delivery({'recipe': old})
    incoming = release_channels.delivery({'recipe': selected})
    monkeypatch.setattr(consumer_updates, 'current_delivery', lambda: before)
    monkeypatch.setattr(release_channels, 'resolve', lambda name: {
        'channel': name, 'recipe': selected, 'artifact': artifact('release.json')})
    ready = AsyncMock(side_effect=AssertionError('No host preparation or launcher settlement'))
    monkeypatch.setattr(app_updates, '_composed_bootstrap_ready', ready)
    value = await app_updates.check()
    assert value['status'] == 'current' and not value['releaseBehind']
    assert value['releaseSequence'] == 11 and value['consumerBundle'] == incoming
    ready.assert_not_awaited()
    current = {'version': old['version'], 'revision': old['revision'], 'delivery': before}
    assert consumer_online_setup.selection_order(incoming, selected['version'], current) == 'current'
    # Explicit Repair remains available; host equivalence never cancels a
    # person's separate request to replace damaged copies of the same bytes.
    assert windows_consumer_upgrade._same_or_forward({
        'version': selected['version'], 'source': selected['revision'], 'delivery': incoming},
        version=old['version'], revision=old['revision'], delivery=before)
    plan = consumer_online_setup.plan_result({
        'delivery': incoming, 'version': selected['version'], 'channel': 'recommended'},
        {'kind': 'consumer', 'status': 'installed'}, {}, current)
    assert plan['plan']['action'] == 'repair' and plan['plan']['canConfirm']


@pytest.mark.parametrize('change', ['sequence', 'native'])
def test_host_equivalent_offer_cannot_resume_another_captured_recipe(tmp_path, monkeypatch, change):
    from amplifier_web import consumer_installation, consumer_online_setup
    from test_release_channels import native_recipe
    old = native_recipe(sequence=10)
    selected = {**old, 'sequence': 11}
    if change == 'native':
        selected['native'] = {**old['native'], 'source': 'd' * 40}
    before = release_channels.delivery({'recipe': old})
    incoming = release_channels.delivery({'recipe': selected})
    assert release_channels.compare(selected, version=old['version'], installed_recipe=old) == 'current'
    saved = {'phase': 'prepared', 'root': str(tmp_path), 'releaseChannel': 'recommended',
             'version': old['version'], 'revision': old['revision'],
             'repair': {'replacement': {'delivery': before}}}
    monkeypatch.setattr(consumer_installation, '_read', lambda _: {'delivery': before})
    value = {'delivery': before, 'channel': 'recommended',
             'version': old['version'], 'revision': old['revision']}
    assert consumer_online_setup._same_prepared(saved, value)
    assert not consumer_online_setup._same_prepared(saved, {**value, 'delivery': incoming})
    assert saved['repair']['replacement']['delivery'] == before
    assert not list(tmp_path.iterdir())


async def test_channel_keeps_update_visible_until_launcher_is_ready(monkeypatch, installed_application):
    chosen = recipe(version=app_updates.__version__)
    monkeypatch.setattr(release_channels, 'resolve', lambda name: {
        'channel': name, 'recipe': chosen, 'artifact': artifact('release.json')})
    monkeypatch.setattr(consumer_updates, 'current_delivery', lambda: None)
    monkeypatch.setattr(app_updates, '_composed_bootstrap_ready', AsyncMock(return_value=False))
    value = await app_updates.check()
    assert value['status'] == 'update' and value['canInstall'] is False
    assert 'waitingForSettlement' not in value
    assert value['consumerBundle']['recipe'] == chosen
    assert value['detail'] == app_updates.COMPOSED_BOOTSTRAP_WAIT


async def test_editable_app_cannot_install_or_wait_for_launcher(monkeypatch):
    chosen = recipe(version=app_updates.__version__)
    monkeypatch.setattr(app_updates.metadata, 'distribution', lambda name:
        SimpleNamespace(read_text=lambda filename: '{"dir_info":{"editable":true}}'))
    monkeypatch.setattr(release_channels, 'resolve', lambda name: {
        'channel': name, 'recipe': chosen, 'artifact': artifact('release.json')})
    monkeypatch.setattr(consumer_updates, 'current_delivery', lambda: None)
    ready = AsyncMock(side_effect=AssertionError('An editable app cannot settle its launcher'))
    monkeypatch.setattr(app_updates, '_composed_bootstrap_ready', ready)
    value = await app_updates.check()
    assert value['status'] == 'update' and value['canInstall'] is False
    assert 'waitingForSettlement' not in value
    assert value['consumerBundle']['recipe'] == chosen
    ready.assert_not_awaited()


@pytest.mark.parametrize('selected,source_in_prefix,binding_matches,expected', [
    (False, True, True, True), (True, True, True, True),
    (True, False, True, False), (True, True, False, False)])
async def test_composed_reader_accepts_bound_selected_generation_without_stable_copy(
        tmp_path, monkeypatch, selected, source_in_prefix, binding_matches, expected):
    from amplifier_web import application_generations as generations
    stable = tmp_path / 'bootstrap'
    current = tmp_path / 'generation' if selected else stable
    identity = {'prefix': str(stable), 'digest': 'a' * 64}
    pointer = {'prefix': current, 'bootstrap': identity if binding_matches else {}} if selected else None
    monkeypatch.setattr(app_updates.sys, 'prefix', str(current))
    monkeypatch.setattr(app_updates, '__file__', str(
        (current if source_in_prefix else tmp_path / 'checkout') / 'amplifier_web/app_updates.py'))
    monkeypatch.setattr(generations, 'active', lambda home: pointer)
    monkeypatch.setattr(generations, 'supports', lambda prefix: prefix == stable)
    monkeypatch.setattr(generations, 'bootstrap_identity', lambda prefix: identity)
    monkeypatch.setattr(consumer_updates, 'running_runtime', lambda home: None)
    monkeypatch.setattr(app_updates, 'installed_target', AsyncMock(return_value=(
        None, 'launcher', current / 'bin/python', {'installation': str(stable)})))
    assert await app_updates._composed_bootstrap_ready(tmp_path) is expected


async def test_composed_stage_refuses_before_download_and_activation_before_drain(tmp_path, monkeypatch):
    release = {'consumerBundle': release_channels.delivery({'recipe': recipe()}),
               'latest': recipe()['version'], 'revision': recipe()['revision']}
    monkeypatch.setattr(app_updates, '_composed_bootstrap_ready', AsyncMock(return_value=False))
    monkeypatch.setattr(consumer_updates, 'download', AsyncMock(side_effect=AssertionError('No download')))
    manager = SimpleNamespace(home=tmp_path)
    with pytest.raises(ValueError, match='launcher update'):
        await app_updates._stage_consumer(manager, release, [])
    consumer_updates.download.assert_not_awaited()
    manager.service = SimpleNamespace(state={'updates': {'pendingApp': release}})
    with pytest.raises(ValueError, match='launcher update'):
        await app_updates._activate(manager)
    assert not list(tmp_path.iterdir())
    assert manager.service.state['updates']['pendingApp'] == release


async def test_packaged_transition_reuses_serving_verification(monkeypatch, tmp_path):
    from amplifier_web import application_generations as generations, consumer_installation
    prefix = tmp_path / 'bootstrap/python'
    monkeypatch.setattr(app_updates.sys, 'prefix', str(prefix))
    monkeypatch.setattr(app_updates, '__file__', str(prefix / 'lib/amplifier_web/app_updates.py'))
    monkeypatch.setattr(generations, 'active', lambda home: None)
    monkeypatch.setattr(generations, 'supports', lambda prefix: True)
    monkeypatch.setattr(consumer_updates, 'running_runtime', lambda home: object())
    monkeypatch.setattr(consumer_installation, 'record', lambda home: {'bootstrap': str(prefix)})
    monkeypatch.setattr(app_updates, 'installed_target',
                        AsyncMock(side_effect=AssertionError('Do not rescan the complete payload')))
    assert await app_updates._composed_bootstrap_ready(tmp_path)
    app_updates.installed_target.assert_not_awaited()


async def test_historical_complete_payload_keeps_its_existing_transition(monkeypatch, tmp_path):
    monkeypatch.setattr(app_updates, '_composed_bootstrap_ready',
                        AsyncMock(side_effect=AssertionError('Old receipt must keep its protocol')))
    await app_updates._require_composed_bootstrap({'consumerBundle': {'url': 'original'}}, tmp_path)


async def test_failed_channel_never_reports_current(monkeypatch):
    def failed(*_):
        raise OSError("do not publish private exception")
    monkeypatch.setattr(release_channels, "resolve", failed)
    value = await app_updates.check(channel="experimental")
    assert value["status"] == "check_failed"
    assert value["channel"] == "experimental"
    assert "do not publish private exception" not in str(value)


def test_prepared_candidate_cannot_cross_channel_choice():
    manager = SimpleNamespace(service=SimpleNamespace(state={"settings": {"updates": {"channel": "recommended"}}}))
    with pytest.raises(ValueError, match="channel changed"):
        app_updates._require_channel(manager, {"channel": "experimental", "releaseRecipe": artifact("release.json")})


async def test_composed_download_uses_selected_recipe(monkeypatch, tmp_path):
    selected = {"recipe": recipe()}
    seen = []
    def download(value, folder, **kwargs):
        seen.append((value, folder))
        return folder
    monkeypatch.setattr(release_channels, "download", download)
    result = await consumer_updates.download(tmp_path / "inputs", release_channels.delivery(selected),
        version=recipe()["version"], target=recipe()["target"])
    assert seen == [(recipe(), result)]


@pytest.mark.parametrize("selection", ["same", "different-runtime", "different-target", "legacy", "none"])
async def test_composed_download_reuses_only_current_generation_exact_runtime(monkeypatch, tmp_path, selection):
    import copy
    from amplifier_web import application_generations
    previous = release_channels.delivery({"recipe": recipe()})
    if selection == "different-runtime":
        previous["recipe"]["runtime"]["sha256"] = "f" * 64
    elif selection == "different-target":
        previous["target"] = "windows-aarch64"
    elif selection == "legacy":
        previous = {"url": "old"}
    current = {"generation": "a" * 32, "consumerBundle": copy.deepcopy(previous)} if selection != "none" else None
    monkeypatch.setattr(application_generations, "active", lambda home: current)
    seen = []

    def download(value, folder, **kwargs):
        seen.append(kwargs)
        return folder

    monkeypatch.setattr(release_channels, "download", download)
    await consumer_updates.download(tmp_path / "inputs", release_channels.delivery({"recipe": recipe()}),
        version=recipe()["version"], target=recipe()["target"], home=tmp_path / "home")
    expected = tmp_path / "home/updates/consumer-downloads" / ("a" * 32) / "runtime.zip"
    assert seen[0].get("retained_runtime") == (expected if selection == "same" else None)


async def test_cancelled_download_settles_its_file_writer_before_return(monkeypatch, tmp_path):
    import asyncio
    import threading
    entered, finished = threading.Event(), threading.Event()
    def download(value, folder, *, cancelled):
        entered.set()
        assert cancelled.wait(2)
        finished.set()
        raise InterruptedError('cancelled')
    monkeypatch.setattr(release_channels, 'download', download)
    task = asyncio.create_task(consumer_updates.download(tmp_path / 'inputs',
        release_channels.delivery({'recipe': recipe()}), version=recipe()['version'], target=recipe()['target']))
    assert await asyncio.to_thread(entered.wait, 2)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert finished.is_set()


async def test_channel_setting_persists_without_changing_update_switches(tmp_path, monkeypatch):
    from amplifier_web.service import AppService, AppError
    from test_service import Runtime
    service = AppService(tmp_path, Runtime(), workspace=tmp_path)
    try:
        before = dict(service.state['settings']['updates'])
        await service.dispatch('settings.update', {'patch': {'updates': {'channel': 'preview'}}})
        assert service.state['settings']['updates'] == {**before, 'channel': 'preview'}
        with pytest.raises(AppError, match='Choose Recommended'):
            await service.dispatch('settings.update', {'patch': {'updates': {'channel': 'latest'}}})
        service.state['updates']['pendingApp'] = {'generation': 'a' * 32, 'revision': 'b' * 40, 'attemptId': 'c' * 32}
        service.state['updates']['phase'] = 'app-staged'
        await service.dispatch('settings.update', {'patch': {'updates': {'channel': 'experimental'}}})
        assert service.state['settings']['updates']['channel'] == 'experimental'
        assert service.state['updates']['pendingApp'] is None
        assert service.state['updates']['phase'] == 'idle'
        # Active downloads, checks, restarts, replacements, safe updates, and feature selections still block channel switches.
        for patch in (
            {'phase': 'checking'},
            {'phase': 'staging'},
            {'phase': 'validating'},
            {'phase': 'activating'},
            {'pendingRestart': {'version': '1.0.0'}},
            {'pendingReplacement': {'attemptId': 'unknown'}},
            {'pendingApp': {'generation': 'a' * 32, 'featureSelection': {'requestId': 'f1'}}},
            {'drain': {'phase': 'waiting', 'safeUpdate': True, 'workers': {}, 'messages': []}},
        ):
            service.state['updates'].update(
                phase='app-staged', pendingApp=None, pendingRestart=None, pendingReplacement=None, drain=None)
            service.state['updates'].update(patch)
            with pytest.raises(AppError, match='current update finish'):
                await service.dispatch('settings.update', {'patch': {'updates': {'channel': 'preview'}}})
            assert service.state['settings']['updates']['channel'] == 'experimental'
        service.state['updates'].update(
            phase='idle', pendingApp=None, pendingRestart=None, pendingReplacement=None, drain=None)
        from amplifier_web.updates import UpdateManager
        service.update_manager = UpdateManager(service)
        # Lock, awaiting_restart, and unknown manual handoff states also block channel switches.
        async with service.update_manager.lock:
            with pytest.raises(AppError, match='current update finish'):
                await service.dispatch('settings.update', {'patch': {'updates': {'channel': 'preview'}}})
        service.update_manager._manual_handoff_commit_unknown = True
        try:
            with pytest.raises(AppError, match='current update finish'):
                await service.dispatch('settings.update', {'patch': {'updates': {'channel': 'preview'}}})
        finally:
            service.update_manager._manual_handoff_commit_unknown = False
        # Even with host-defaults authority, non-UI/user origins cannot drop a staged update or active idle wait.
        monkeypatch.setattr(service.configuration_authority, 'capture', lambda *a, **k: None)
        service.state['updates']['pendingApp'] = {'generation': 'a' * 32, 'revision': 'b' * 40, 'attemptId': 'c' * 32}
        with pytest.raises(AppError, match='from Updates'):
            await service.dispatch(
                'settings.update', {'patch': {'updates': {'channel': 'preview'}}},
                origin='scheduler')
        service.state['updates']['pendingApp'] = None
        # Channel switches unconditionally invalidate current/failed/native application rows while keeping Smart Tool failures.
        service.state['updates'].update(
            phase='error', error='Smart tool failed', detail='Application release validated.',
            applicationCheckWarning='Old channel warning', lastCheck=9999999999.0, lastAttempt=9999999999.0,
            checkRetry={'after': 9999999999.0},
            pendingSmartTools=[{'id': 'tool-1', 'failure': 'broken'}],
            application={
                'id': 'application', 'label': 'Amplifier', 'kind': 'app', 'current': '0.1.0',
                'channel': 'experimental', 'status': 'current', 'latest': '0.2.0',
                'native': {'status': 'available'}, 'shellSelection': {'kind': 'windows'},
                'canInstall': True, 'runningRevision': 'd' * 40,
            },
        )
        await service.dispatch('settings.update', {'patch': {'updates': {'channel': 'preview'}}})
        assert service.state['settings']['updates']['channel'] == 'preview'
        app_row = service.state['updates']['application']
        assert app_row['channel'] == 'preview' and app_row['status'] == 'not_checked'
        assert 'latest' not in app_row and 'native' not in app_row and 'shellSelection' not in app_row
        assert app_row['runningRevision'] == 'd' * 40
        assert service.state['updates']['applicationCheckWarning'] is None
        assert service.state['updates']['lastCheck'] is None and service.state['updates']['checkRetry'] is None
        assert service.state['updates']['phase'] == 'error' and service.state['updates']['error'] == 'Smart tool failed'
        # Switching channel with a staged app + pendingSmartTools still clears the app-owned app-staged phase.
        service.state['updates'].update(
            phase='app-staged', detail='Waiting for work to finish before restarting.',
            pendingApp={'generation': 'a' * 32, 'revision': 'b' * 40, 'attemptId': 'c' * 32})
        await service.dispatch('settings.update', {'patch': {'updates': {'channel': 'experimental'}}})
        assert service.state['updates']['phase'] == 'idle' and service.state['updates']['detail'] is None
        assert service.state['updates']['error'] == 'Smart tool failed'
        service.state['updates'].update(pendingSmartTools=[], phase='available', detail='App update available')
        await service.dispatch('settings.update', {'patch': {'updates': {'channel': 'recommended'}}})
        assert service.state['updates']['phase'] == 'idle' and service.state['updates']['detail'] is None
        await service.dispatch('settings.update', {'patch': {'updates': {'channel': 'preview'}}})
        assert service.state['settings']['updates']['channel'] == 'preview'
    finally:
        await service.close()
    restored = AppService(tmp_path, Runtime(), workspace=tmp_path)
    try:
        assert restored.state['settings']['updates']['channel'] == 'preview'
    finally:
        await restored.close()


async def test_external_repair_refuses_same_app_older_runtime_before_effects(tmp_path, monkeypatch):
    from amplifier_web import consumer_installation as installation
    old = recipe(version='1.0.0', sequence=10)
    selected = recipe(version='1.0.0', sequence=9)
    monkeypatch.setattr(installation, 'installation_home', lambda root: root / 'app')
    monkeypatch.setattr(installation, '_target', lambda: old['target'])
    monkeypatch.setattr(installation, 'record', lambda *a, **k: {
        'version': old['version'], 'target': old['target'],
        'delivery': release_channels.delivery({'recipe': old})})
    with pytest.raises(ValueError, match='older release'):
        await installation.prepare_repair(tmp_path / 'absent', tmp_path, 'a' * 32,
            delivery=release_channels.delivery({'recipe': selected}), revision=selected['revision'],
            version=selected['version'], target=selected['target'])
    assert not list(tmp_path.iterdir())


def test_sequence_only_posix_repair_order_keeps_exact_saved_receipt_without_staging(tmp_path, monkeypatch):
    from amplifier_web import consumer_installation as installation
    old = recipe(sequence=10)
    selected = recipe(sequence=11)
    original = {'version': old['version'], 'target': old['target'],
                'delivery': release_channels.delivery({'recipe': old})}
    monkeypatch.setattr(installation, 'installation_home', lambda root: root / 'app')
    monkeypatch.setattr(installation, '_target', lambda: old['target'])
    monkeypatch.setattr(installation, 'record', lambda *a, **k: original)
    assert installation._pointer_bytes(tmp_path / 'app') is None
    before = {path: path.read_bytes() for path in tmp_path.rglob('*') if path.is_file()}
    assert installation.repair_selection(tmp_path,
        delivery=release_channels.delivery({'recipe': selected}),
        version=selected['version'], target=selected['target']) == (original, None, original)
    assert original['delivery']['recipe'] == old
    assert {path: path.read_bytes() for path in tmp_path.rglob('*') if path.is_file()} == before
    assert not list(tmp_path.glob('repair-*'))
