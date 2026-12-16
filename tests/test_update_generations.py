"""Generation activation preserves work and shares prepared artifacts."""

import asyncio
import json
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from test_runtime_retention import SCRIPT

from amplifier_web.runtime import RuntimeManager
from amplifier_web.updates import foundation_home


@pytest.fixture
async def manager(tmp_path):
    events = []

    async def emit(kind, data):
        events.append((kind, data))

    script = SCRIPT.replace("    if op=='control':", """    if op=='fixture.idle':
        idle=True
        print(json.dumps({'type':'session.idle'}),flush=True)
    if op=='control':""")
    manager = RuntimeManager(command=[sys.executable, "-c", script])
    manager.home = tmp_path / "app"
    manager.home.mkdir()
    manager.retention.wake = lambda: None
    manager.emit = emit
    manager.events = events
    yield manager
    await manager.close()


def promote(manager, value):
    root = manager.home / "updates"
    root.mkdir(exist_ok=True)
    (root / "active.json").write_text(json.dumps({"current": value}))
    manager.promote_generation(value)


async def test_running_work_keeps_generation_idle_adopts_before_send(manager):
    session = {"id": "chat", "workspace": "/tmp"}
    await manager.send(session, "first", "one", manager.emit)
    first = manager.workers["chat"]["process"]
    promote(manager, "a" * 32)
    await manager.retention.sweep()
    assert first.returncode is None
    assert manager.generation_usage()[0]["updatePending"]
    # This fixture models the native completed-work event, not writer release.
    await manager._request("chat", "fixture.idle")
    # No periodic sweep: admission itself must observe the pending generation.
    assert (await manager.send(session, "second", "two", manager.emit))["accepted"]
    assert first.returncode == 0
    assert manager.workers["chat"]["generation"] == "a" * 32
    assert not manager.generation_usage()[0]["updatePending"]


async def test_active_voice_defers_only_its_worker(manager):
    for sid in ("voice", "idle"):
        await manager.prewarm({"id": sid, "workspace": "/tmp"}, manager.emit)
    voice = manager.workers["voice"]["process"]
    idle = manager.workers["idle"]["process"]
    promote(manager, "b" * 32)
    manager.retention.protected = lambda sid: sid == "voice"
    await manager.retention.sweep()
    assert voice.returncode is None and idle.returncode == 0
    manager.retention.protected = lambda sid: False
    await manager.retention.sweep()
    assert voice.returncode == 0


async def test_lease_exists_until_acknowledged_retirement(manager):
    from amplifier_web.generation_leases import references

    promote(manager, "a" * 32)
    await manager.prewarm({"id": "chat", "workspace": "/tmp"}, manager.emit)
    assert references(manager.home) == {"a" * 32}
    promote(manager, "b" * 32)
    await manager.retention.sweep()
    assert references(manager.home) == set()


def test_pinned_worker_sources_ignore_new_host_pointer(tmp_path, monkeypatch):
    (tmp_path / "updates").mkdir()
    (tmp_path / "updates/active.json").write_text(json.dumps({"current": "b" * 32}))
    monkeypatch.setenv("AMPLIFIER_UNIFIED_RELEASE", "a" * 32)
    assert (
        foundation_home(tmp_path)
        == tmp_path / "updates/releases" / ("a" * 32) / "foundation"
    )
    monkeypatch.setenv("AMPLIFIER_UNIFIED_RELEASE", "")
    assert foundation_home(tmp_path) == tmp_path / "foundation"


async def test_inventory_reuses_index_and_invalidates_on_configuration_change(
    tmp_path, monkeypatch
):
    from amplifier_web.update_inventory_index import inventory

    home = tmp_path / "app"
    (home / "updates").mkdir(parents=True)
    manager = SimpleNamespace(
        home=home,
        directory=home / "updates",
        service=SimpleNamespace(state={"settings": {"bundle": "work"}}),
    )
    scan = AsyncMock(return_value=[{"id": "one"}])
    assert await inventory(manager, scan) == [{"id": "one"}]
    assert await inventory(manager, scan) == [{"id": "one"}]
    assert scan.await_count == 1 and manager.inventory_evidence["source"] == "index"
    shared = Path(os.environ["AMPLIFIER_HOME"])
    shared.mkdir(exist_ok=True)
    (shared / "settings.yaml").write_text("bundle: {active: foundation}")
    await inventory(manager, scan)
    assert scan.await_count == 2
    monkeypatch.setattr("amplifier_web.__version__", "next-fixture-release")
    await inventory(manager, scan)
    assert scan.await_count == 3  # New inventory rules cannot reuse old app results.


async def test_inventory_never_caches_check_failed_rows_and_ignores_poisoned_index(
    tmp_path, monkeypatch
):
    import time
    from amplifier_web.update_inventory_index import inventory, signature

    home = tmp_path / "app"
    (home / "updates").mkdir(parents=True)
    manager = SimpleNamespace(
        home=home,
        directory=home / "updates",
        service=SimpleNamespace(state={"settings": {"bundle": "work"}}),
    )
    index_path = home / "updates/inventory-index.json"
    failed = [{"id": "cached", "label": "Unrecognized cached source", "status": "check_failed"}]
    healthy = [{"id": "cached", "label": "github.com/example/bundle", "status": "current"}]

    # A transient scan failure (such as a startup Git timeout) must not be persisted.
    scan = AsyncMock(side_effect=[failed, healthy, healthy])
    assert await inventory(manager, scan) == failed
    assert not index_path.exists()
    assert manager.inventory_evidence["source"] == "reconciliation"

    # The next check rescans and caches the healthy inventory.
    assert await inventory(manager, scan) == healthy
    assert scan.await_count == 2 and index_path.exists()
    assert await inventory(manager, scan) == healthy
    assert scan.await_count == 2 and manager.inventory_evidence["source"] == "index"

    # A pre-existing poisoned index on disk with a valid signature is rejected on read.
    index_path.write_text(
        json.dumps({"schema": 1, "signature": signature(manager), "scannedAt": time.time(), "rows": failed})
    )
    assert await inventory(manager, scan) == healthy
    assert scan.await_count == 3 and manager.inventory_evidence["source"] == "reconciliation"
    assert json.loads(index_path.read_text())["rows"] == healthy

    # If a later invalidated scan fails, the previous index file is removed rather than kept stale.
    monkeypatch.setattr("amplifier_web.__version__", "later-fixture-release")
    failing_scan = AsyncMock(return_value=failed)
    assert await inventory(manager, failing_scan) == failed
    assert not index_path.exists()


def test_offered_profiles_ignore_history_and_behavior_names(tmp_path):
    from amplifier_web.bundles import offered_profiles

    config = SimpleNamespace(
        registry_home=tmp_path,
        registrations={"work": "source", "foundation": "source", "addon": "source"},
        settings={
            "bundle": {"added": {"custom": "file:///bundle"}, "app": []},
            "web_bundles": {
                "entries": [
                    {"name": "foundation", "role": "standalone", "enabled": False}
                ]
            },
        },
    )
    stale = {"work": {}, "old-chat-only": {}, "addon": {}, "amplifier-dev": {}, "exp-delegation": {}}
    (tmp_path / 'registry.json').write_text(json.dumps({'bundles': stale}))
    assert offered_profiles(config, stale) == [
        "custom",
        "work",
    ]
    assert offered_profiles(config) == ["custom", "work"]
    # Namespace/dependency registrations cannot admit retired default profiles.
    # Explicit user standalone additions remain separate; cache stays untouched.
    config.registrations['amplifier-dev'] = 'configured-source'
    assert offered_profiles(config) == ["custom", "work"]
    assert json.loads((tmp_path / 'registry.json').read_text())['bundles'] == stale


def test_runtime_configuration_key_ignores_credentials_models_and_connection_ids():
    from amplifier_web.runtime_profiles import configuration_key

    def settings(identity, key, model):
        return {
            "config": {
                "providers": [
                    {
                        "module": "provider-openai",
                        "id": identity,
                        "config": {"api_key": key, "default_model": model},
                    }
                ]
            }
        }

    assert configuration_key(settings("one", "old", "first")) == configuration_key(
        settings("two", "new", "second")
    )
    assert configuration_key(
        {"sources": {"modules": {"tool-one": "new"}}}
    ) != configuration_key({})


