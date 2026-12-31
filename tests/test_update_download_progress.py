"""Focused regression tests for update download progress and validation transitions."""
from __future__ import annotations

import asyncio
import hashlib
import io
from pathlib import Path
from types import SimpleNamespace

import pytest

from amplifier_web import app_updates, clean_start_reset, consumer_updates, release_channels
from amplifier_web.updates import UpdateManager


def _artifact(name: str, payload: bytes) -> dict:
    return {
        "url": f"https://github.com/microsoft/amplifier-unified/releases/download/v0.145.24/{name}",
        "sha256": hashlib.sha256(payload).hexdigest(),
        "size": len(payload),
    }


def _recipe(app_bytes: bytes, runtime_bytes: bytes, manifest_bytes: bytes) -> dict:
    return {
        "schemaVersion": 1,
        "kind": "amplifier-release",
        "version": "0.145.24",
        "revision": "a" * 40,
        "target": "windows-x86_64",
        "sequence": 2,
        "application": _artifact("application.zip", app_bytes),
        "runtime": _artifact("runtime.zip", runtime_bytes),
        "manifest": _artifact("manifest.json", manifest_bytes),
    }


def _make_stub_manager(tmp_path: Path):
    state = {"updates": {"phase": "available", "applicationIntent": None}}
    publishes = []
    progress_publishes = []
    service_lock = asyncio.Lock()

    class StubService:
        def __init__(self):
            self.state = state
            self.lock = service_lock

        def _publish_progress(self, *, session_ids=None, record_only=False, global_keys=()):
            progress_publishes.append(dict(self.state["updates"]["downloadProgress"]))

    class StubDiagnostics:
        state = {"attemptId": "c" * 32}

        def sync(self, _phase, fn, *args, **kwargs):
            return fn(*args, **kwargs)

        async def run(self, _phase, fn, *args, **kwargs):
            return await fn(*args, **kwargs)

        def clear_failure(self):
            pass

        def record(self, *_args, **_kwargs):
            pass

    class StubManager:
        def __init__(self):
            self.home = tmp_path
            self.directory = tmp_path / "updates"
            self.directory.mkdir(parents=True, exist_ok=True)
            self.service = StubService()
            self.diagnostics = StubDiagnostics()

        async def publish(self, **values):
            async with self.service.lock:
                self.service.state["updates"].update(values)
                publishes.append(dict(values))

    return StubManager(), state, publishes, progress_publishes


def test_release_channels_download_reports_monotonic_progress_and_tolerates_callback_errors(tmp_path, monkeypatch):
    app_bytes = b"A" * (1536 * 1024)
    runtime_bytes = b"R" * (2048 * 1024)
    manifest_bytes = b'{"ok":true}'
    recipe = _recipe(app_bytes, runtime_bytes, manifest_bytes)
    total = len(app_bytes) + len(runtime_bytes) + len(manifest_bytes)
    blobs = {
        recipe["application"]["url"]: app_bytes,
        recipe["runtime"]["url"]: runtime_bytes,
        recipe["manifest"]["url"]: manifest_bytes,
    }
    monkeypatch.setattr(release_channels, "_open", lambda url: io.BytesIO(blobs[url]))

    seen = []

    def record(downloaded, expected_total):
        seen.append((downloaded, expected_total))

    release_channels.download(recipe, tmp_path / "full", on_progress=record)
    assert seen
    assert all(expected_total == total for _, expected_total in seen)
    assert [d for d, _ in seen] == sorted(d for d, _ in seen)
    assert seen[-1] == (total, total)

    # Raising inside on_progress must never abort or corrupt the download.
    def boom(_downloaded, _total):
        raise RuntimeError("progress observer failed")

    folder = release_channels.download(recipe, tmp_path / "raising", on_progress=boom)
    assert (folder / "application.zip").read_bytes() == app_bytes
    assert (folder / "runtime.zip").read_bytes() == runtime_bytes
    assert (folder / "manifest.json").read_bytes() == manifest_bytes


def test_release_channels_download_reused_and_failed_reuse_runtime_is_monotonic(tmp_path, monkeypatch):
    app_bytes = b"A" * 4096
    runtime_bytes = b"R" * 8192
    manifest_bytes = b"{}"
    recipe = _recipe(app_bytes, runtime_bytes, manifest_bytes)
    total = len(app_bytes) + len(runtime_bytes) + len(manifest_bytes)
    blobs = {
        recipe["application"]["url"]: app_bytes,
        recipe["runtime"]["url"]: runtime_bytes,
        recipe["manifest"]["url"]: manifest_bytes,
    }
    monkeypatch.setattr(release_channels, "_open", lambda url: io.BytesIO(blobs[url]))

    # Valid retained runtime is reused and reported once on completion.
    good_retained = tmp_path / "good-runtime.zip"
    good_retained.write_bytes(runtime_bytes)
    seen_reused = []
    release_channels.download(recipe, tmp_path / "reused", retained_runtime=good_retained,
                              on_progress=lambda d, t: seen_reused.append((d, t)))
    assert [d for d, _ in seen_reused] == sorted(d for d, _ in seen_reused)
    assert seen_reused[-1] == (total, total)

    # Corrupt retained runtime falls back to network without regressing progress.
    bad_retained = tmp_path / "bad-runtime.zip"
    bad_retained.write_bytes(b"X" * len(runtime_bytes))
    seen_fallback = []
    release_channels.download(recipe, tmp_path / "fallback", retained_runtime=bad_retained,
                              on_progress=lambda d, t: seen_fallback.append((d, t)))
    assert [d for d, _ in seen_fallback] == sorted(d for d, _ in seen_fallback)
    assert seen_fallback[-1] == (total, total)

    # Custom fetch_asset without an on_progress parameter remains compatible.
    def custom_fetch(artifact, destination):
        Path(destination).write_bytes(blobs[artifact["url"]])

    seen_custom = []
    release_channels.download(recipe, tmp_path / "custom", fetch_asset=custom_fetch,
                              on_progress=lambda d, t: seen_custom.append((d, t)))
    assert seen_custom[-1] == (total, total)


@pytest.mark.asyncio
@pytest.mark.parametrize("headers,expect_total", [
    ({"content-length": "6"}, 6),
    ({}, None),
    ({"content-length": "6", "content-encoding": "gzip"}, None),
    ({"content-length": "3"}, None),  # overshoot falls back to indeterminate
])
async def test_consumer_updates_single_archive_progress(tmp_path, monkeypatch, headers, expect_total):
    payload = b"123456"
    delivery = {
        "url": "https://github.com/microsoft/amplifier-unified/releases/download/v0.145.24/amplifier-unified-0.145.24-windows-x86_64.zip",
        "sha256": hashlib.sha256(payload).hexdigest(),
        "manifestSha256": "b" * 64,
        "target": "windows-x86_64",
    }

    class FakeResponse:
        def __init__(self):
            self.headers = headers

        def raise_for_status(self):
            return None

        async def aiter_bytes(self, _chunk_size):
            yield payload[:3]
            yield payload[3:]

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

    monkeypatch.setattr(consumer_updates.artifacts, "_get", lambda _client, _url: FakeResponse())

    seen = []
    result = await consumer_updates.download(
        tmp_path / "archive", delivery, version="0.145.24", target="windows-x86_64",
        on_progress=lambda d, t: seen.append((d, t)),
    )
    assert result.read_bytes() == payload
    assert seen[-1] == (6, expect_total)

    # Raising inside on_progress must not fail single-archive downloads either.
    result2 = await consumer_updates.download(
        tmp_path / "archive-raising", delivery, version="0.145.24", target="windows-x86_64",
        on_progress=lambda _d, _t: (_ for _ in ()).throw(RuntimeError("boom")),
    )
    assert result2.read_bytes() == payload


@pytest.mark.asyncio
async def test_stage_consumer_throttles_progress_transitions_to_validating_and_fences_late_callbacks(tmp_path, monkeypatch):
    app_bytes, runtime_bytes, manifest_bytes = b"A" * 100, b"R" * 900, b"{}"
    recipe = _recipe(app_bytes, runtime_bytes, manifest_bytes)
    total = len(app_bytes) + len(runtime_bytes) + len(manifest_bytes)
    selection = {
        "kind": "composed",
        "recipe": recipe,
        "target": "windows-x86_64",
        "manifestSha256": recipe["manifest"]["sha256"],
    }
    release = {"latest": "v0.145.24", "revision": "a" * 40, "consumerBundle": selection}
    manager, state, publishes, progress_publishes = _make_stub_manager(tmp_path)

    monkeypatch.setattr(app_updates.review_mode, "require_public_host", lambda _v: None)
    monkeypatch.setattr(app_updates, "_require_composed_bootstrap", lambda *_a, **_k: asyncio.sleep(0))
    monkeypatch.setattr(app_updates, "_require_launcher_reads", lambda *_a, **_k: asyncio.sleep(0))
    monkeypatch.setattr(app_updates, "_require_channel", lambda *_a, **_k: None)
    monkeypatch.setattr(app_updates.components, "installed_graph", lambda: [])
    monkeypatch.setattr(app_updates.components, "digest", lambda _g: "d" * 64)

    captured_callback = {}
    fake_now = [100.0]
    monkeypatch.setattr(app_updates.time, "monotonic", lambda: fake_now[0])

    async def fake_download(_folder, _selection, *, version, target, home=None, on_progress=None):
        captured_callback["fn"] = on_progress
        for i in range(1, 200):
            fake_now[0] += 0.001
            on_progress(i, total)
        fake_now[0] += 2.0
        on_progress(total // 2, total)
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        on_progress(total, total)
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        return tmp_path / "downloaded"

    async def fake_stage_candidate(_home, _archive, **_kwargs):
        assert state["updates"]["phase"] == "validating"
        assert state["updates"]["downloadProgress"] is None
        assert "Unpacking and verifying Amplifier v0.145.24" in state["updates"]["detail"]
        fake_now[0] += 5.0
        captured_callback["fn"](total // 4, total)
        await asyncio.sleep(0)
        assert state["updates"]["phase"] == "validating"
        assert state["updates"]["downloadProgress"] is None
        return {
            "attemptId": "c" * 32,
            "revision": "a" * 40,
            "version": "0.145.24",
            "extras": [],
            "componentGraph": [],
            "componentDigest": "d" * 64,
            "consumerBundle": selection,
        }

    monkeypatch.setattr(consumer_updates, "download", fake_download)
    monkeypatch.setattr(consumer_updates, "stage_candidate", fake_stage_candidate)
    monkeypatch.setattr(app_updates, "write_private", lambda *_a, **_k: None)

    await app_updates._stage_consumer(manager, release, [])

    assert publishes[0]["phase"] == "staging"
    assert publishes[0]["detail"] == "Downloading Amplifier v0.145.24…"
    assert publishes[0]["downloadProgress"]["percent"] == 0
    assert publishes[0]["downloadProgress"]["totalBytes"] == total
    assert len(progress_publishes) <= 2
    assert progress_publishes[-1]["percent"] == 100
    assert any(p.get("phase") == "validating" and p.get("downloadProgress") is None for p in publishes)
    assert state["updates"]["phase"] == "app-staged"


@pytest.mark.asyncio
async def test_stage_consumer_cancellation_fences_late_progress(tmp_path, monkeypatch):
    recipe = _recipe(b"A" * 100, b"R" * 900, b"{}")
    selection = {
        "kind": "composed",
        "recipe": recipe,
        "target": "windows-x86_64",
        "manifestSha256": recipe["manifest"]["sha256"],
    }
    release = {"latest": "v0.145.24", "revision": "a" * 40, "consumerBundle": selection}
    manager, _state, _publishes, progress_publishes = _make_stub_manager(tmp_path)

    monkeypatch.setattr(app_updates.review_mode, "require_public_host", lambda _v: None)
    monkeypatch.setattr(app_updates, "_require_composed_bootstrap", lambda *_a, **_k: asyncio.sleep(0))
    monkeypatch.setattr(app_updates.components, "installed_graph", lambda: [])

    captured = {}

    async def cancelled_download(_folder, _selection, *, on_progress=None, **_kwargs):
        captured["fn"] = on_progress
        raise asyncio.CancelledError()

    monkeypatch.setattr(consumer_updates, "download", cancelled_download)

    with pytest.raises(asyncio.CancelledError):
        await app_updates._stage_consumer(manager, release, [])

    before = len(progress_publishes)
    captured["fn"](500, 1002)
    await asyncio.sleep(0)
    assert len(progress_publishes) == before


def test_derive_state_clears_download_progress_outside_staging_and_clean_start_blocks_validating(monkeypatch):
    service = SimpleNamespace(
        closed=False,
        update_manager=None,
        state={
            "sessions": [],
            "setup": {"operations": {}},
            "updates": {
                "phase": "validating",
                "downloadProgress": {"stage": "downloading", "bytesDownloaded": 100, "totalBytes": 1000, "percent": 10},
            },
        },
        runtime=SimpleNamespace(has_pending_operations=lambda: False),
    )
    stub_clean_manager = SimpleNamespace(
        service=service,
        setup_manager=None,
        global_setup_manager=None,
        workspace_setup_managers={},
        catalog_refresh_task=None,
        provider_catalog=SimpleNamespace(pending={}),
        pending_config_tasks={},
    )
    with pytest.raises(clean_start_reset.CleanStartUnchanged, match="Finish the current update"):
        clean_start_reset._idle(stub_clean_manager)

    # _derive_state clears downloadProgress when phase != 'staging' and reports change.
    dummy_mgr = SimpleNamespace(
        service=service,
        requires_idle=lambda _s: False,
        blockers=lambda: [],
    )
    monkeypatch.setattr("amplifier_web.update_health.activation", lambda _m: None)
    monkeypatch.setattr("amplifier_web.update_health.publish", lambda _m: None)
    monkeypatch.setattr("amplifier_web.windows_launcher_follow.project", lambda _m: None)
    monkeypatch.setattr("amplifier_web.update_restart.publish_targets", lambda _m, **_k: None)

    changed = UpdateManager._derive_state(dummy_mgr)
    assert changed is True
    assert service.state["updates"]["downloadProgress"] is None
