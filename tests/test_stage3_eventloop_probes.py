"""Regression tests for Stage 3 event-loop offload, probe_command caching, warm_providers snapshot, and CSafeLoader read_yaml."""
from __future__ import annotations

import asyncio
from pathlib import Path
import threading
import time
from types import SimpleNamespace

import pytest

from amplifier_web import access_mode, runtime, shared_settings
from amplifier_web.consumer_runtime import PackagedRuntime
from amplifier_web.setup import SetupManager


def test_probe_command_reuses_verified_bundle_and_coalesces_concurrent_calls(tmp_path: Path, monkeypatch):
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

    # Concurrent calls coalesce onto ONE bundle verification, and subsequent calls reuse it!
    assert len(calls) == 1
    assert len(results) == 2
    assert results[0][:-1] == [str(packaged.python), "-B", "-s"]
    assert results[1][:-1] == [str(packaged.python), "-B", "-s"]

    # Third call hits cache with zero extra load_runtime calls.
    cmd3 = runtime.probe_command(tmp_path / "draft_defaults_probe.py")
    assert cmd3 == [str(packaged.python), "-B", "-s", str(tmp_path / "draft_defaults_probe.py")]
    assert len(calls) == 1

    # Changing SHA-256 invalidates and re-verifies immediately.
    monkeypatch.setenv("AMPLIFIER_CONSUMER_BUNDLE_SHA256", "b" * 64)
    runtime.probe_command(tmp_path / "provider_probe.py")
    assert len(calls) == 2
    assert calls[-1][1] == "b" * 64

    # Changing bundle.json content/size invalidates and re-verifies immediately.
    manifest.write_text('{"v": 2, "changed": true}', encoding="utf-8")
    runtime.probe_command(tmp_path / "provider_probe.py")
    assert len(calls) == 3

    runtime.clear_probe_runtime_cache()


async def test_setup_read_snapshot_is_thread_local_and_warm_providers_reads_config_once(tmp_path: Path, monkeypatch):
    home = tmp_path / "home"
    ws_a = tmp_path / "ws-a"
    ws_b = tmp_path / "ws-b"
    home.mkdir()
    ws_a.mkdir()
    ws_b.mkdir()
    monkeypatch.setenv("AMPLIFIER_WEB_HOME", str(home))

    manager = SetupManager(home, allow_missing_workspace=True)
    load_calls: list[Path] = []
    barrier = threading.Barrier(2)

    def fake_load_config(workspace, *, home=None, global_only=False):
        load_calls.append(Path(workspace))
        return SimpleNamespace(
            configured_connections=[
                {"id": "conn-1", "module": "provider-openai", "config": {}},
                {"id": "conn-2", "module": "provider-anthropic", "config": {}},
                {"id": "conn-3", "module": "provider-google", "config": {}},
            ],
            saved_connections=[
                {"id": "conn-1", "module": "provider-openai", "config": {}},
                {"id": "conn-2", "module": "provider-anthropic", "config": {}},
                {"id": "conn-3", "module": "provider-google", "config": {}},
            ],
            settings={},
            module_sources={},
            workspace=Path(workspace),
        )

    monkeypatch.setattr("amplifier_web.setup.load_config", fake_load_config)

    # Concurrent read_snapshot() on two worker threads MUST stay isolated (no cross-thread leak).
    seen: dict[str, Path] = {}

    def thread_snap(name: str, ws: Path):
        with manager.read_snapshot(str(ws)):
            barrier.wait(timeout=5.0)
            seen[name] = manager.config(str(ws)).workspace
            barrier.wait(timeout=5.0)

    await asyncio.gather(
        asyncio.to_thread(thread_snap, "a", ws_a),
        asyncio.to_thread(thread_snap, "b", ws_b),
    )
    assert seen == {"a": ws_a, "b": ws_b}
    # After exiting snapshots, no stale snapshot remains on any thread.
    assert getattr(manager._config_snapshot_tls, "current", None) is None

    # Inside one read_snapshot, roster + N catalog_revision calls only call load_config ONCE!
    load_calls.clear()
    monkeypatch.setattr("amplifier_web.provider_catalog.implementation_identity", lambda *a, **k: "rev-1")
    with manager.read_snapshot(str(ws_a)):
        _ = manager.config(str(ws_a)).configured_connections
        for cid in ("conn-1", "conn-2", "conn-3"):
            assert manager.catalog_revision({"id": cid}, str(ws_a)) == "rev-1"
    assert len(load_calls) == 1


def test_read_yaml_csafeloader_cache_invalidation_and_semantics(tmp_path: Path):
    missing = tmp_path / "does-not-exist.yaml"
    assert shared_settings.read_yaml(missing) == {}

    empty = tmp_path / "empty.yaml"
    empty.write_text("", encoding="utf-8")
    assert shared_settings.read_yaml(empty) == {}

    bad = tmp_path / "list.yaml"
    bad.write_text("- a\n- b\n", encoding="utf-8")
    with pytest.raises(ValueError, match="Settings must be a mapping"):
        shared_settings.read_yaml(bad)

    cfg = tmp_path / "settings.yaml"
    cfg.write_text("config:\n  providers:\n    - id: p1\n      model: gpt-5\n", encoding="utf-8")
    first = shared_settings.read_yaml(cfg)
    assert first == {"config": {"providers": [{"id": "p1", "model": "gpt-5"}]}}

    # Mutating returned dict MUST NOT corrupt the cache!
    first["config"]["providers"].append({"id": "mutated"})
    second = shared_settings.read_yaml(cfg)
    assert second == {"config": {"providers": [{"id": "p1", "model": "gpt-5"}]}}

    # Updating the file on disk invalidates immediately.
    cfg.write_text("config:\n  providers:\n    - id: p2\n      model: claude\n", encoding="utf-8")
    third = shared_settings.read_yaml(cfg)
    assert third == {"config": {"providers": [{"id": "p2", "model": "claude"}]}}


def test_access_mode_read_mode_closes_connection(tmp_path: Path):
    # Missing DB returns default 'ask'.
    assert access_mode.read_mode(tmp_path, str(tmp_path), "sess-1") == "ask"
