"""Explicit Update pauses only the unchanged idle host, without replaying Stop."""
import json
import os
import sqlite3
import sys

import pytest

from amplifier_web import consumer_adoption as adoption, consumer_installation as setup
from amplifier_web import deployment_service as services, generation_leases
from test_consumer_adoption import legacy, prepare, delivery, change_stop


pytestmark = pytest.mark.skipif(os.name == "nt", reason="POSIX service adoption")


def generated(legacy, monkeypatch, *, mixed=True):
    monkeypatch.setattr(sys, "platform", "linux")
    original = (services.MARKER + "\n[Service]\n" + ("KillMode=mixed\n" if mixed else "")
                + f"ExecStart=/old/amplifier-unified --no-open --data-dir {legacy['home']} "
                + f"--workspace {legacy['workspace']} serve\n").encode()
    legacy["service"].write_bytes(original)
    legacy["original"] = original
    legacy["state"]["phase"] = "running"


def update_session(legacy, **changes):
    with sqlite3.connect(legacy["home"] / "app.sqlite3") as db:
        row = json.loads(db.execute("select value from state_records where kind='session'").fetchone()[0])
        row.update(changes)
        db.execute("update state_records set value=? where kind='session'", (json.dumps(row),))


@pytest.mark.parametrize("mixed", [True, False])
async def test_pause_uses_normal_stop_and_preserves_exact_recovery_proof(legacy, delivery, monkeypatch, mixed):
    generated(legacy, monkeypatch, mixed=mixed)
    await prepare(legacy, delivery)
    calls = []
    def manager(*args, **kwargs):
        assert setup._read(legacy["root"] / setup.RECORD)["adoption"]["phase"] == "stop-requested"
        calls.append(args)
        if args[0] == "stop":
            legacy["state"]["phase"] = "stopped"
    monkeypatch.setattr(services, "_systemctl", manager)
    result = await adoption.pause_existing(legacy["root"])
    assert result["stopped"] and result["stopRequested"]
    assert calls == [("daemon-reload",), ("stop", services.UNIT_NAME)]
    value = setup._read(legacy["root"] / setup.RECORD)
    adoption.validate_identity(legacy["root"], value)
    assert value["adoption"]["phase"] == "prepared"
    backup = legacy["root"] / "adoption-backup"
    assert (backup / "service").read_bytes() == legacy["service"].read_bytes()
    if not mixed:
        assert (backup / "service-before-stop").read_bytes() == legacy["original"]
    await adoption.activate_existing(legacy["root"], startup=False)
    assert legacy["state"]["installs"] == 1
    assert legacy["state"]["phase"] == "stopped"


async def test_live_idle_worker_can_prepare_but_must_end_before_binding(legacy, delivery, monkeypatch):
    generated(legacy, monkeypatch)
    lease = generation_leases.acquire(legacy["home"], "idle-worker", os.getpid())
    await prepare(legacy, delivery)
    assert lease.exists()
    locations = {key: legacy[key] for key in ("home", "shared", "ownership", "workspace")}
    with pytest.raises(ValueError, match="workers"):
        adoption._snapshot(legacy["home"], locations=locations)
    def manager(*args, **kwargs):
        if args[0] == "stop":
            lease.unlink()
            legacy["state"]["phase"] = "stopped"
    monkeypatch.setattr(services, "_systemctl", manager)
    assert (await adoption.pause_existing(legacy["root"]))["stopped"]
    assert not lease.exists()


@pytest.mark.parametrize("change", ["work", "stop", "model", "settings", "service", "bootstrap", "pointer", "binding", "custom-stop", "database"])
async def test_changed_or_active_host_is_refused_before_any_service_effect(legacy, delivery, monkeypatch, change):
    generated(legacy, monkeypatch)
    if change == "custom-stop":
        with legacy["service"].open("ab") as stream:
            stream.write(b"ExecStop=/custom/stop\n")
    await prepare(legacy, delivery)
    if change == "work":
        update_session(legacy, status="working")
    elif change == "stop":
        change_stop(legacy)
    elif change == "model":
        update_session(legacy, nextMessageRevision=2, nextMessage={"model": "new-selection"})
    elif change == "settings":
        (legacy["shared"] / "keys.env").write_text("NEW_SETTING=changed\n")
    elif change == "service":
        legacy["service"].write_bytes(legacy["original"] + b"RestartSec=99\n")
    elif change == "bootstrap":
        next(legacy["bootstrap"].glob("lib/*/site-packages/*.dist-info/METADATA")).write_text("Changed\n")
    elif change == "pointer":
        (legacy["home"] / "updates/application-active.json").write_text("{}")
    elif change == "binding":
        setup._write(legacy["home"] / setup.BINDING, {"root": "/other"})
    elif change == "database":
        with sqlite3.connect(legacy["home"] / "app.sqlite3") as db:
            db.execute("drop table state_records")
    calls = []
    monkeypatch.setattr(services, "_systemctl", lambda *a, **k: calls.append(a))
    with pytest.raises(adoption.PauseRefused):
        await adoption.pause_existing(legacy["root"])
    assert calls == [] and legacy["state"]["phase"] == "running"
    assert setup._read(legacy["root"] / setup.RECORD)["adoption"]["phase"] == "prepared"


@pytest.mark.parametrize("outcome", ["raised", "still-running", "new-stop", "detached-worker", "registration-changed"])
async def test_unknown_or_changed_stop_result_is_durable_and_never_repeated(legacy, delivery, monkeypatch, outcome):
    generated(legacy, monkeypatch)
    await prepare(legacy, delivery)
    calls = []
    def manager(*args, **kwargs):
        calls.append(args)
        if args[0] != "stop":
            return
        if outcome == "raised":
            raise RuntimeError("service response lost")
        if outcome != "still-running":
            legacy["state"]["phase"] = "stopped"
        if outcome == "new-stop":
            change_stop(legacy)
        elif outcome == "detached-worker":
            generation_leases.acquire(legacy["home"], "detached", os.getpid())
        elif outcome == "registration-changed":
            legacy["service"].write_bytes(legacy["original"] + b"RestartSec=9\n")
    monkeypatch.setattr(services, "_systemctl", manager)
    with pytest.raises((ValueError, RuntimeError)) as error:
        await adoption.pause_existing(legacy["root"])
    assert not isinstance(error.value, adoption.PauseRefused)
    assert setup._read(legacy["root"] / setup.RECORD)["adoption"]["phase"] == "stop-unknown"
    with pytest.raises(RuntimeError, match="already requested"):
        await adoption.pause_existing(legacy["root"])
    assert calls.count(("stop", services.UNIT_NAME)) == 1
    assert not (legacy["home"] / setup.BINDING).exists()


async def test_already_stopped_host_never_issues_stop(legacy, delivery, monkeypatch):
    await prepare(legacy, delivery)
    monkeypatch.setattr(services, "command", lambda *a, **k: pytest.fail("already stopped"))
    assert (await adoption.pause_existing(legacy["root"]))["stopRequested"] is False


async def test_preparation_still_rejects_active_work_with_idle_lease_allowance(legacy, delivery):
    generation_leases.acquire(legacy["home"], "worker", os.getpid())
    update_session(legacy, status="working")
    with pytest.raises(ValueError, match="work"):
        await prepare(legacy, delivery)
    assert not legacy["root"].exists()


async def test_malformed_idle_lease_is_not_ignored(legacy, delivery):
    lease = generation_leases.acquire(legacy["home"], "worker", os.getpid())
    lease.write_text('{"schema":2,"pid":1}')
    with pytest.raises(ValueError, match="Unrecognized worker lease"):
        await prepare(legacy, delivery)
