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

    def __init__(self, row_id: str, *, entered: threading.Event | None = None, release: threading.Event | None = None):
        self._row_id = row_id
        self._entered = entered
        self._release = release

    def config(self, _ws):
        if self._entered is not None and self._release is not None:
            self._entered.set()
            self._release.wait(timeout=5.0)
        return SimpleNamespace(
            configured_connections=[{"id": self._row_id, "module": "provider-openai", "config": {}}]
        )

    def provider_rows(self, _ws):
        return [{"id": self._row_id, "module": "provider-openai", "enabled": True}]

    def catalog_key(self, args, _ws):
        return f"key:{args['id']}"

    def catalog_revision(self, _args, _ws):
        return "rev-1"


async def test_warm_providers_drops_superseded_out_of_order_inspection(tmp_path: Path):
    """If an older warm_providers() thread finishes after a newer one, it must not overwrite the newer roster."""
    ws = str(tmp_path)
    old_entered = threading.Event()
    release_old = threading.Event()
    published_rosters: list[list[str]] = []

    mgmt = object.__new__(Management)
    state = {"setup": {"providersWorkspace": ws, "providersLocation": {"kind": "workspace"}}, "modelCatalogs": {}}
    mgmt.service = SimpleNamespace(
        lock=asyncio.Lock(),
        state=state,
        _state=state,
        management=mgmt,
        runtime=None,
        projections=SimpleNamespace(sessions=lambda _s: SimpleNamespace(active=())),
        _publish_changes=lambda **_kw: None,
    )
    mgmt.provider_catalog = _FakeWarmCatalog()
    mgmt.catalog_rosters = {}
    mgmt._warm_generations = {}
    mgmt.publish_catalog_roster = lambda _mgr, _w, rows: (published_rosters.append([r["id"] for r in rows]) or True)

    old_task = asyncio.create_task(
        mgmt.warm_providers(_FakeWarmManager("old-conn", entered=old_entered, release=release_old), ws)
    )
    assert await asyncio.to_thread(old_entered.wait, 5.0)
    # Newer warm starts and finishes while old_task is still in worker thread!
    await mgmt.warm_providers(_FakeWarmManager("new-conn"), ws)
    release_old.set()
    await old_task

    assert mgmt.catalog_rosters[(ws, False)] == {"key:new-conn"}
    assert published_rosters == [["new-conn"]]
    assert set(state["modelCatalogs"]) == {"key:new-conn"}


def test_read_yaml_content_hash_cache_same_size_same_mtime_and_error_parity(tmp_path: Path):
    # Missing, non-directory parent, and NUL-byte paths return {} (matching Path.exists() parity).
    assert shared_settings.read_yaml(tmp_path / "does-not-exist.yaml") == {}
    regular = tmp_path / "file-not-dir"
    regular.write_text("x", encoding="utf-8")
    assert shared_settings.read_yaml(regular / "settings.yaml") == {}
    assert shared_settings.read_yaml(str(tmp_path / "bad\x00name.yaml")) == {}

    # Directory path raises OSError (IsADirectoryError on POSIX, PermissionError on Windows).
    sub = tmp_path / "subdir"
    sub.mkdir()
    with pytest.raises(OSError):
        shared_settings.read_yaml(sub)

    empty = tmp_path / "empty.yaml"
    empty.write_text("", encoding="utf-8")
    assert shared_settings.read_yaml(empty) == {}

    bad = tmp_path / "list.yaml"
    bad.write_text("- a\n- b\n", encoding="utf-8")
    with pytest.raises(ValueError, match="Settings must be a mapping"):
        shared_settings.read_yaml(bad)

    # Same-size, same-inode, IDENTICAL-mtime rewrite MUST NOT serve stale cached data!
    cfg = tmp_path / "settings.yaml"
    cfg.write_text("a: 1\n", encoding="utf-8")
    st0 = cfg.stat()
    first = shared_settings.read_yaml(cfg)
    assert first == {"a": 1}

    # Mutating returned dict must not corrupt the cache.
    first["a"] = 999
    assert shared_settings.read_yaml(cfg) == {"a": 1}

    # Overwrite in place with same byte length and force identical mtime/atime!
    with open(cfg, "wb") as f:
        f.write(b"a: 2\n")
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
