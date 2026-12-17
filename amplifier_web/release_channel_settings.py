"""Channel preference in the existing settings and setup operation owners."""
from __future__ import annotations

from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3

from .release_channels import DEFAULT, channel


def read_saved(home):
    """Read setup's saved choice without requiring its old program to be healthy.

    Private installation and operation identities remain authoritative. This
    lookup never executes or qualifies the program being repaired.
    """
    path = Path(home) / "app.sqlite3"
    settings = _saved_settings(path) if path.exists() else {}
    options = settings.get("updates", {})
    setup = _setup_choice(home, repair=True)
    if setup is not None and options.get("channelSetupOperation") != setup["operation"]:
        return channel(setup["channel"])
    saved = options.get("channel")
    return channel(saved) if saved is not None else None


def _saved_settings(path):
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
        from .storage_layout import check_storage_layout
        check_storage_layout(db)
        row = None
        if db.execute("SELECT 1 FROM sqlite_master WHERE name='state_records'").fetchone():
            row = db.execute("SELECT value FROM state_records WHERE kind='global' AND id='settings'").fetchone()
        if row is not None:
            value = json.loads(row[0])
            settings = value.get("value", {}) if value.get("present") else {}
        else:
            row = db.execute("SELECT value FROM state WHERE id=1").fetchone()
            settings = json.loads(row[0]).get("settings", {}) if row else {}
    return settings


def apply_setup(service):
    """Consume a setup choice once at ordinary startup, in the normal save.

    Setup records the choice before its first effect. It never edits a running
    host's database. Once applied, later Settings changes keep precedence.
    """
    from . import __version__
    setup = _setup_choice(service.data_dir)
    if setup is not None and setup["version"] == __version__:
        options = service.state["settings"].setdefault("updates", {})
        if options.get("channelSetupOperation") != setup["operation"]:
            options.update(channel=channel(setup["channel"]), channelSetupOperation=setup["operation"])


def _setup_choice(home, *, repair=False):
    from . import consumer_installation as installation
    from . import consumer_setup_operations as operations
    home = Path(home)
    if os.name == "nt":
        from .consumer_online_windows import setup_channel
        return setup_channel(home)
    if not (home / installation.BINDING).exists():
        return
    record = installation.record(home, repair=repair)
    operation_path = Path(record["root"]) / operations.RECORD
    if not operation_path.exists():
        return
    operation = operations.read(operation_path)
    chosen = operation.get("releaseChannel")
    if chosen is None or operation.get("phase") not in {"activating", "starting", "installed", "ready"}:
        return
    if (operation.get("home") != str(home) or operation.get("root") != record["root"]
            or operation.get("version") != record["version"] or operation.get("revision") != record["revision"]):
        return
    return {"channel": channel(chosen), "operation": operation["id"],
            "version": record["version"], "revision": record["revision"]}


def selected(service):
    return channel(service.state.get("settings", {}).get("updates", {}).get("channel", DEFAULT))
