"""Staged optional tools preserve crash boundaries and launcher idle checks."""
import shutil
import sqlite3
import time
from unittest.mock import AsyncMock

import pytest

from amplifier_web.service import AppService
from amplifier_web.smart_tools import SmartToolsManager
from amplifier_web.updates import UpdateManager
from amplifier_web.windows_launcher_follow import _idle as launcher_idle
from test_updates import Runtime, app, repo  # noqa: F401


@pytest.fixture
def staged_update(app):
    app.smart_tools = SmartToolsManager(app)
    tool = {"previous": "old", "target": "new", "component": "digital-twin", "revision": "b" * 40}
    app.state["updates"].update(phase="installed", pendingSmartTools=[tool],
        lastCheck=time.time(), sequence={"stage": "complete", "install": False})
    return app.update_manager


async def test_included_check_preserves_ordinary_tool_switch_crash_boundary(staged_update, tmp_path, monkeypatch):
    manager = staged_update
    app = manager.service
    monkeypatch.setattr(manager, "inventory_sources", AsyncMock(return_value=[]))
    await manager.check(tier="included", fresh=True, automatic=True)

    # Restart from the durable state at the moment the external switch begins.
    # The live manager can finish independently after we capture this snapshot.
    crash_home = tmp_path / "interrupted-switch"
    async def capture(previous, target):
        assert (previous, target) == ("old", "new")
        shutil.copytree(manager.directory, crash_home / "updates")
        shutil.copytree(app.data_dir / "artifacts", crash_home / "artifacts")
        db_path = app.data_dir / "app.sqlite3"
        with sqlite3.connect(db_path.as_uri() + "?mode=ro", uri=True) as source:
            with sqlite3.connect(crash_home / "app.sqlite3") as destination:
                source.backup(destination)

    monkeypatch.setattr(app.smart_tools, "activate_update", capture)
    await manager.activateSmartTools()
    restored = AppService(crash_home, Runtime(), workspace=tmp_path)
    try:
        restored.update_manager = UpdateManager(restored)
        restored.smart_tools = SmartToolsManager(restored)
        retry = AsyncMock(return_value={})
        monkeypatch.setattr(restored.smart_tools, "activate_update", retry)
        await restored.update_manager.tick()
        retry.assert_not_awaited()
        assert restored.state["updates"]["pendingSmartTools"][0]["target"] == "new"
    finally:
        await restored.close()


async def test_cold_windows_launcher_still_waits_for_targeted_tool(staged_update):
    assert not staged_update.app_busy()
    assert not launcher_idle(staged_update)
