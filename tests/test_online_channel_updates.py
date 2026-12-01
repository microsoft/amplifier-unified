from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from amplifier_web import app_updates, consumer_updates, release_channels
from test_release_channels import artifact, recipe


async def test_app_check_uses_one_public_recipe_without_registry_git_or_api(monkeypatch):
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


async def test_same_app_new_runtime_and_older_channel(monkeypatch):
    old = recipe(version=app_updates.__version__, sequence=10)
    new = recipe(version=app_updates.__version__, sequence=11)
    monkeypatch.setattr(consumer_updates, "current_delivery", lambda: {"recipe": old})
    monkeypatch.setattr(release_channels, "resolve", lambda name: {"channel": name, "recipe": new, "artifact": artifact("release.json")})
    value = await app_updates.check()
    assert value["status"] == "update" and value["releaseSequence"] == 11
    assert app_updates.supersedes_staged(value, {"latest": old["version"], "revision": old["revision"], "releaseSequence": 10})
    monkeypatch.setattr(consumer_updates, "current_delivery", lambda: {"recipe": new})
    monkeypatch.setattr(release_channels, "resolve", lambda name: {"channel": name, "recipe": old, "artifact": artifact("release.json")})
    value = await app_updates.check()
    assert value["status"] == "current" and value["releaseBehind"]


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


async def test_channel_setting_persists_without_changing_update_switches(tmp_path):
    from amplifier_web.service import AppService, AppError
    from test_service import Runtime
    service = AppService(tmp_path, Runtime(), workspace=tmp_path)
    try:
        before = dict(service.state['settings']['updates'])
        await service.dispatch('settings.update', {'patch': {'updates': {'channel': 'preview'}}})
        assert service.state['settings']['updates'] == {**before, 'channel': 'preview'}
        with pytest.raises(AppError, match='Choose Recommended'):
            await service.dispatch('settings.update', {'patch': {'updates': {'channel': 'latest'}}})
        service.state['updates']['pendingApp'] = {'generation': 'a' * 32}
        with pytest.raises(AppError, match='current update finish'):
            await service.dispatch('settings.update', {'patch': {'updates': {'channel': 'experimental'}}})
        assert service.state['settings']['updates']['channel'] == 'preview'
        service.state['updates']['pendingApp'] = None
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
