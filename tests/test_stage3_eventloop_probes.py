"""Regression tests for Stage 3 event-loop offload, probe_command caching, warm_providers ordering, and content-hashed read_yaml."""
from __future__ import annotations

import asyncio
import os
import sqlite3
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from amplifier_web import access_mode, runtime, shared_settings
from amplifier_web.consumer_runtime import PackagedRuntime
from amplifier_web.management import Management
from amplifier_web.setup import SetupManager


def test_probe_command_coalesces_preserves_bare_call_and_tracks_loader_identity(tmp_path: Path, monkeypatch):
    runtime.clear_probe_runtime_cache()
    payload = tmp_path / "payload"
    payload.mkdir()
    manifest = payload / "bundle.json"
    manifest.write_text('{"v": 1}', encoding="utf-8")

    packaged = PackagedRuntime(
        folder=payload,
        sha256="a" * 64,
        sources=(),
        local_roots=(),
        manifest={"python": "python/bin/python3.13", "runtime": {"profiles": ["work"]}},
    )
    monkeypatch.setenv("AMPLIFIER_CONSUMER_BUNDLE", str(payload))
    monkeypatch.setenv("AMPLIFIER_CONSUMER_BUNDLE_SHA256", "a" * 64)

    calls: list[tuple[Path, str]] = []
    started = threading.Event()
    release = threading.Event()

    def slow_load(folder, *, expected_sha256):
        calls.append((folder, expected_sha256))
        started.set()
        release.wait(timeout=5.0)
        return packaged

    monkeypatch.setattr("amplifier_web.consumer_runtime.load_runtime", slow_load)

    results: list[list[str]] = []

    def worker(script_name: str):
        results.append(runtime.probe_command(tmp_path / script_name))

    t1 = threading.Thread(target=worker, args=("provider_probe.py",))
    t2 = threading.Thread(target=worker, args=("portability_probe.py",))
    t1.start()
    assert started.wait(timeout=5.0)
    t2.start()
    time.sleep(0.05)
    release.set()
    t1.join(timeout=5.0)
    t2.join(timeout=5.0)

    # Concurrent calls coalesce onto ONE bundle verification, and subsequent calls reuse it.
    assert len(calls) == 1
    assert len(results) == 2
    assert results[0][:-1] == [str(packaged.python), "-B", "-s"]
    assert results[1][:-1] == [str(packaged.python), "-B", "-s"]

    # Third call hits cache with zero extra load_runtime calls.
    cmd3 = runtime.probe_command(tmp_path / "draft_defaults_probe.py")
    assert cmd3 == [str(packaged.python), "-B", "-s", str(tmp_path / "draft_defaults_probe.py")]
    assert len(calls) == 1

    # Replacing load_runtime callable invalidates cache via object identity (`is`).
    calls2: list[str] = []

    def other_load(folder, *, expected_sha256):
        calls2.append(expected_sha256)
        return packaged

    monkeypatch.setattr("amplifier_web.consumer_runtime.load_runtime", other_load)
    runtime.probe_command(tmp_path / "provider_probe.py")
    assert calls2 == ["a" * 64]

    # Changing SHA-256 and manifest content invalidate immediately.
    monkeypatch.setenv("AMPLIFIER_CONSUMER_BUNDLE_SHA256", "b" * 64)
    runtime.probe_command(tmp_path / "provider_probe.py")
    assert calls2 == ["a" * 64, "b" * 64]

    manifest.write_text('{"v": 2, "changed": true}', encoding="utf-8")
    runtime.probe_command(tmp_path / "provider_probe.py")
    assert len(calls2) == 3

    # Default probe_command() invokes bare manager._command() with zero args (compatible with 1-arg mocks).
    monkeypatch.setattr(runtime.RuntimeManager, "_command", lambda self: ["/fake/py", "worker.py"])
    assert runtime.probe_command(tmp_path / "probe.py") == ["/fake/py", str(tmp_path / "probe.py")]

    runtime.clear_probe_runtime_cache()


async def test_read_snapshot_tls_effective_routing_and_suspend_snapshot(tmp_path: Path, monkeypatch):
    home = tmp_path / "home"
    ws_a = tmp_path / "ws-a"
    home.mkdir()
    ws_a.mkdir()
    routing_dir = ws_a / ".amplifier" / "routing"
    routing_dir.mkdir(parents=True)
    (routing_dir / "special.yaml").write_text(
        "description: Session custom\nroles:\n  general:\n    description: g\n    candidates:\n      - provider: p\n        model: m\n  fast:\n    description: f\n    candidates:\n      - provider: p\n        model: m\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("AMPLIFIER_WEB_HOME", str(home))

    manager = SetupManager(home, allow_missing_workspace=True)
    load_calls: list[tuple[Path, str | None]] = []

    def fake_load_config(workspace, *, home=None, global_only=False, session_id=None):
        load_calls.append((Path(workspace), session_id))
        matrix = "special" if session_id == "sess-custom" else "missing"
        return SimpleNamespace(
            configured_connections=[],
            saved_connections=[],
            settings={"routing": {"matrix": matrix}},
            module_sources={},
            workspace=Path(workspace),
            registry_home=Path(home or tmp_path) / "foundation",
            resolve_source=lambda _name: None,
        )

    monkeypatch.setattr("amplifier_web.setup.load_config", fake_load_config)

    # 1. effective_routing(ws, session_id=...) MUST pin session config via TLS snapshot
    #    with exactly ONE load_config call (not falling back to workspace config!).
    result = manager.effective_routing(str(ws_a), session_id="sess-custom")
    assert result is not None
    assert result["routing"] == {"matrix": "special"}
    assert result["matrix"]["name"] == "special"
    assert load_calls == [(ws_a, "sess-custom")]

    # 2. suspend_snapshot() temporarily bypasses an outer TLS snapshot and restores it on exit.
    load_calls.clear()
    with manager.read_snapshot(str(ws_a)):
        assert len(load_calls) == 1
        _ = manager.config(str(ws_a))
        assert len(load_calls) == 1
        with manager.suspend_snapshot():
            _ = manager.config(str(ws_a))
            assert len(load_calls) == 2
        _ = manager.config(str(ws_a))
        assert len(load_calls) == 2

    # 3. Concurrent worker threads with SAME workspace keep isolated TLS snapshots & clean up per thread.
    barrier = threading.Barrier(2)
    after_tls: dict[str, object] = {}
    seen_tags: dict[str, str] = {}

    def thread_snap(name: str):
        cfg = SimpleNamespace(tag=name)
        with manager.read_snapshot(str(ws_a), config=cfg):
            barrier.wait(timeout=5.0)
            seen_tags[name] = manager.config(str(ws_a)).tag
            barrier.wait(timeout=5.0)
        after_tls[name] = getattr(manager._config_snapshot_tls, "current", None)

    await asyncio.gather(
        asyncio.to_thread(thread_snap, "t1"),
        asyncio.to_thread(thread_snap, "t2"),
    )
    assert seen_tags == {"t1": "t1", "t2": "t2"}
    assert after_tls == {"t1": None, "t2": None}


class _FakeWarmCatalog:
    def __init__(self):
        self.failed_at: dict = {}

    def entry(self, _key):
        return {"loadedAt": 1.0, "models": [{"id": "m1"}], "phase": "ready", "supported": True}

    def revision(self, _key):
        return "rev-1"

    def fresh(self, _key):
        return True


class _FakeWarmManager:
    global_only = False

    def __init__(
        self,
        current_row: list[str],
        *,
        entered: threading.Event | None = None,
        release: threading.Event | None = None,
        performed: list[tuple[str, dict]] | None = None,
    ):
        self._current_row = current_row
        self._entered = entered
        self._release = release
        self._blocked_once = False
        self._performed = performed

    def config(self, _ws):
        rid = self._current_row[0]  # Capture BEFORE blocking so stale pre-switch state is truly observed!
        if self._entered is not None and self._release is not None and not self._blocked_once:
            self._blocked_once = True
            self._entered.set()
            self._release.wait(timeout=5.0)
        return SimpleNamespace(
            configured_connections=[{"id": rid, "module": "provider-openai", "config": {}}]
        )

    def provider_rows(self, _ws):
        rid = self._current_row[0]
        return [{"id": rid, "module": "provider-openai", "enabled": True}]

    def catalog_key(self, args, _ws):
        return f"key:{args['id']}"

    def catalog_revision(self, _args, _ws):
        return "rev-1"

    async def perform(self, action, args):
        if self._performed is not None:
            self._performed.append((action, dict(args)))
        return {}


async def test_warm_providers_rereads_fresh_when_superseded_and_preserves_refresh(tmp_path: Path, monkeypatch):
    """A superseded off-thread warm re-reads fresh under the lock: never publishes stale data and never drops refresh=True."""
    ws = str(tmp_path)
    old_entered = threading.Event()
    release_old = threading.Event()
    current_row = ["old-conn"]
    published_rosters: list[list[str]] = []
    performed: list[tuple[str, dict]] = []

    monkeypatch.setattr("amplifier_web.chat_helpers.describe", lambda *_a, **_k: {})

    async def _noop_flush():
        return None

    mgmt = object.__new__(Management)
    state = {
        "setup": {"providersWorkspace": ws, "providersLocation": {"kind": "workspace"}},
        "modelCatalogs": {},
        "settings": {},
    }
    mgmt.service = SimpleNamespace(
        lock=asyncio.Lock(),
        state=state,
        _state=state,
        data_dir=tmp_path,
        management=mgmt,
        runtime=None,
        prompt_suggestions=SimpleNamespace(manager=None),
        projections=SimpleNamespace(sessions=lambda _s: SimpleNamespace(active=())),
        _publish_changes=lambda **_kw: None,
        _publish_progress=lambda **_kw: None,
        _flush_pending_progress=_noop_flush,
    )
    mgmt.provider_catalog = _FakeWarmCatalog()
    mgmt.catalog_rosters = {}
    mgmt._warm_generations = {}
    mgmt._evicted_roster_generations = {}
    mgmt.catalog_limit = asyncio.Semaphore(3)
    mgmt.publish_catalog_roster = lambda _mgr, _w, rows: (published_rosters.append([r["id"] for r in rows]) or True)

    old_task = asyncio.create_task(
        mgmt.warm_providers(
            _FakeWarmManager(current_row, entered=old_entered, release=release_old, performed=performed),
            ws,
            refresh=True,
        )
    )
    assert await asyncio.to_thread(old_entered.wait, 5.0)
    # Config switches to new-conn and a newer warm (or browse) finishes while old_task is off-thread!
    current_row[0] = "new-conn"
    await mgmt.warm_providers(_FakeWarmManager(current_row, performed=performed), ws, refresh=False)
    release_old.set()
    await old_task

    # Stale "old-conn" was NEVER published, newer "new-conn" remains authoritative,
    # AND old_task's explicit refresh=True ran against the fresh "new-conn" instead of being dropped!
    assert mgmt.catalog_rosters[(ws, False)] == {"key:new-conn"}
    assert ["old-conn"] not in published_rosters
    assert published_rosters[-1] == ["new-conn"]
    assert set(state["modelCatalogs"]) == {"key:new-conn"}
    assert performed == [("providers.models", {"id": "new-conn", "workspace": ws, "refresh": True})]

    # Eviction while warm is off-thread MUST NOT resurrect the evicted scope!
    evict_entered = threading.Event()
    evict_release = threading.Event()
    evict_ws = str(tmp_path / "evicted-ws")
    evict_task = asyncio.create_task(
        mgmt.warm_providers(
            _FakeWarmManager(["stale-evicted"], entered=evict_entered, release=evict_release, performed=performed),
            evict_ws,
            refresh=False,
        )
    )
    assert await asyncio.to_thread(evict_entered.wait, 5.0)
    evicted_gen = mgmt._advance_roster_generation((evict_ws, False))
    mgmt._evicted_roster_generations[(evict_ws, False)] = evicted_gen
    mgmt.catalog_rosters.pop((evict_ws, False), None)
    evict_release.set()
    await evict_task
    assert (evict_ws, False) not in mgmt.catalog_rosters


def test_key_env_lock_serializes_readers_and_load_keys(tmp_path: Path, monkeypatch):
    from amplifier_web.host import config as host_config

    keys_file = tmp_path / "keys.env"
    keys_file.write_text("STAGE3_LOCK_TEST_KEY=secret-from-file\n", encoding="utf-8")
    monkeypatch.delenv("STAGE3_LOCK_TEST_KEY", raising=False)
    monkeypatch.setattr(host_config, "_KEY_FILE_VALUES", {})

    entered = threading.Event()
    release = threading.Event()
    real_read_keys = host_config._read_keys

    def slow_read_keys(path):
        vals = real_read_keys(path)
        if path == keys_file:
            entered.set()
            release.wait(timeout=5.0)
        return vals

    monkeypatch.setattr(host_config, "_read_keys", slow_read_keys)

    writer = threading.Thread(target=host_config._load_keys, args=(keys_file,))
    try:
        writer.start()
        assert entered.wait(timeout=5.0)

        reader_done = threading.Event()
        observed_source: list[str] = []

        def reader():
            observed_source.append(host_config.credential_environment_source("STAGE3_LOCK_TEST_KEY"))
            reader_done.set()

        t_read = threading.Thread(target=reader)
        t_read.start()
        # Reader MUST block on _KEY_ENV_LOCK until writer completes (cannot observe mid-update state).
        assert not reader_done.wait(timeout=0.08)
        release.set()
        writer.join(timeout=5.0)
        t_read.join(timeout=5.0)
        assert observed_source == ["key-file"]
        assert "STAGE3_LOCK_TEST_KEY" not in host_config.worker_environment()
    finally:
        release.set()
        os.environ.pop("STAGE3_LOCK_TEST_KEY", None)


def test_read_yaml_content_hash_cache_same_size_same_mtime_and_error_parity(tmp_path: Path):
    import yaml

    # Missing, non-directory parent, and NUL-byte paths match Path.exists() parity.
    assert shared_settings.read_yaml(tmp_path / "does-not-exist.yaml") == {}
    regular = tmp_path / "file-not-dir"
    regular.write_bytes(b"x")
    assert shared_settings.read_yaml(regular / "settings.yaml") == {}
    assert shared_settings.read_yaml(str(tmp_path / "bad\x00name.yaml")) == {}

    # Directory path raises OSError (IsADirectoryError on POSIX, PermissionError on Windows).
    sub = tmp_path / "subdir"
    sub.mkdir()
    with pytest.raises(OSError):
        shared_settings.read_yaml(sub)

    empty = tmp_path / "empty.yaml"
    empty.write_bytes(b"")
    assert shared_settings.read_yaml(empty) == {}

    bad = tmp_path / "list.yaml"
    bad.write_bytes(b"- a\n- b\n")
    with pytest.raises(ValueError, match="Settings must be a mapping"):
        shared_settings.read_yaml(bad)

    # Exact SafeLoader parity: tab after colon raises YAMLError just like Foundation's yaml.safe_load.
    tab_yaml = tmp_path / "tab.yaml"
    tab_yaml.write_bytes(b"matrix:\tbalanced\n")
    with pytest.raises(yaml.YAMLError):
        shared_settings.read_yaml(tab_yaml)

    # Same-size, same-inode, IDENTICAL-mtime rewrite MUST NOT serve stale cached data!
    cfg = tmp_path / "settings.yaml"
    cfg.write_bytes(b"a: 1\n")
    st0 = cfg.stat()
    first = shared_settings.read_yaml(cfg)
    assert first == {"a": 1}

    # Mutating returned dict must not corrupt the cache.
    first["a"] = 999
    assert shared_settings.read_yaml(cfg) == {"a": 1}

    # Overwrite in place with same byte length and force identical mtime/atime!
    cfg.write_bytes(b"a: 2\n")
    os.utime(cfg, ns=(st0.st_atime_ns, st0.st_mtime_ns))
    assert cfg.stat().st_size == st0.st_size
    assert cfg.stat().st_mtime_ns == st0.st_mtime_ns
    assert shared_settings.read_yaml(cfg) == {"a": 2}


def test_access_mode_read_mode_closes_connection_on_success_and_error(tmp_path: Path, monkeypatch):
    assert access_mode.read_mode(tmp_path, str(tmp_path), "sess-1") == "ask"

    db_path = tmp_path / "app.sqlite3"
    conn = sqlite3.connect(db_path)
    conn.execute("CREATE TABLE state_records (kind TEXT, id TEXT, value TEXT)")
    conn.execute("CREATE TABLE commands (id TEXT PRIMARY KEY, fingerprint TEXT, receipt TEXT)")
    conn.commit()
    conn.close()

    closed_flags: list[bool] = []
    real_connect = access_mode.sqlite3.connect

    class TrackingConnection:
        def __init__(self, inner):
            self._inner = inner

        def __getattr__(self, name):
            return getattr(self._inner, name)

        def close(self):
            closed_flags.append(True)
            return self._inner.close()

    monkeypatch.setattr(access_mode.sqlite3, "connect", lambda *a, **k: TrackingConnection(real_connect(*a, **k)))
    assert access_mode.read_mode(tmp_path, str(tmp_path), "sess-1") == "ask"
    assert closed_flags == [True]

    # Also closes when check_storage_layout raises!
    monkeypatch.setattr("amplifier_web.storage_layout.check_storage_layout", lambda _db: (_ for _ in ()).throw(RuntimeError("boom")))
    with pytest.raises(RuntimeError, match="boom"):
        access_mode.read_mode(tmp_path, str(tmp_path), "sess-1")
    assert closed_flags == [True, True]


async def test_copilot_cold_providers_models_and_discover_catalog_do_not_block(tmp_path: Path, monkeypatch):
    """Cold provider-github-copilot model listing schedules single-flight background discovery instead of blocking."""
    from amplifier_web.preferences import SettingsStore
    from amplifier_web.provider_catalog import model_key
    from amplifier_web.service import AppService

    class NoWorkers:
        async def close(self):
            pass

    monkeypatch.setenv("OPENAI_API_KEY", "test-openai-key")
    monkeypatch.setenv("GITHUB_TOKEN", "test-gh-token")
    data_dir = tmp_path / "app"
    monkeypatch.setenv("AMPLIFIER_WEB_HOME", str(data_dir))
    service = AppService(data_dir, NoWorkers(), workspace=tmp_path)
    service.management = Management(service)
    SettingsStore(service.data_dir).update(
        tmp_path,
        "global",
        lambda values: values.update(
            config={
                "providers": [
                    {"id": "copilot", "module": "provider-github-copilot", "config": {}},
                    {"id": "openai", "module": "provider-openai", "config": {"base_url": "https://fast.invalid"}},
                ]
            }
        ),
    )

    copilot_started = asyncio.Event()
    copilot_release = asyncio.Event()
    calls: list[str] = []

    async def fake_probe(self, action, args, workspace):
        calls.append(args["id"])
        if args["id"] == "copilot":
            copilot_started.set()
            await copilot_release.wait()
            return {
                "models": [{"id": "gpt-5-copilot"}],
                "modelsSupported": True,
                "modelsProvenance": "provider-api",
                "providerMetadata": {"module": "provider-github-copilot", "info": {}},
            }
        return {
            "models": [{"id": "gpt-5-fast"}],
            "modelsSupported": True,
            "modelsProvenance": "provider-api",
            "providerMetadata": {"module": "provider-openai", "info": {}},
        }

    monkeypatch.setattr(SetupManager, "probe", fake_probe)
    try:
        manager = SetupManager(service.data_dir, catalog=service.management.provider_catalog)
        copilot_key = manager.catalog_key({"id": "copilot"}, str(tmp_path))
        service.state.setdefault("modelCatalogs", {})[copilot_key] = service.management.provider_catalog.entry(
            model_key(copilot_key)
        )

        # Direct providers.models without refresh must return immediately while Copilot probes in background.
        immediate = await asyncio.wait_for(
            manager.perform("providers.models", {"id": "copilot", "workspace": str(tmp_path)}),
            timeout=1.0,
        )
        assert immediate["models"] == []
        assert immediate["modelsProviderId"] == "copilot"
        await asyncio.wait_for(copilot_started.wait(), timeout=1.0)
        assert service.management.provider_catalog.entry(model_key(copilot_key))["phase"] == "working"
        assert service.management.provider_catalog.entry(model_key(copilot_key))["refreshing"] is True

        # discover_catalog without refresh returns fast OpenAI models immediately and coalesces onto Copilot's single flight.
        discovered = await asyncio.wait_for(manager.discover_catalog(str(tmp_path)), timeout=1.0)
        openai_key = manager.catalog_key({"id": "openai"}, str(tmp_path))
        assert [m["id"] for m in discovered["catalogs"][openai_key]["models"]] == ["gpt-5-fast"]
        assert discovered["catalogs"][copilot_key]["phase"] == "working"
        assert calls.count("copilot") == 1

        # Releasing the background probe populates cache and publishes to service.state['modelCatalogs'].
        copilot_release.set()
        for _ in range(200):
            if service.state["modelCatalogs"].get(copilot_key, {}).get("phase") == "ready":
                break
            await asyncio.sleep(0.01)
        assert service.state["modelCatalogs"][copilot_key]["phase"] == "ready"
        assert [m["id"] for m in service.state["modelCatalogs"][copilot_key]["models"]] == ["gpt-5-copilot"]

        # Explicit refresh=True still awaits live discovery synchronously.
        copilot_release.clear()
        refresh_task = asyncio.create_task(
            manager.perform("providers.models", {"id": "copilot", "workspace": str(tmp_path), "refresh": True})
        )
        await asyncio.sleep(0.02)
        assert not refresh_task.done()
        copilot_release.set()
        refreshed = await asyncio.wait_for(refresh_task, timeout=1.0)
        assert [m["id"] for m in refreshed["models"]] == ["gpt-5-copilot"]
        assert calls.count("copilot") == 2
    finally:
        await service.close()


async def test_stale_while_revalidate_and_warm_ordering(tmp_path: Path, monkeypatch):
    """Stale-TTL reads return immediately and refresh in background; warm_providers orders light providers before heavy."""
    from amplifier_web.preferences import SettingsStore
    from amplifier_web.provider_catalog import ProviderCatalog, model_key
    from amplifier_web.service import AppService

    class NoWorkers:
        async def close(self):
            pass

    monkeypatch.setenv("OPENAI_API_KEY", "test-openai-key")
    monkeypatch.setenv("GITHUB_TOKEN", "test-gh-token")
    data_dir = tmp_path / "app"
    monkeypatch.setenv("AMPLIFIER_WEB_HOME", str(data_dir))
    now = [1000.0]
    updates_seen: list[tuple] = []
    service = AppService(data_dir, NoWorkers(), workspace=tmp_path)
    cache = ProviderCatalog(
        data_dir / "cache" / "catalog.json",
        ttl=60,
        clock=lambda: now[0],
        on_background_update=updates_seen.append,
    )
    service.management = Management(service)
    service.management.provider_catalog = cache
    SettingsStore(service.data_dir).update(
        tmp_path,
        "global",
        lambda values: values.update(
            config={
                "providers": [
                    {"id": "copilot", "module": "provider-github-copilot", "config": {}},
                    {"id": "openai", "module": "provider-openai", "config": {"base_url": "https://fast.invalid"}},
                ]
            }
        ),
    )

    version = [1]
    gate = asyncio.Event()
    gate.set()
    probe_order: list[str] = []

    async def fake_probe(self, action, args, workspace):
        probe_order.append(args["id"])
        await gate.wait()
        return {
            "models": [{"id": f"{args['id']}-v{version[0]}"}],
            "modelsSupported": True,
            "modelsProvenance": "provider-api",
            "providerMetadata": {"module": "provider-openai", "info": {}},
        }

    monkeypatch.setattr(SetupManager, "probe", fake_probe)
    try:
        # 1) warm_providers sorts lightweight providers ahead of heavy providers (even with concurrency=1).
        service.management.catalog_limit = asyncio.Semaphore(1)
        manager = SetupManager(service.data_dir, catalog=cache)
        await service.management.warm_providers(manager, str(tmp_path))
        assert probe_order == ["openai", "copilot"]

        # 2) Expire TTL (same revision): providers.models returns cached v1 immediately and refreshes v2 in background.
        now[0] += 120.0
        version[0] = 2
        gate.clear()
        stale_result = await asyncio.wait_for(
            manager.perform("providers.models", {"id": "openai", "workspace": str(tmp_path)}),
            timeout=1.0,
        )
        assert [m["id"] for m in stale_result["models"]] == ["openai-v1"]
        gate.set()
        openai_key = model_key(manager.catalog_key({"id": "openai"}, str(tmp_path)))
        for _ in range(200):
            if openai_key in updates_seen:
                break
            await asyncio.sleep(0.01)
        assert openai_key in updates_seen
        assert [m["id"] for m in cache.peek(openai_key)["models"]] == ["openai-v2"]

        # 3) Revision mismatch does NOT serve stale-while-revalidate; it awaits the new implementation.
        gate.clear()
        version[0] = 3
        monkeypatch.setattr(SetupManager, "catalog_revision", lambda self, args, ws: "new-impl-rev")
        rev_task = asyncio.create_task(
            manager.perform("providers.models", {"id": "openai", "workspace": str(tmp_path)})
        )
        await asyncio.sleep(0.02)
        assert not rev_task.done()
        gate.set()
        rev_result = await asyncio.wait_for(rev_task, timeout=1.0)
        assert [m["id"] for m in rev_result["models"]] == ["openai-v3"]
    finally:
        await service.close()


async def test_next_message_prepare_does_not_block_on_cold_copilot(tmp_path: Path, monkeypatch):
    """next_message_configuration.prepare() returns immediately when a cold Copilot connection is selected."""
    from amplifier_web import next_message_configuration
    from amplifier_web.preferences import SettingsStore
    from amplifier_web.service import AppService

    class NoWorkers:
        async def close(self):
            pass

    monkeypatch.setenv("GITHUB_TOKEN", "test-gh-token")
    data_dir = tmp_path / "app"
    monkeypatch.setenv("AMPLIFIER_WEB_HOME", str(data_dir))
    service = AppService(data_dir, NoWorkers(), workspace=tmp_path)
    service.management = Management(service)
    SettingsStore(service.data_dir).update(
        tmp_path,
        "global",
        lambda values: values.update(
            config={"providers": [{"id": "copilot", "module": "provider-github-copilot", "config": {}}]}
        ),
    )

    started = asyncio.Event()
    release = asyncio.Event()

    async def blocked_probe(self, action, args, workspace):
        started.set()
        await release.wait()
        return {"models": [{"id": "gpt-5"}], "modelsSupported": True, "modelsProvenance": "provider-api"}

    monkeypatch.setattr(SetupManager, "probe", blocked_probe)
    try:
        await service.dispatch("session.create", {"title": "cold-copilot-send"})
        session = service._session()
        session["pendingModelSelection"] = {"instance": "copilot", "model": "gpt-5"}
        prepared, guard = await asyncio.wait_for(
            next_message_configuration.prepare(service, dict(session)),
            timeout=1.0,
        )
        guard()
        assert prepared["pendingModelSelection"] == {"instance": "copilot", "model": "gpt-5"}
        await asyncio.wait_for(started.wait(), timeout=1.0)
        release.set()
    finally:
        release.set()
        await service.close()


async def test_verified_runtime_shared_prewarmed_and_packaged_catalog_keys_skip_full_hash(tmp_path: Path, monkeypatch):
    """Process-wide verified runtime reuse eliminates duplicate validate_bundle(), prewarm runs off first reply, and _packaged_runtime_info uses manifest-only verification."""
    from amplifier_web import consumer_runtime, consumer_updates, provider_catalog
    from amplifier_web.worker_diagnostics import StartupTimings

    runtime.clear_probe_runtime_cache()
    consumer_updates._observed_runtime.cache_clear()
    consumer_updates._observed_runtime_manifest.cache_clear()
    assert "manager.catalog.keys" in StartupTimings.PHASES

    home = tmp_path / "home"
    home.mkdir()
    payload = tmp_path / "payload"
    (payload / "python").mkdir(parents=True)
    (payload / "runtime").mkdir(parents=True)
    manifest_path = payload / "bundle.json"
    manifest_path.write_text('{"v": 1}', encoding="utf-8")
    sources_path = payload / "runtime" / "sources.json"
    sources_path.write_text('{"schema_version": 1, "sources": []}', encoding="utf-8")
    checksum = "a" * 64
    selected = PackagedRuntime(
        folder=payload.resolve(),
        sha256=checksum,
        sources=(),
        local_roots=(),
        manifest={"python": "python/python.exe" if os.name == "nt" else "python/bin/python3.13", "runtime": {"profiles": ["work"]}},
    )

    monkeypatch.setenv("AMPLIFIER_CONSUMER_BUNDLE", str(payload))
    monkeypatch.setenv("AMPLIFIER_CONSUMER_BUNDLE_SHA256", checksum)
    monkeypatch.setenv("AMPLIFIER_RUNTIME_IMMUTABLE", "1")
    monkeypatch.setattr(consumer_updates.sys, "prefix", str((payload / "python").resolve()))
    monkeypatch.setattr(runtime.sys, "prefix", str((payload / "python").resolve()))
    monkeypatch.setattr(consumer_updates, "runtime_qualification", lambda _h, _f: ({"version": "1.0.0"}, ("qual", 1)))
    monkeypatch.setattr(consumer_updates, "runtime_delivery", lambda _r, _v: {"kind": "composed"})

    full_loads: list[Path] = []
    manifest_loads: list[Path] = []

    def track_full(folder, *, expected_sha256):
        full_loads.append(Path(folder))
        if (Path(folder) / "bundle.json").read_text(encoding="utf-8") != '{"v": 1}':
            raise ValueError("Bundle differs from the selected release")
        return selected

    def track_fast(folder, *, expected_sha256):
        manifest_loads.append(Path(folder))
        if (Path(folder) / "runtime" / "sources.json").read_text(encoding="utf-8") != '{"schema_version": 1, "sources": []}':
            raise ValueError("Runtime sources tampered")
        return selected

    monkeypatch.setattr(consumer_runtime, "load_runtime", track_full)
    monkeypatch.setattr(consumer_updates, "load_runtime", track_full)
    monkeypatch.setattr(consumer_runtime, "_load_runtime_for_worker", track_fast)

    try:
        # 1) _packaged_runtime_info (used by host/session.py mounted_catalog_keys) must NOT trigger full validate_bundle().
        info = provider_catalog._packaged_runtime_info(home)
        assert info is not None
        got_sources, digest = info
        assert got_sources == sources_path.resolve() and digest == checksum
        assert full_loads == []
        assert len(manifest_loads) == 1

        # Repeated calls hit _observed_runtime_manifest cache without re-reading.
        assert provider_catalog._packaged_runtime_info(home) == info
        assert len(manifest_loads) == 1

        # Tampering runtime/sources.json invalidates _observed_runtime_manifest immediately (non-vacuous).
        saved_sources = sources_path.read_bytes()
        sources_path.write_bytes(saved_sources + b"\n")
        with pytest.raises(ValueError, match="tampered"):
            consumer_updates.running_runtime(home, verify_files=False)
        assert len(manifest_loads) == 2
        sources_path.write_bytes(saved_sources)

        # 2) prewarm_consumer_runtime() verifies once in background, then running_runtime, RuntimeManager, and probe_command all reuse it!
        mgr = runtime.RuntimeManager()
        mgr.home = home
        await mgr.prewarm_consumer_runtime()
        assert len(full_loads) == 1
        assert consumer_updates.running_runtime(home).sha256 == checksum
        assert mgr._load_consumer_runtime(selected.folder, checksum).sha256 == checksum
        assert runtime.probe_command(tmp_path / "provider_probe.py")[-1].endswith("provider_probe.py")
        assert len(full_loads) == 1

        # Mutating bundle.json invalidates the shared cache immediately.
        saved_manifest = manifest_path.read_bytes()
        manifest_path.write_bytes(saved_manifest + b"\n")
        with pytest.raises(ValueError, match="Bundle differs"):
            mgr._load_consumer_runtime(selected.folder, checksum)
        assert len(full_loads) == 2
        manifest_path.write_bytes(saved_manifest)
    finally:
        runtime.clear_probe_runtime_cache()
        consumer_updates._observed_runtime.cache_clear()
        consumer_updates._observed_runtime_manifest.cache_clear()
