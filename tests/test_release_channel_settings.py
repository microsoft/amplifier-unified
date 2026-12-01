import json
import sqlite3
from types import SimpleNamespace

import pytest

from amplifier_web import release_channel_settings as settings
from amplifier_web import consumer_setup_operations as operations, consumer_installation as installation
from test_consumer_setup_operations import selected  # noqa: F401
from test_consumer_installation import delivery  # noqa: F401


def test_installer_reads_only_settings_overlay(tmp_path):
    from amplifier_web import state_records
    with sqlite3.connect(tmp_path / "app.sqlite3") as db:
        db.execute("CREATE TABLE state(id INTEGER PRIMARY KEY,value TEXT)")
        db.execute("INSERT INTO state VALUES(1,?)", (json.dumps({"settings": {"updates": {"channel": "preview"}}}),))
        state_records.initialize(db)
        db.execute(state_records.UPSERT, ("global", "settings", json.dumps({"present": True, "value": {"updates": {"channel": "experimental"}}})))
        # Invalid unadmitted conversation data must not be read by this operation.
        db.execute(state_records.UPSERT, ("session", "untouched", "not-json"))
    assert settings.read_saved(tmp_path) == "experimental"


async def test_setup_choice_is_durable_then_consumed_once(selected, monkeypatch):
    root, request, _ = selected
    prepared = await operations.prepare({**request, "releaseChannel": "preview"})
    before = installation._read(root / operations.RECORD)
    assert before["releaseChannel"] == "preview"
    await operations.activate(prepared["operation"])
    assert settings.read_saved(root / "app") == "preview"  # Retained before first start.
    import amplifier_web
    monkeypatch.setattr(amplifier_web, "__version__", request["version"])
    service = SimpleNamespace(data_dir=root / "app", state={"settings": {"updates": {}}})
    settings.apply_setup(service)
    assert service.state["settings"]["updates"]["channel"] == "preview"
    service.state["settings"]["updates"]["channel"] = "experimental"
    settings.apply_setup(service)
    assert service.state["settings"]["updates"]["channel"] == "experimental"


async def test_invalid_setup_channel_has_no_effect(selected):
    root, request, _ = selected
    with pytest.raises(ValueError, match="Choose Recommended"):
        await operations.prepare({**request, "releaseChannel": "latest"})
    assert not root.exists()
