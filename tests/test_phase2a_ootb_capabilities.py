"""Focused regression tests for Phase 2A OOTB Reach, QEMU keymaps, placement, and guidance."""
from __future__ import annotations

import asyncio
import hashlib
import json
import sqlite3
import sys
import zipfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from amplifier_web import app_guidance
from amplifier_web import default_environment_bootstrap as bootstrap
from amplifier_web import execution_placement as placement
from amplifier_web import reach_bootstrap
from amplifier_web import reach_delivery
from amplifier_web import task_environments as owner
from amplifier_web.computers import Computers
from amplifier_web.errors import AppError
from amplifier_web.smart_tools import SmartToolsManager


class _MinimalService:
    def __init__(self, data_dir: Path):
        self.data_dir = data_dir
        self.instance_id = "test-instance"
        self.state = {"revision": 1, "computerSelections": {}}
        self.lock = asyncio.Lock()
        self.db = sqlite3.connect(":memory:")
        self.db.execute(
            "CREATE TABLE commands(id TEXT PRIMARY KEY, action TEXT, fingerprint TEXT, "
            "origin TEXT, caller TEXT, receipt TEXT, result TEXT, created_at REAL)"
        )
        self.smart_tools = SmartToolsManager(self)
        self.computers = Computers(self)

    def _publish_changes(self, *, sessions=(), globals=()):
        self._publish()

    def _publish(self):
        self.db.commit()

    def _session(self, sid):
        return {"id": sid}

    async def close(self):
        await self.smart_tools.close()
        self.db.close()


def _make_reach_zip(tmp_path: Path, rel_executable: str = "amplifier-reach/amplifier-reach"):
    archive = tmp_path / "reach-packaged.zip"
    payload = b"#!/bin/sh\necho ok\n"
    with zipfile.ZipFile(archive, "w") as zf:
        info = zipfile.ZipInfo(rel_executable)
        info.external_attr = 0o100755 << 16
        zf.writestr(info, payload)
    sha = hashlib.sha256(archive.read_bytes()).hexdigest()
    size = archive.stat().st_size
    plat = reach_bootstrap.platform_key()
    release = {
        "schema": 1,
        "version": "0.6.8",
        "source_revision": "9" * 40,
        "platforms": {
            plat: {
                "url": "https://example.invalid/reach.zip",
                "sha256": sha,
                "bytes": size,
                "executable": rel_executable,
            }
        },
    }
    return archive, release


@pytest.mark.asyncio
async def test_ensure_packaged_caller_extracts_offline_and_never_downloads(tmp_path, monkeypatch):
    archive, release = _make_reach_zip(tmp_path)
    cache = tmp_path / "reach-cache"
    monkeypatch.setattr(reach_bootstrap, "cache_directory", lambda: cache)
    monkeypatch.setattr(reach_delivery, "_selected", lambda: (release, "a" * 64))
    monkeypatch.setattr(
        reach_bootstrap,
        "urlopen",
        lambda *a, **k: pytest.fail("ensure_packaged_caller must never download over network"),
    )

    # Without a packaged runtime asset, returns None cleanly with zero network.
    monkeypatch.setattr(reach_delivery, "_packaged_asset", lambda _rel, _sha: None)
    assert await reach_delivery.ensure_packaged_caller() is None

    # With a packaged runtime asset, extracts offline and verifies checksum.
    monkeypatch.setattr(reach_delivery, "_packaged_asset", lambda _rel, _sha: archive)
    first = await reach_delivery.ensure_packaged_caller()
    assert first is not None and Path(first).is_file()

    # Subsequent call reuses the already-extracted caller without calling reach_bootstrap.install again.
    monkeypatch.setattr(
        reach_bootstrap,
        "install",
        lambda *a, **k: pytest.fail("already extracted caller should be reused without reinstalling"),
    )
    second = await reach_delivery.ensure_packaged_caller()
    assert second == first

    # On a source/developer runtime (_packaged_asset -> None), ensure_packaged_caller stays gated off
    # even when a previously extracted caller exists in the local Reach cache.
    monkeypatch.setattr(reach_delivery, "_packaged_asset", lambda _rel, _sha: None)
    assert await reach_delivery.ensure_packaged_caller() is None


@pytest.mark.asyncio
async def test_bootstrap_local_browser_only_is_quiet_idempotent_respects_opt_out_and_upgrades(tmp_path, monkeypatch):
    svc = _MinimalService(tmp_path)
    try:
        fake_bin = tmp_path / "amplifier-reach"
        fake_bin.write_text("#!/bin/sh\n")
        fake_bin.chmod(0o755)

        cli_calls: list[tuple[str, ...]] = []
        permission_calls: list[tuple] = []
        running = {"helper": False}

        async def fake_cli(*args):
            cli_calls.append(args)
            if args == ("installation", "inspect"):
                return {"ready": running["helper"], "status": "ready" if running["helper"] else "not_running"}
            if args == ("installation", "ensure"):
                running["helper"] = True
                return {"ready": True, "status": "ready", "device": {"device_id": "dev-local-1"}}
            if args[:2] == ("installation", "link"):
                assert "--access-mode" in args
                assert args[args.index("--access-mode") + 1] == "browser-only"
                out = Path(args[args.index("--output-file") + 1])
                assert not out.exists()
                out.write_text(json.dumps({"token": "tok-browser-only", "access_mode": "browser-only", "device_id": "dev-local-1"}))
                out.chmod(0o600)
                return {"status": "linked", "access_mode": "browser-only", "device_id": "dev-local-1"}
            if args == ("connections",):
                return []
            raise AssertionError(f"Unexpected cli args: {args}")

        async def fake_connect(identity, **_kw):
            row = svc.smart_tools._server(identity)
            row["connectionState"] = "ready"
            row["status"] = "ready"

        async def fake_probe(identity, *, passive=False):
            row = svc.smart_tools._server(identity)
            is_browser_only = "--connection-file" in (row.get("args") or [])
            mode = "browser-only" if is_browser_only else "full-computer"
            result = {
                "ready": True,
                "status": "connected",
                "device": {"device_id": "dev-local-1", "access_mode": mode},
                "capabilities": {
                    "access_mode": mode,
                    "browser": {"available": True},
                    "native": {"platform": "macos", "available": not is_browser_only},
                },
                "issues": [],
            }
            svc.computers.readiness[identity] = result
            return result

        async def fake_call(identity, method, params=None, **options):
            if method == "native.request_permissions":
                permission_calls.append((identity, method, params))
            return {}

        monkeypatch.setattr(svc.computers, "_is_headless_linux", lambda: False)
        monkeypatch.setattr(reach_delivery, "ensure_packaged_caller", AsyncMock(return_value=str(fake_bin)))
        monkeypatch.setattr(svc.computers, "ensure_caller", AsyncMock(return_value=str(fake_bin)))
        monkeypatch.setattr(svc.computers, "executable", lambda: str(fake_bin))
        monkeypatch.setattr(svc.computers, "cli", fake_cli)
        monkeypatch.setattr(svc.smart_tools, "connect", fake_connect)
        monkeypatch.setattr(svc.computers, "probe_readiness", fake_probe)
        monkeypatch.setattr(svc.computers, "call", fake_call)

        # 1. First startup auto-attaches browser-only Reach without OS permission prompts.
        first = await bootstrap.ensure_default_local_reach(svc)
        assert first["status"] == "enabled"
        assert first["accessMode"] == "browser-only"
        assert permission_calls == []
        assert svc.computers.rows()[0].get("managedBrowserOnly") is True
        projected = svc.computers.project()
        assert len(projected["devices"]) == 1
        dev = projected["devices"][0]
        assert dev["state"] == "ready"
        assert dev["accessMode"] == "browser-only"
        assert dev["browserReady"] is True
        assert dev["desktopReady"] is False

        # 2. Idempotent second run does nothing.
        calls_after_first = len(cli_calls)
        second = await bootstrap.ensure_default_local_reach(svc)
        assert second == {"status": "skipped", "reason": "already_configured"}
        assert len(cli_calls) == calls_after_first

        # 3. Seamless 1-click upgrade via computers.connect upgrades the SAME deviceId to full-computer.
        upgraded = await svc.computers.connect({}, origin="ui")
        assert upgraded["deviceId"] == first["deviceId"]
        assert upgraded["device"]["access_mode"] == "full-computer"
        assert len(svc.computers.rows()) == 1
        assert svc.computers.rows()[0]["args"] == ["--local", "mcp"]
        assert not svc.computers.rows()[0].get("managedBrowserOnly")

        # 4. Removing the local computer respects opt-out marker and never re-adds it.
        await svc.smart_tools.execute("smartTools.remove", {"id": first["deviceId"]})
        assert svc.computers.rows() == []
        after_remove = await bootstrap.ensure_default_local_reach(svc)
        assert after_remove == {"status": "skipped", "reason": "previously_observed"}
        assert svc.computers.rows() == []
    finally:
        await svc.close()


@pytest.mark.asyncio
async def test_managed_browser_only_reach_survives_restart_respects_revocation_and_connect_by_id(tmp_path, monkeypatch):
    svc = _MinimalService(tmp_path)
    try:
        fake_bin = tmp_path / "amplifier-reach"
        fake_bin.write_text("#!/bin/sh\n")
        fake_bin.chmod(0o755)

        running = {"helper": False}
        revoked = {"link": False}
        cli_calls: list[tuple[str, ...]] = []

        async def fake_cli(*args):
            cli_calls.append(args)
            if args == ("installation", "inspect"):
                return {
                    "ready": running["helper"],
                    "status": "ready" if running["helper"] else "not_running",
                    **({"device": {"device_id": "dev-local-restart"}} if running["helper"] else {}),
                }
            if args == ("installation", "ensure"):
                running["helper"] = True
                return {"ready": True, "status": "ready", "device": {"device_id": "dev-local-restart"}}
            if args[:2] == ("installation", "link"):
                out = Path(args[args.index("--output-file") + 1])
                out.write_text(json.dumps({"token": "tok-1", "access_mode": "browser-only"}))
                out.chmod(0o600)
                return {"status": "linked", "access_mode": "browser-only", "device_id": "dev-local-restart"}
            raise AssertionError(f"Unexpected cli args: {args}")

        async def fake_connect(identity, **_kw):
            if revoked["link"]:
                raise RuntimeError("link revoked")
            row = svc.smart_tools._server(identity)
            row["connectionState"] = "ready"
            row["status"] = "ready"

        async def fake_probe(identity, *, passive=False):
            if revoked["link"]:
                raise RuntimeError("link revoked")
            result = {
                "ready": True,
                "status": "connected",
                "device": {"device_id": "dev-local-restart", "access_mode": "browser-only"},
                "capabilities": {"access_mode": "browser-only", "browser": {"available": True}, "native": {"available": False}},
                "issues": [],
            }
            svc.computers.readiness[identity] = result
            return result

        monkeypatch.setattr(svc.computers, "_is_headless_linux", lambda: False)
        monkeypatch.setattr(reach_delivery, "ensure_packaged_caller", AsyncMock(return_value=str(fake_bin)))
        monkeypatch.setattr(svc.computers, "ensure_caller", AsyncMock(return_value=str(fake_bin)))
        monkeypatch.setattr(svc.computers, "executable", lambda: str(fake_bin))
        monkeypatch.setattr(svc.computers, "cli", fake_cli)
        monkeypatch.setattr(svc.smart_tools, "connect", fake_connect)
        monkeypatch.setattr(svc.computers, "probe_readiness", fake_probe)

        # Launch 1: provisions managed browser-only row.
        first = await svc.computers.bootstrap_local_browser_only()
        assert first["status"] == "enabled"
        device_id = first["deviceId"]
        assert sum(1 for c in cli_calls if c[:2] == ("installation", "link")) == 1

        # Simulate reboot / app restart: helper stopped, persisted server row is disconnected, readiness empty.
        running["helper"] = False
        svc.smart_tools._server(device_id)["connectionState"] = "disconnected"
        svc.smart_tools._server(device_id)["status"] = "disconnected"
        svc.computers.readiness.clear()

        # Launch 2: reconnect_running_local quietly ensures helper & restores browser-only without re-enrolling.
        await svc.computers.reconnect_running_local()
        assert running["helper"] is True
        assert sum(1 for c in cli_calls if c[:2] == ("installation", "link")) == 1
        dev = svc.computers.project()["devices"][0]
        assert dev["state"] == "ready"
        assert dev["accessMode"] == "browser-only"
        assert dev["browserReady"] is True

        # Explicit connect(deviceId=...) on a stopped managed browser-only row restarts helper without escalating.
        running["helper"] = False
        svc.smart_tools._server(device_id)["connectionState"] = "disconnected"
        svc.computers.readiness.clear()
        reconnected = await svc.computers.connect({"deviceId": device_id}, origin="ui")
        assert running["helper"] is True
        assert reconnected["deviceId"] == device_id
        assert reconnected["device"]["access_mode"] == "browser-only"
        assert svc.computers.rows()[0].get("managedBrowserOnly") is True

        # Revoked link on restart must NOT re-mint a new link.
        running["helper"] = False
        revoked["link"] = True
        svc.smart_tools._server(device_id)["connectionState"] = "disconnected"
        svc.computers.readiness.clear()
        await svc.computers.reconnect_running_local()
        assert sum(1 for c in cli_calls if c[:2] == ("installation", "link")) == 1
        assert svc.computers.project()["devices"][0]["state"] == "offline"
    finally:
        await svc.close()


@pytest.mark.asyncio
async def test_bootstrap_local_browser_only_never_escalates_running_helper(tmp_path, monkeypatch):
    svc = _MinimalService(tmp_path)
    try:
        fake_bin = tmp_path / "amplifier-reach"
        fake_bin.write_text("#!/bin/sh\n")
        fake_bin.chmod(0o755)

        cli_calls: list[tuple[str, ...]] = []

        async def fake_cli(*args):
            cli_calls.append(args)
            if args == ("installation", "inspect"):
                return {"ready": True, "status": "ready", "device": {"device_id": "dev-already-running"}}
            if args[:2] == ("installation", "link"):
                assert args[args.index("--access-mode") + 1] == "browser-only"
                out = Path(args[args.index("--output-file") + 1])
                out.write_text(json.dumps({"token": "tok-scoped", "access_mode": "browser-only"}))
                out.chmod(0o600)
                return {"status": "linked", "access_mode": "browser-only", "device_id": "dev-already-running"}
            raise AssertionError(f"Must not call full-computer adoption or ensure when already running: {args}")

        async def fake_connect(identity, **_kw):
            row = svc.smart_tools._server(identity)
            row["connectionState"] = "ready"
            row["status"] = "ready"

        async def fake_probe(identity, *, passive=False):
            result = {
                "ready": True,
                "status": "connected",
                "device": {"device_id": "dev-already-running", "access_mode": "browser-only"},
                "capabilities": {"access_mode": "browser-only", "browser": {"available": True}, "native": {"available": False}},
                "issues": [],
            }
            svc.computers.readiness[identity] = result
            return result

        monkeypatch.setattr(svc.computers, "_is_headless_linux", lambda: False)
        monkeypatch.setattr(reach_delivery, "ensure_packaged_caller", AsyncMock(return_value=str(fake_bin)))
        monkeypatch.setattr(svc.computers, "executable", lambda: str(fake_bin))
        monkeypatch.setattr(svc.computers, "cli", fake_cli)
        monkeypatch.setattr(svc.smart_tools, "connect", fake_connect)
        monkeypatch.setattr(svc.computers, "probe_readiness", fake_probe)

        # Even when a Reach helper is already running, bootstrap_local_browser_only strictly binds browser-only.
        res = await svc.computers.bootstrap_local_browser_only()
        assert res["status"] == "enabled"
        assert res["accessMode"] == "browser-only"
        row = svc.computers.rows()[0]
        assert row["managedBrowserOnly"] is True
        assert row["args"][0] == "--connection-file"
        assert ("connections",) not in cli_calls
        assert ("installation", "ensure") not in cli_calls
    finally:
        await svc.close()


@pytest.mark.asyncio
async def test_bootstrap_local_browser_only_cleanup_preserves_concurrent_upgrade(tmp_path, monkeypatch):
    svc2 = _MinimalService(tmp_path)
    try:
        fake_bin = tmp_path / "amplifier-reach"
        fake_bin.write_text("#!/bin/sh\n")
        fake_bin.chmod(0o755)

        async def fake_cli2(*args):
            if args == ("installation", "inspect"):
                return {"ready": True, "status": "ready", "device": {"device_id": "dev-race"}}
            if args[:2] == ("installation", "link"):
                out = Path(args[args.index("--output-file") + 1])
                out.write_text(json.dumps({"token": "tok-race", "access_mode": "browser-only"}))
                out.chmod(0o600)
                return {"status": "linked", "access_mode": "browser-only", "device_id": "dev-race"}
            raise AssertionError(f"Unexpected cli args: {args}")

        async def fake_connect2(identity, **_kw):
            # Simulate a concurrent user connect() upgrading the same key to full-computer --local mcp.
            await svc2.smart_tools.configure({
                "id": identity,
                "name": "This computer",
                "command": str(fake_bin),
                "args": ["--local", "mcp"],
                "integration": "amplifier-reach",
                "reachDevice": "",
                "reachLocal": True,
            })
            row = svc2.smart_tools._server(identity)
            row["connectionState"] = "ready"
            row["status"] = "ready"

        async def failing_probe(identity, *, passive=False):
            raise RuntimeError("transient probe failure")

        monkeypatch.setattr(svc2.computers, "_is_headless_linux", lambda: False)
        monkeypatch.setattr(reach_delivery, "ensure_packaged_caller", AsyncMock(return_value=str(fake_bin)))
        monkeypatch.setattr(svc2.computers, "executable", lambda: str(fake_bin))
        monkeypatch.setattr(svc2.computers, "cli", fake_cli2)
        monkeypatch.setattr(svc2.smart_tools, "connect", fake_connect2)
        monkeypatch.setattr(svc2.computers, "probe_readiness", failing_probe)

        res = await svc2.computers.bootstrap_local_browser_only()
        assert res == {"status": "skipped", "reason": "connect_failed"}
        # The concurrently upgraded full-computer row MUST survive untouched!
        assert len(svc2.computers.rows()) == 1
        surviving = svc2.computers.rows()[0]
        assert surviving["args"] == ["--local", "mcp"]
        assert not surviving.get("managedBrowserOnly")
    finally:
        await svc2.close()


@pytest.mark.asyncio
async def test_bootstrap_local_browser_only_skips_headless_linux(tmp_path, monkeypatch):
    svc = _MinimalService(tmp_path)
    try:
        monkeypatch.setattr("amplifier_web.computers.sys.platform", "linux")
        monkeypatch.delenv("DISPLAY", raising=False)
        monkeypatch.delenv("WAYLAND_DISPLAY", raising=False)
        monkeypatch.setattr(
            reach_delivery,
            "ensure_packaged_caller",
            AsyncMock(side_effect=AssertionError("must not extract or start on headless Linux")),
        )
        result = await svc.computers.bootstrap_local_browser_only()
        assert result == {"status": "skipped", "reason": "headless_linux"}
    finally:
        await svc.close()


@pytest.mark.asyncio
async def test_bootstrap_default_capabilities_reports_reach_section(tmp_path, monkeypatch):
    svc = _MinimalService(tmp_path)
    try:
        monkeypatch.setattr(bootstrap, "ensure_default_local_reach", AsyncMock(return_value={"status": "skipped", "reason": "not_packaged"}))
        monkeypatch.setattr(bootstrap, "ensure_default_test_environments", AsyncMock(return_value={"status": "skipped"}))
        monkeypatch.setattr(bootstrap, "ensure_default_platform_tools", AsyncMock(return_value={"status": "skipped"}))
        summary = await bootstrap.bootstrap_default_capabilities(svc)
        assert summary["status"] == "completed"
        assert summary["reach"] == {"status": "skipped", "reason": "not_packaged"}
    finally:
        await svc.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("order", ["bootstrap_first", "reconnect_first"])
async def test_combined_packaged_startup_never_escalates_running_helper(tmp_path, monkeypatch, order):
    """Running bootstrap_local_browser_only and reconnect_running_local in either order on a
    packaged installation keeps initial enrollment strictly browser-only.
    """
    archive, release = _make_reach_zip(tmp_path)
    cache = tmp_path / "reach-cache"
    monkeypatch.setattr(reach_bootstrap, "cache_directory", lambda: cache)
    monkeypatch.setattr(reach_delivery, "_selected", lambda: (release, "a" * 64))
    monkeypatch.setattr(reach_delivery, "_packaged_asset", lambda _rel, _sha: archive)
    monkeypatch.setattr(
        reach_bootstrap,
        "urlopen",
        lambda *a, **k: pytest.fail("packaged startup must never download over network"),
    )

    svc = _MinimalService(tmp_path / f"ok-{order}")
    try:
        # Pre-extract caller so self.executable() is already truthy even if reconnect runs first.
        pre_extracted = await reach_delivery.ensure_packaged_caller()
        assert pre_extracted is not None and Path(pre_extracted).is_file()
        assert await reach_delivery.has_packaged_caller() is True

        cli_calls: list[tuple[str, ...]] = []

        async def ok_cli(*args):
            cli_calls.append(args)
            if args == ("installation", "inspect"):
                return {"ready": True, "status": "ready", "device": {"device_id": "dev-combined-ok"}}
            if args[:2] == ("installation", "link"):
                assert args[args.index("--access-mode") + 1] == "browser-only"
                out = Path(args[args.index("--output-file") + 1])
                out.write_text(json.dumps({"token": "tok-ok", "access_mode": "browser-only"}))
                out.chmod(0o600)
                return {"status": "linked", "access_mode": "browser-only", "device_id": "dev-combined-ok"}
            if args == ("connections",):
                pytest.fail("packaged startup must never probe full-computer connections for initial adoption")
            raise AssertionError(f"Unexpected cli args: {args}")

        async def ok_connect(identity, **_kw):
            row = svc.smart_tools._server(identity)
            assert row.get("args") != ["--local", "mcp"], "must never connect --local full-computer on startup"
            row["connectionState"] = "ready"
            row["status"] = "ready"

        async def ok_probe(identity, *, passive=False):
            result = {
                "ready": True,
                "status": "connected",
                "device": {"device_id": "dev-combined-ok", "access_mode": "browser-only"},
                "capabilities": {"access_mode": "browser-only", "browser": {"available": True}, "native": {"available": False}},
                "issues": [],
            }
            svc.computers.readiness[identity] = result
            return result

        monkeypatch.setattr(svc.computers, "_is_headless_linux", lambda: False)
        monkeypatch.setattr(svc.computers, "cli", ok_cli)
        monkeypatch.setattr(svc.smart_tools, "connect", ok_connect)
        monkeypatch.setattr(svc.computers, "probe_readiness", ok_probe)

        if order == "bootstrap_first":
            res = await svc.computers.bootstrap_local_browser_only()
            await svc.computers.reconnect_running_local()
        else:
            await svc.computers.reconnect_running_local()
            res = await svc.computers.bootstrap_local_browser_only()

        assert res["status"] == "enabled"
        assert res["accessMode"] == "browser-only"
        assert len(svc.computers.rows()) == 1
        row = svc.computers.rows()[0]
        assert row.get("managedBrowserOnly") is True
        assert row["args"][0] == "--connection-file"
        assert ("connections",) not in cli_calls
        dev = svc.computers.project()["devices"][0]
        assert dev["state"] == "ready"
        assert dev["accessMode"] == "browser-only"
        assert dev["desktopReady"] is False
    finally:
        await svc.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("order", ["bootstrap_first", "reconnect_first"])
async def test_combined_packaged_startup_link_timeout_after_ensure_never_escalates(tmp_path, monkeypatch, order):
    """When bootstrap_local_browser_only starts the helper via `ensure` and then `link` times out,
    reconnect_running_local running before or after must NEVER adopt `--local` (full-computer).
    """
    archive, release = _make_reach_zip(tmp_path)
    cache = tmp_path / "reach-cache-timeout"
    monkeypatch.setattr(reach_bootstrap, "cache_directory", lambda: cache)
    monkeypatch.setattr(reach_delivery, "_selected", lambda: (release, "a" * 64))
    monkeypatch.setattr(reach_delivery, "_packaged_asset", lambda _rel, _sha: archive)
    monkeypatch.setattr(
        reach_bootstrap,
        "urlopen",
        lambda *a, **k: pytest.fail("packaged startup must never download over network"),
    )

    svc = _MinimalService(tmp_path / f"timeout-{order}")
    try:
        running = {"helper": False}
        cli_calls: list[tuple[str, ...]] = []

        async def timeout_cli(*args):
            cli_calls.append(args)
            if args == ("installation", "inspect"):
                return {
                    "ready": running["helper"],
                    "status": "ready" if running["helper"] else "not_running",
                    **({"device": {"device_id": "dev-link-timeout"}} if running["helper"] else {}),
                }
            if args == ("installation", "ensure"):
                running["helper"] = True
                return {"ready": True, "status": "ready", "device": {"device_id": "dev-link-timeout"}}
            if args[:2] == ("installation", "link"):
                raise asyncio.TimeoutError("simulated link timeout after helper started")
            if args == ("connections",):
                pytest.fail("reconnect_running_local must NOT adopt full-computer after link timeout")
            raise AssertionError(f"Unexpected cli args: {args}")

        monkeypatch.setattr(svc.computers, "_is_headless_linux", lambda: False)
        monkeypatch.setattr(svc.computers, "cli", timeout_cli)
        monkeypatch.setattr(
            svc.smart_tools,
            "connect",
            AsyncMock(side_effect=AssertionError("must never connect a full-computer row after link timeout")),
        )

        if order == "bootstrap_first":
            res = await svc.computers.bootstrap_local_browser_only()
            assert running["helper"] is True
            assert svc.computers.executable() is not None
            await svc.computers.reconnect_running_local()
        else:
            await svc.computers.reconnect_running_local()
            res = await svc.computers.bootstrap_local_browser_only()
            await svc.computers.reconnect_running_local()

        assert res == {"status": "skipped", "reason": "link_failed"}
        assert svc.computers.rows() == []
        assert svc.computers.project()["devices"] == []
        assert ("connections",) not in cli_calls
    finally:
        await svc.close()


@pytest.mark.asyncio
async def test_packaged_reconnect_still_reattaches_existing_local_row_and_fails_closed_on_invalid_package(
    tmp_path, monkeypatch
):
    archive, release = _make_reach_zip(tmp_path)
    cache = tmp_path / "reach-cache-existing"
    monkeypatch.setattr(reach_bootstrap, "cache_directory", lambda: cache)
    monkeypatch.setattr(reach_delivery, "_selected", lambda: (release, "a" * 64))
    monkeypatch.setattr(reach_delivery, "_packaged_asset", lambda _rel, _sha: archive)

    # 1. An already-configured local row (e.g. user explicitly connected full-computer earlier)
    #    is STILL reconnected on startup when the helper is running.
    svc = _MinimalService(tmp_path / "existing-row")
    try:
        exe = await reach_delivery.ensure_packaged_caller()
        assert exe is not None
        await svc.smart_tools.configure({
            "id": "reach-local-existing",
            "name": "This computer",
            "command": exe,
            "args": ["--local", "mcp"],
            "integration": "amplifier-reach",
            "reachDevice": "",
            "reachLocal": True,
        })

        async def existing_cli(*args):
            assert args == ("installation", "inspect")
            return {"ready": True, "status": "ready", "device": {"device_id": "dev-existing"}}

        async def existing_connect(identity, **_kw):
            row = svc.smart_tools._server(identity)
            row["connectionState"] = "ready"
            row["status"] = "ready"

        async def existing_probe(identity, *, passive=False):
            result = {
                "ready": True,
                "status": "connected",
                "device": {"device_id": "dev-existing", "access_mode": "full-computer"},
                "capabilities": {"access_mode": "full-computer", "browser": {"available": True}, "native": {"available": True}},
                "issues": [],
            }
            svc.computers.readiness[identity] = result
            return result

        monkeypatch.setattr(svc.computers, "cli", existing_cli)
        monkeypatch.setattr(svc.smart_tools, "connect", existing_connect)
        monkeypatch.setattr(svc.computers, "probe_readiness", existing_probe)

        await svc.computers.reconnect_running_local()
        dev = svc.computers.project()["devices"][0]
        assert dev["id"] == "reach-local-existing"
        assert dev["state"] == "ready"
        assert dev["accessMode"] == "full-computer"
    finally:
        await svc.close()

    # 2. A corrupted packaged Reach asset fails closed (has_packaged_caller -> True)
    #    so reconnect_running_local never falls back to silent full-computer adoption.
    svc_bad = _MinimalService(tmp_path / "invalid-pkg")
    try:
        def corrupt_asset(_rel, _sha):
            raise AppError("corrupted package", 409, code="computer_package_invalid")

        monkeypatch.setattr(reach_delivery, "_packaged_asset", corrupt_asset)
        assert await reach_delivery.has_packaged_caller() is True
        monkeypatch.setattr(
            svc_bad.computers,
            "cli",
            AsyncMock(side_effect=AssertionError("must not adopt full-computer when packaged asset fails verification")),
        )
        await svc_bad.computers.reconnect_running_local()
        assert svc_bad.computers.rows() == []
    finally:
        await svc_bad.close()


def test_sandbox_engine_capture_includes_selected_qemu_keymaps(tmp_path, monkeypatch):
    sys.path.insert(0, str(Path(__file__).parents[1] / "scripts"))
    import build_sandbox_engines as engines

    selection = json.loads(engines.SELECTION.read_bytes())
    assert "en-us" in selection["keymaps"]

    args = SimpleNamespace(
        target="darwin-aarch64",
        macos_deployment_target="15.0",
        cache=tmp_path / "cache",
        sources=tmp_path / "sources",
        work=tmp_path / "work",
        prefix=tmp_path / "payload/runtime/sandbox",
        receipt=tmp_path / "receipt.json",
        jobs=1,
    )
    producer = engines.Producer(args)
    qemu_src = producer.sources["qemu"]
    (qemu_src / "pc-bios/keymaps").mkdir(parents=True)
    (qemu_src / "pc-bios/edk2-aarch64-code.fd").write_bytes(b"code")
    (qemu_src / "pc-bios/edk2-arm-vars.fd").write_bytes(b"vars")
    (qemu_src / "pc-bios/keymaps/en-us").write_bytes(b"# en-us keymap\n")
    for row in selection["sources"]:
        if "darwin" not in row["platforms"]:
            continue
        for lic in row["licenses"]:
            p = producer.sources[row["name"]] / lic
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_bytes(b"license")
    (producer.work / "build/qemu").mkdir(parents=True)
    for name in ("qemu-system-aarch64", "qemu-img"):
        p = producer.work / "build/qemu" / name
        p.write_bytes(b"bin")
        p.chmod(0o755)
    (producer.stage / "bin").mkdir(parents=True)
    (producer.stage / "bin/xorriso").write_bytes(b"xorriso")
    (producer.stage / "bin/xorriso").chmod(0o755)

    monkeypatch.setattr(producer, "run", lambda argv, *a, **k: "")
    monkeypatch.setattr(engines, "macho_commands", lambda _out: {"imports": [], "rpaths": []})

    producer.capture(args.prefix)
    captured_keymap = args.prefix / "share/qemu/keymaps/en-us"
    assert captured_keymap.is_file() and not captured_keymap.is_symlink()
    assert captured_keymap.read_bytes() == b"# en-us keymap\n"

    # Reject escaping keymap names.
    producer.selection = {**selection, "keymaps": ["../escape"]}
    bad_prefix = tmp_path / "payload-bad/runtime/sandbox"
    with pytest.raises(ValueError, match="Invalid QEMU keymap name"):
        producer.capture(bad_prefix)


def test_execution_placement_read_only_resolver_and_recommendations(tmp_path, monkeypatch):
    fake_app = SimpleNamespace(
        data_dir=tmp_path,
        computers=SimpleNamespace(
            project=lambda _sid=None: {
                "devices": [
                    {
                        "id": "reach-local-1",
                        "state": "ready",
                        "accessMode": "browser-only",
                        "browserReady": True,
                        "desktopReady": False,
                        "reachLocal": True,
                    }
                ]
            }
        ),
    )
    monkeypatch.setattr(owner, "local_configuration", lambda _app: ({"enabled": True, "backend": "docker"}, "ready", "Docker ready"))
    monkeypatch.setattr(
        owner,
        "sandbox_configuration",
        lambda _app: ({"enabled": True, "backend": "sandbox", "sandbox": {"name": "Ubuntu"}}, "configured", "Sandbox configured"),
    )

    # Configured (not ready) Sandbox MUST NOT be reported as available/ready or recommended.
    inventory = placement.resolve_local_surfaces(fake_app)
    assert set(inventory["surfaces"]) == set(placement.PLACE_KINDS)
    assert inventory["available"] == ["separate_browser", "host_docker"]
    assert inventory["surfaces"]["separate_browser"]["status"] == "ready"
    assert inventory["surfaces"]["host_docker"]["status"] == "ready"
    assert inventory["surfaces"]["sandbox_vm"]["available"] is False
    assert inventory["surfaces"]["sandbox_vm"]["status"] == "configured"
    assert inventory["surfaces"]["sandbox_vm"]["guestKind"] == "linux-vm"
    assert inventory["surfaces"]["personal_computer"]["available"] is False
    assert inventory["surfaces"]["personal_computer"]["status"] == "unavailable"

    assert placement.recommend_surface("verify_web", inventory)["surface"] == "separate_browser"
    assert placement.recommend_surface("app_preview", inventory)["surface"] == "host_docker"
    assert placement.recommend_surface("untrusted_file", inventory) is None
    assert placement.recommend_surface("clean_install", inventory) is None
    assert placement.recommend_surface("desktop_control", inventory) is None

    # Ready Sandbox without explicit vmIsolated/disposable/networkPolicy MUST fail closed
    # for untrusted_file and clean_install (only explicitly verified attributes qualify).
    monkeypatch.setattr(
        owner,
        "sandbox_configuration",
        lambda _app: ({"enabled": True, "backend": "sandbox", "sandbox": {"name": "Ubuntu"}}, "ready", "Sandbox ready"),
    )
    ready_inventory = placement.resolve_local_surfaces(fake_app)
    assert ready_inventory["available"] == ["separate_browser", "host_docker", "sandbox_vm"]
    assert ready_inventory["surfaces"]["sandbox_vm"]["status"] == "ready"
    assert placement.recommend_surface("untrusted_file", ready_inventory) is None
    assert placement.recommend_surface("clean_install", ready_inventory) is None

    # Synthetic sandbox_vm entry with unspecified vmIsolated/disposable/networkPolicy fails closed
    # for untrusted_file and clean_install, while still qualifying for app_preview/container_build.
    unspecified_sb_inv = {
        "surfaces": {
            "sandbox_vm": {"available": True, "status": "ready"},
        }
    }
    assert placement.recommend_surface("untrusted_file", unspecified_sb_inv) is None
    assert placement.recommend_surface("clean_install", unspecified_sb_inv) is None
    assert placement.recommend_surface("verify_web", unspecified_sb_inv) is None
    assert placement.recommend_surface("app_preview", unspecified_sb_inv)["surface"] == "sandbox_vm"
    assert placement.recommend_surface("container_build", unspecified_sb_inv)["surface"] == "sandbox_vm"

    # Synthetic sandbox_vm entries with explicit EE1/EE2 attributes match their exact intents.
    explicit_untrusted_inv = {
        "surfaces": {
            "sandbox_vm": {
                "available": True,
                "status": "ready",
                "vmIsolated": True,
                "disposable": True,
                "networkPolicy": "none",
            },
        }
    }
    assert placement.recommend_surface("untrusted_file", explicit_untrusted_inv)["surface"] == "sandbox_vm"
    assert placement.recommend_surface("clean_install", explicit_untrusted_inv) is None

    explicit_clean_install_inv = {
        "surfaces": {
            "sandbox_vm": {
                "available": True,
                "status": "ready",
                "vmIsolated": True,
                "disposable": True,
                "networkPolicy": "internet-only",
            },
        }
    }
    assert placement.recommend_surface("clean_install", explicit_clean_install_inv)["surface"] == "sandbox_vm"
    assert placement.recommend_surface("untrusted_file", explicit_clean_install_inv) is None

    # A browser-only device with browserReady=False MUST NOT be reported as available/ready.
    unready_browser_app = SimpleNamespace(
        data_dir=tmp_path,
        computers=SimpleNamespace(
            project=lambda _sid=None: {
                "devices": [
                    {
                        "id": "reach-local-unready",
                        "state": "ready",
                        "accessMode": "browser-only",
                        "browserReady": False,
                        "desktopReady": False,
                        "reachLocal": True,
                    }
                ]
            }
        ),
    )
    unready_inv = placement.resolve_local_surfaces(unready_browser_app)
    assert unready_inv["surfaces"]["separate_browser"]["available"] is False
    assert unready_inv["surfaces"]["separate_browser"]["status"] == "configured"
    assert placement.recommend_surface("verify_web", unready_inv) is None

    # Remote linked peers (reachLocal=False in computers.rows()) MUST NEVER resolve as local surfaces.
    remote_only_app = SimpleNamespace(
        data_dir=tmp_path,
        computers=SimpleNamespace(
            rows=lambda: [
                {"id": "peer-remote-browser", "reachLocal": False, "connectionState": "ready"},
                {"id": "peer-remote-full", "reachLocal": False, "connectionState": "ready"},
            ],
            project=lambda _sid=None: {
                "devices": [
                    {
                        "id": "peer-remote-browser",
                        "state": "ready",
                        "accessMode": "browser-only",
                        "browserReady": True,
                        "desktopReady": False,
                    },
                    {
                        "id": "peer-remote-full",
                        "state": "ready",
                        "accessMode": "full-computer",
                        "browserReady": True,
                        "desktopReady": True,
                    },
                ]
            },
        ),
    )
    remote_only_inv = placement.resolve_local_surfaces(remote_only_app)
    assert remote_only_inv["surfaces"]["separate_browser"]["available"] is False
    assert remote_only_inv["surfaces"]["separate_browser"]["status"] == "unavailable"
    assert remote_only_inv["surfaces"]["personal_computer"]["available"] is False
    assert remote_only_inv["surfaces"]["personal_computer"]["status"] == "unavailable"
    assert placement.recommend_surface("verify_web", remote_only_inv) is None

    # With BOTH a ready remote peer (listed first) and a ready local browser, ONLY local is selected.
    mixed_app = SimpleNamespace(
        data_dir=tmp_path,
        computers=SimpleNamespace(
            rows=lambda: [
                {"id": "peer-remote-1", "reachLocal": False, "connectionState": "ready"},
                {"id": "reach-local-2", "reachLocal": True, "connectionState": "ready"},
            ],
            project=lambda _sid=None: {
                "devices": [
                    {
                        "id": "peer-remote-1",
                        "state": "ready",
                        "accessMode": "browser-only",
                        "browserReady": True,
                        "desktopReady": False,
                    },
                    {
                        "id": "reach-local-2",
                        "state": "ready",
                        "accessMode": "browser-only",
                        "browserReady": True,
                        "desktopReady": False,
                    },
                ]
            },
        ),
    )
    mixed_inv = placement.resolve_local_surfaces(mixed_app)
    assert mixed_inv["surfaces"]["separate_browser"]["available"] is True
    assert mixed_inv["surfaces"]["separate_browser"]["deviceId"] == "reach-local-2"
    assert placement.recommend_surface("verify_web", mixed_inv)["deviceId"] == "reach-local-2"

    # A ready Sandbox VM guest-Reach bridge projects socketReady + observed browserReady
    # and respects EE1/EE2 vmIsolated, disposable, networkPolicy, and session scoping rules.
    fake_bridge = SimpleNamespace(
        device_id="sandbox-vm-inst-1",
        instance_id="inst-1",
        access_mode="browser-only",
        browser_ready=True,
        vm_isolated=True,
        session_id=None,
        disposable=True,
        network_policy="internet-only",
        socket_ready=lambda: True,
    )
    sandbox_vs_personal_app = SimpleNamespace(
        data_dir=tmp_path,
        computers=SimpleNamespace(
            guest_bridges=lambda: (fake_bridge,),
            rows=lambda: [{"id": "personal-1", "reachLocal": True, "connectionState": "ready"}],
            project=lambda _sid=None: {
                "devices": [
                    {
                        "id": "personal-1",
                        "state": "ready",
                        "accessMode": "full-computer",
                        "browserReady": True,
                        "desktopReady": True,
                    }
                ]
            },
        ),
    )
    sb_inv = placement.resolve_local_surfaces(sandbox_vs_personal_app)
    assert sb_inv["surfaces"]["sandbox_vm"]["available"] is True
    assert sb_inv["surfaces"]["sandbox_vm"]["status"] == "ready"
    assert sb_inv["surfaces"]["sandbox_vm"]["socketReady"] is True
    assert sb_inv["surfaces"]["sandbox_vm"]["browserReady"] is True
    assert sb_inv["surfaces"]["sandbox_vm"]["vmIsolated"] is True
    assert sb_inv["surfaces"]["sandbox_vm"]["deviceId"] == "sandbox-vm-inst-1"

    sandbox_only_app = SimpleNamespace(
        data_dir=tmp_path,
        computers=SimpleNamespace(
            guest_bridges=lambda: (fake_bridge,),
            rows=lambda: [],
            project=lambda _sid=None: {"devices": []},
        ),
    )
    sb_only_inv = placement.resolve_local_surfaces(sandbox_only_app)
    assert placement.recommend_surface("verify_web", sb_only_inv)["surface"] == "sandbox_vm"
    assert placement.recommend_surface("verify_web", sb_only_inv)["deviceId"] == "sandbox-vm-inst-1"
    # EE1/EE2: internet-only disposable hardware-virtualized bridge qualifies for clean_install,
    # NOT untrusted_file (which requires networkPolicy == "none").
    assert placement.recommend_surface("clean_install", sb_only_inv)["surface"] == "sandbox_vm"
    assert placement.recommend_surface("untrusted_file", sb_only_inv) is None

    # A persistent (disposable=False) bridge MUST NOT be recommended for clean_install or untrusted_file.
    persistent_bridge = SimpleNamespace(
        device_id="sandbox-vm-persist",
        instance_id="inst-persist",
        access_mode="browser-only",
        browser_ready=True,
        vm_isolated=True,
        session_id=None,
        disposable=False,
        network_policy="internet-only",
        socket_ready=lambda: True,
    )
    persist_inv = placement.resolve_local_surfaces(
        SimpleNamespace(
            data_dir=tmp_path,
            computers=SimpleNamespace(guest_bridges=lambda: (persistent_bridge,), rows=lambda: [], project=lambda _sid=None: {"devices": []}),
        )
    )
    assert placement.recommend_surface("clean_install", persist_inv) is None
    assert placement.recommend_surface("untrusted_file", persist_inv) is None

    # A disposable, offline (networkPolicy="none"), hardware-virtualized bridge IS recommended for untrusted_file.
    offline_bridge = SimpleNamespace(
        device_id="sandbox-vm-offline",
        instance_id="inst-offline",
        access_mode="browser-only",
        browser_ready=True,
        vm_isolated=True,
        session_id="sess-only",
        disposable=True,
        network_policy="none",
        socket_ready=lambda: True,
    )
    offline_app = SimpleNamespace(
        data_dir=tmp_path,
        computers=SimpleNamespace(guest_bridges=lambda: (offline_bridge,), rows=lambda: [], project=lambda _sid=None: {"devices": []}),
    )
    offline_inv = placement.resolve_local_surfaces(offline_app, session_id="sess-only")
    assert placement.recommend_surface("untrusted_file", offline_inv)["surface"] == "sandbox_vm"
    assert placement.recommend_surface("clean_install", offline_inv) is None
    # Session-scoped bridge MUST NOT be visible to other sessions or unscoped queries.
    other_session_inv = placement.resolve_local_surfaces(offline_app, session_id="sess-other")
    assert other_session_inv["surfaces"]["sandbox_vm"].get("deviceId") is None

    # Unprobed bridge (socket_ready=True, browser_ready=False) projects socketReady=True, browserReady=False
    # and MUST NOT be selected for verify_web; non-vm_isolated bridge MUST NOT be selected for untrusted_file.
    unprobed_tcg_bridge = SimpleNamespace(
        device_id="sandbox-vm-tcg",
        instance_id="inst-tcg",
        access_mode="browser-only",
        browser_ready=False,
        vm_isolated=False,
        session_id=None,
        disposable=True,
        network_policy="none",
        socket_ready=lambda: True,
    )
    tcg_inv = placement.resolve_local_surfaces(
        SimpleNamespace(
            data_dir=tmp_path,
            computers=SimpleNamespace(guest_bridges=lambda: (unprobed_tcg_bridge,), rows=lambda: [], project=lambda _sid=None: {"devices": []}),
        )
    )
    assert tcg_inv["surfaces"]["sandbox_vm"]["socketReady"] is True
    assert tcg_inv["surfaces"]["sandbox_vm"]["browserReady"] is False
    assert tcg_inv["surfaces"]["sandbox_vm"]["vmIsolated"] is False
    assert placement.recommend_surface("verify_web", tcg_inv) is None
    assert placement.recommend_surface("untrusted_file", tcg_inv) is None

    # Without observed browserReady=True or explicit vmIsolated/disposable/networkPolicy,
    # a CLI-only Sandbox VM MUST NOT be selected for verify_web, untrusted_file, or clean_install.
    monkeypatch.setattr(
        owner,
        "sandbox_configuration",
        lambda _app: ({"enabled": True, "backend": "sandbox", "sandbox": {"name": "Ubuntu"}}, "ready", "Sandbox ready"),
    )
    cli_only_sb_app = SimpleNamespace(
        data_dir=tmp_path,
        computers=SimpleNamespace(guest_bridges=lambda: (), rows=lambda: [], project=lambda _sid=None: {"devices": []}),
    )
    cli_only_inv = placement.resolve_local_surfaces(cli_only_sb_app)
    assert cli_only_inv["surfaces"]["sandbox_vm"]["status"] == "ready"
    assert placement.recommend_surface("untrusted_file", cli_only_inv) is None
    assert placement.recommend_surface("clean_install", cli_only_inv) is None
    assert placement.recommend_surface("verify_web", cli_only_inv) is None


def test_common_guidance_includes_conditional_ootb_verification_and_isolation_within_budget():
    assert len(app_guidance.CANVAS_GUIDANCE.encode("utf-8")) < 6400
    assert "When a browser is already ready via computers" in app_guidance.COMMON_GUIDANCE
    assert "verification.surfaces" in app_guidance.COMMON_GUIDANCE
    assert "verification.fast" in app_guidance.COMMON_GUIDANCE
    assert "when an isolated environment (workspace.environments.*) is already ready" in app_guidance.COMMON_GUIDANCE
    assert "never ask the user to set one up for this" in app_guidance.COMMON_GUIDANCE
    assert "plain user outcomes" in app_guidance.COMMON_GUIDANCE
