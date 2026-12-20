"""Focused regression tests for pre-stop packaged Windows launcher refresh."""
from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from amplifier_web import (
    application_generations as generations,
    consumer_bundles,
    consumer_updates as updates,
    windows_consumer_payload as native,
    windows_consumer_upgrade as upgrade,
    windows_launcher_follow as follow_mod,
    windows_launcher_refresh as refresh,
)
from tests.test_windows_packaged_host import installed  # noqa: F401  (pytest fixture)


def _request_for(t, *, hold=None):
    target = generations.active(t.home)
    return {
        "schema": 1,
        "id": "a" * 32,
        "registration": t.service.registration,
        "launcher": generations.bootstrap_identity(t.service.launcher),
        "target": {k: target[k] for k in ("generation", "revision", "version")},
        "status": "open",
        "result": None,
        "hold": hold,
        "repair": False,
        "at": 1.0,
    }


def _attach_run_controls(t):
    run_id = {
        "schema": 1,
        "registration": t.service.registration,
        "run": "r" * 32,
        "pid": 4242,
        "created": 123456,
        "image": str(t.root / "host/python/pythonw.exe"),
    }
    t.service.run = lambda: run_id if t.service.up else None

    def stop_exact(expected):
        assert expected == run_id
        t.service.stop()

    t.service.stop_exact = stop_exact
    return run_id


@pytest.mark.asyncio
async def test_automatic_packaged_refresh_stages_and_qualifies_before_ready_hold_and_stop(installed, monkeypatch):
    t = installed
    run_id = _attach_run_controls(t)
    req = _request_for(t, hold=None)
    refresh.write_json(t.home, refresh.REQUEST, req)

    timeline = []
    real_stage = consumer_bundles.stage_bundle
    real_qualify = updates.qualify_runtime
    real_verify = generations.verify_candidate
    real_record = refresh._automatic_record
    verify_after_ready = []
    saw_ready = False

    def traced_stage(*args, **kwargs):
        assert t.service.up is True
        timeline.append(("stage", t.service.up, (refresh.read_json(t.home, refresh.RECORD) or {}).get("state")))
        return real_stage(*args, **kwargs)

    async def traced_qualify(*args, **kwargs):
        assert t.service.up is True
        timeline.append(("qualify", t.service.up, (refresh.read_json(t.home, refresh.RECORD) or {}).get("state")))
        return await real_qualify(*args, **kwargs)

    def traced_verify(target):
        if saw_ready:
            verify_after_ready.append(target)
        return real_verify(target)

    def traced_record(home, request, **changes):
        nonlocal saw_ready
        rec = real_record(home, request, **changes)
        state = changes.get("state")
        if state in {"preparing", "ready", "stopped", "settled"}:
            timeline.append((f"record:{state}", t.service.up, changes.get("prepared")))
        if state == "ready":
            saw_ready = True
            # Host grants hold only after seeing state="ready" with prepared=True.
            assert changes.get("prepared") is True
            timeline.append(("grant_hold", t.service.up, True))
            refresh.write_json(home, refresh.REQUEST, {**request, "hold": run_id})
        return rec

    orig_stop = t.service.stop
    orig_start = t.service.start

    def traced_stop():
        timeline.append(("stop", t.service.up, None))
        orig_stop()

    def traced_start():
        timeline.append(("start", t.service.up, None))
        orig_start()

    monkeypatch.setattr(consumer_bundles, "stage_bundle", traced_stage)
    monkeypatch.setattr(updates, "qualify_runtime", traced_qualify)
    monkeypatch.setattr(generations, "verify_candidate", traced_verify)
    monkeypatch.setattr(refresh, "_automatic_record", traced_record)
    t.service.stop = traced_stop
    t.service.start = traced_start

    result = await refresh.automatic(t.home, req["id"], service=t.service, process=t.process, hold_wait=5.0, poll=0.01)
    assert result["state"] == "settled" and result["result"] == "refreshed"
    assert result.get("prepared") is False
    assert "stopToStartSeconds" in result and "stopToReadySeconds" in result
    assert verify_after_ready == [], "full verify_candidate must not run after ready/hold"

    names = [entry[0] for entry in timeline]
    assert names.index("record:preparing") < names.index("stage") < names.index("qualify")
    assert names.index("qualify") < names.index("record:ready") < names.index("grant_hold") < names.index("stop") < names.index("start")
    # Real qualification validator must accept the promoted host + receipts.
    assert native.qualification(t.root)["qualification"]["version"] == t.new[0]
    assert refresh.read_json(t.home, refresh.PREPARE) is None


@pytest.mark.asyncio
async def test_manual_packaged_refresh_stages_and_qualifies_before_stop(installed, monkeypatch):
    t = installed
    events = []
    real_stage = consumer_bundles.stage_bundle
    real_qualify = updates.qualify_runtime
    orig_stop = t.service.stop

    def traced_stage(*args, **kwargs):
        events.append(("stage", t.service.up))
        return real_stage(*args, **kwargs)

    async def traced_qualify(*args, **kwargs):
        events.append(("qualify", t.service.up))
        return await real_qualify(*args, **kwargs)

    def traced_stop():
        events.append(("stop", t.service.up))
        orig_stop()

    monkeypatch.setattr(consumer_bundles, "stage_bundle", traced_stage)
    monkeypatch.setattr(updates, "qualify_runtime", traced_qualify)
    t.service.stop = traced_stop

    result = await refresh.refresh(t.service, t.home, process=t.process)
    assert result["ok"] is True and result["state"] == "refreshed"
    assert events == [("stage", True), ("qualify", True), ("stop", True)]
    assert native.qualification(t.root)["qualification"]["version"] == t.new[0]
    assert refresh.read_json(t.home, refresh.PREPARE) is None


@pytest.mark.asyncio
async def test_busy_user_at_ready_with_prepared_payload_waits_for_idle(installed, monkeypatch):
    t = installed
    run_id = _attach_run_controls(t)
    req = _request_for(t, hold=None)
    refresh.write_json(t.home, refresh.REQUEST, req)
    refresh.write_json(t.home, refresh.RECORD, {
        "schema": 1, "request": req["id"], "state": "ready", "run": run_id, "prepared": True,
    })

    idle = {"value": False}
    policy = {"value": True}
    held = []
    finished = []

    class DummyService:
        lock = asyncio.Lock()
        state = {"updates": {"launcherRefresh": {}}}

        def _save_changes(self, **kw):
            pass

    manager = SimpleNamespace(home=t.home, service=DummyService(), closed=False)
    follow = follow_mod._Follow(
        spec=SimpleNamespace(registration_id=t.service.registration),
        run=run_id,
        request=req,
        opened_here=True,
        fence=True,
        phase="waiting",
    )
    monkeypatch.setattr(follow_mod, "_idle", lambda m: idle["value"])
    monkeypatch.setattr(follow_mod, "_allowed", lambda m, g: policy["value"])
    monkeypatch.setattr(follow_mod, "_hold", lambda m, f: held.append(True))

    async def fake_publish(m, f, **kw):
        pass

    async def fake_finish(m, f, result, step=None):
        finished.append((result, step))
        f.request = None
        return True

    monkeypatch.setattr(follow_mod, "_publish", fake_publish)
    monkeypatch.setattr(follow_mod, "_finish", fake_finish)

    # Busy user + prepared=True -> must wait without withdrawing.
    done = await follow_mod._poll_once(manager, follow)
    assert done is False
    assert finished == []
    assert held == []
    assert refresh.read_json(t.home, refresh.REQUEST)["status"] == "open"

    # Once user becomes idle -> grants hold.
    idle["value"] = True
    done = await follow_mod._poll_once(manager, follow)
    assert done is False
    assert held == [True]
    assert refresh.read_json(t.home, refresh.REQUEST)["hold"] == run_id

    # If policy is disabled while busy -> still withdraws.
    idle["value"] = False
    policy["value"] = False
    req2 = {**req, "hold": None}
    refresh.write_json(t.home, refresh.REQUEST, req2)
    follow.request = req2
    done = await follow_mod._poll_once(manager, follow)
    assert done is True
    assert finished == [("withdrawn", None)]


@pytest.mark.asyncio
async def test_expired_preparing_record_respects_refresh_lock(installed, monkeypatch):
    t = installed
    run_id = _attach_run_controls(t)
    req = _request_for(t, hold=None)
    req["at"] = 1.0  # Far older than 300s.
    refresh.write_json(t.home, refresh.REQUEST, req)
    refresh.write_json(t.home, refresh.RECORD, {
        "schema": 1, "request": req["id"], "state": "preparing", "run": run_id, "prepared": False,
    })

    class DummyService:
        lock = asyncio.Lock()
        state = {"updates": {"launcherRefresh": {}}}

        def _save_changes(self, **kw):
            pass

    manager = SimpleNamespace(home=t.home, service=DummyService(), closed=False)
    follow = follow_mod._Follow(
        spec=SimpleNamespace(registration_id=t.service.registration),
        run=run_id,
        request=req,
        opened_here=True,
        fence=True,
        phase="waiting",
    )
    monkeypatch.setattr(follow_mod, "_stopping", lambda f: False)

    async def fake_publish(m, f, **kw):
        pass

    async def fake_remove(m, f):
        pass

    monkeypatch.setattr(follow_mod, "_publish", fake_publish)
    monkeypatch.setattr(follow_mod, "_remove", fake_remove)

    # While helper holds the refresh lock, expired preparing request stays open.
    with refresh._lock(t.home):
        done = await follow_mod._poll_once(manager, follow)
        assert done is False
        assert refresh.read_json(t.home, refresh.REQUEST)["status"] == "open"

    # Once helper dies / releases lock, expired preparing request closes as not-ready.
    done = await follow_mod._poll_once(manager, follow)
    assert done is True
    assert refresh.read_json(t.home, refresh.REQUEST)["status"] == "closed"
    assert refresh.read_json(t.home, refresh.REQUEST)["result"] == "not-ready"


@pytest.mark.asyncio
async def test_preparation_budget_exhausted_settles_counted_not_started(installed):
    t = installed
    _attach_run_controls(t)
    req = _request_for(t, hold=None)
    refresh.write_json(t.home, refresh.REQUEST, req)

    # swap_budget > task_budget simulates preparation outrunning the 1-hour task limit.
    result = await refresh.automatic(
        t.home, req["id"], service=t.service, process=t.process,
        hold_wait=1.0, poll=0.01, task_budget=10, swap_budget=20,
    )
    assert result["state"] == "settled"
    assert result["result"] == "not-started"
    assert result["step"] == "preparing the update"
    assert result["prepared"] is False
    assert t.service.events == []
    assert not (t.root / "launcher-not-used").exists()
    assert refresh.read_json(t.home, refresh.PREPARE) is None


@pytest.mark.asyncio
async def test_prepared_hold_window_expiry_settles_withdrawn_and_discards_staging(installed):
    t = installed
    _attach_run_controls(t)
    req = _request_for(t, hold=None)
    refresh.write_json(t.home, refresh.REQUEST, req)

    result = await refresh.automatic(
        t.home, req["id"], service=t.service, process=t.process,
        hold_wait=0.02, poll=0.01,
    )
    assert result["state"] == "settled"
    assert result["result"] == "withdrawn"
    assert result["prepared"] is False
    assert t.service.events == []
    assert not (t.root / "launcher-not-used").exists()
    assert refresh.read_json(t.home, refresh.PREPARE) is None


@pytest.mark.asyncio
async def test_stage_bundle_on_created_preserves_substituted_directory_on_copy_failure(installed, monkeypatch):
    t = installed
    real_copy = consumer_bundles.shutil.copyfileobj
    substituted = {"done": False}
    sentinel = None

    def sabotaged_copy(incoming, outgoing, length=1024 * 1024):
        nonlocal sentinel
        if not substituted["done"]:
            substituted["done"] = True
            staging = t.root / "launcher-not-used"
            other = t.root / "moved-away"
            staging.rename(other)
            staging.mkdir()
            sentinel = staging / "unrelated-owner.txt"
            sentinel.write_text("do not delete")
            raise OSError("copy interrupted after substitution")
        return real_copy(incoming, outgoing, length=length)

    monkeypatch.setattr(consumer_bundles.shutil, "copyfileobj", sabotaged_copy)
    result = await refresh.refresh(t.service, t.home, process=t.process)
    assert result["ok"] is False and result["state"] == "unchanged"
    assert t.service.events == []
    # Substituted directory MUST survive because its directory identity did not match.
    assert sentinel is not None and sentinel.read_text() == "do not delete"


@pytest.mark.asyncio
async def test_creation_collision_does_not_remove_preexisting_directory(installed, monkeypatch):
    t = installed
    existing = t.root / "launcher-not-used"
    existing.mkdir()
    marker = existing / "keep.txt"
    marker.write_text("keep")

    monkeypatch.setattr(refresh, "_free_staging", lambda home, store, **kw: existing)
    result = await refresh.refresh(t.service, t.home, process=t.process)
    assert result["ok"] is False and result["state"] == "unchanged"
    assert t.service.events == []
    assert marker.read_text() == "keep"
    assert refresh.read_json(t.home, refresh.PREPARE) is None


@pytest.mark.asyncio
async def test_interrupted_preparation_sweeps_on_settle_and_drops_stale_prepare(installed):
    t = installed
    _attach_run_controls(t)
    req = _request_for(t, hold=None)
    refresh.write_json(t.home, refresh.REQUEST, req)

    # Case 1: Helper killed mid-copy with matching dirIdentity -> _settle_automatic sweeps it without stopping app.
    abandoned = t.root / "launcher-not-used"
    abandoned.mkdir()
    (abandoned / "partial.txt").write_text("partial")
    ident = refresh._directory_identity(abandoned, owned_root=t.root)
    refresh.write_json(t.home, refresh.PREPARE, {
        "schema": 1, "staging": str(abandoned), "manifestSha256": "0" * 64, "dirIdentity": ident,
    })
    record = refresh._automatic_record(t.home, req, state="preparing", prepared=False)
    settled = await refresh._settle_automatic(t.service, t.home, req, record, 1)
    assert settled["state"] == "settled" and settled["result"] == "withdrawn"
    assert t.service.events == []
    assert not abandoned.exists()
    assert refresh.read_json(t.home, refresh.PREPARE) is None

    # Case 2: Stale PREPARE with mismatched dirIdentity -> dropped without deleting the directory.
    unrelated = t.root / "launcher-not-used-2"
    unrelated.mkdir()
    (unrelated / "keep.txt").write_text("keep")
    refresh.write_json(t.home, refresh.PREPARE, {
        "schema": 1, "staging": str(unrelated), "manifestSha256": "0" * 64, "dirIdentity": [0, 0],
    })
    await refresh._sweep_abandoned_staging(t.home, t.root)
    assert (unrelated / "keep.txt").read_text() == "keep"
    assert refresh.read_json(t.home, refresh.PREPARE) is None


@pytest.mark.asyncio
async def test_staged_directory_identity_substitution_before_swap_fails_closed(installed, monkeypatch):
    t = installed
    import shutil

    orig_stop = t.service.stop
    swapped_marker = None

    def swap_during_stop():
        nonlocal swapped_marker
        orig_stop()
        staging = t.root / "launcher-not-used"
        clone = t.root / "clone-stage"
        shutil.copytree(staging, clone)
        swapped_marker = clone / "clone-marker.txt"
        swapped_marker.write_text("substituted")
        shutil.rmtree(staging)
        clone.rename(staging)
        swapped_marker = staging / "clone-marker.txt"

    t.service.stop = swap_during_stop
    result = await refresh.refresh(t.service, t.home, process=t.process)
    assert result["ok"] is False and result["ready"] is True
    assert native.runtime(t.root).manifest["source"] == t.old[1]
    # Substituted directory must NOT be deleted by identity-verified cleanup.
    assert swapped_marker is not None and swapped_marker.read_text() == "substituted"


@pytest.mark.asyncio
async def test_ordinary_payload_file_mutated_after_qualification_rolls_back(installed):
    t = installed
    orig_stop = t.service.stop
    orig_ready = t.service.ready

    mutated = {"done": False}

    def mutate_after_qualification():
        orig_stop()
        if not mutated["done"]:
            mutated["done"] = True
            # Mutate an ordinary payload file (leaving directory identity, bundle.json, and dist-info intact).
            staging = t.root / "launcher-not-used"
            target_file = staging / "python/python.exe"
            target_file.chmod(0o644)
            target_file.write_bytes(b"MZ tampered-after-qualification")

    async def startup_verifies_inventory(wait):
        # Mirrors real packaged host startup: apply_environment -> runtime(root) verifies full inventory.
        try:
            native.runtime(t.root)
        except ValueError:
            return False
        return await orig_ready(wait)

    t.service.stop = mutate_after_qualification
    t.service.ready = startup_verifies_inventory

    result = await refresh.refresh(t.service, t.home, process=t.process)
    assert result["ok"] is False and result["rolledBack"] is True and result["ready"] is True
    assert native.runtime(t.root).manifest["source"] == t.old[1]
    assert native.qualification(t.root)["qualification"]["version"] == t.old[0]
    assert not refresh.unfinished(t.home)


@pytest.mark.asyncio
async def test_changed_receipt_after_preparation_fails_closed(installed):
    t = installed
    orig_stop = t.service.stop
    original_receipt = (t.root / native.RECEIPT).read_bytes()

    def mutate_receipt_during_stop():
        orig_stop()
        receipt = json.loads(original_receipt)
        # Re-write with equivalent JSON spacing change so raw bytes differ.
        (t.root / native.RECEIPT).write_text(json.dumps(receipt, indent=2))

    t.service.stop = mutate_receipt_during_stop
    result = await refresh.refresh(t.service, t.home, process=t.process)
    assert result["ok"] is False and result["ready"] is True
    assert native.runtime(t.root).manifest["source"] == t.old[1]
    assert not (t.root / "launcher-not-used").exists()


@pytest.mark.asyncio
async def test_journal_only_staging_leftover_does_not_stop_service_and_rejects_malformed_paths(installed):
    t = installed
    staging = t.root / "launcher-not-used"
    staging.mkdir()
    (staging / "leftover.txt").write_text("leftover")
    ident = refresh._directory_identity(staging, owned_root=t.root)
    pointer = t.home / "updates/application-active.json"
    import base64

    journal = {
        "schema": 1,
        "registration": t.service.registration,
        "request": None,
        "prefix": str(t.service.launcher),
        "previous": str(t.root / "launcher-1.0.0-12345678"),
        "old": generations.bootstrap_identity(t.service.launcher),
        "from": {"version": t.old[0], "revision": t.old[1]},
        "to": {"version": t.new[0], "revision": t.new[1]},
        "wasRunning": True,
        "pointer": base64.b64encode(pointer.read_bytes()).decode("ascii"),
        "root": str(t.root),
        "consumer": {
            name: base64.b64encode((t.root / name).read_bytes()).decode("ascii")
            for name in refresh.RECEIPTS
        },
        "entries": {},
        "unused": str(t.root / "launcher-not-used-2"),
        "wheel": None,
        "packaged": True,
        "settlesAtBootstrap": True,
        "replacementManifestSha256": "0" * 64,
        "staging": str(staging),
        "stagingIdentity": ident,
    }
    # _pending must remain False when only staging exists.
    assert refresh._pending(t.home, journal) is False
    # _undo disposes staging WITHOUT calling service.stop().
    res = await refresh._undo(t.service, t.home, journal, wait=1, earlier=True)
    assert res["state"] == "unchanged"
    assert t.service.events == []
    assert not staging.exists()

    # Malformed staging path outside root must never be deleted.
    outside = t.root.parent / "launcher-not-used"
    outside.mkdir()
    (outside / "keep.txt").write_text("keep")
    bad_journal = {**journal, "staging": str(outside), "stagingIdentity": refresh._directory_identity(outside, owned_root=t.root.parent)}
    await refresh._undo(t.service, t.home, bad_journal, wait=1, earlier=True)
    assert (outside / "keep.txt").read_text() == "keep"

    # Setup journals must reject staging fields independently on an otherwise valid Setup journal.
    old_ident = generations.bootstrap_identity(t.service.launcher)
    valid_setup = {
        **journal,
        "previous": str(t.root / f"launcher-{t.old[0]}-{old_ident['digest'][:8]}"),
        "setup": {"root": str(t.root)},
        "wasRunning": False,
        "setupTask": "<Task/>",
    }
    valid_setup.pop("staging", None)
    valid_setup.pop("stagingIdentity", None)
    upgrade._maintenance_journal(t.root, valid_setup["setup"], valid_setup)
    for bad_key in ("staging", "stagingIdentity"):
        with pytest.raises(refresh.Refused):
            upgrade._maintenance_journal(
                t.root, valid_setup["setup"], {**valid_setup, bad_key: journal[bad_key]}
            )


@pytest.mark.asyncio
async def test_transient_permission_error_during_staging_retries_cleanly(installed, monkeypatch):
    t = installed
    real_stage = consumer_bundles.stage_bundle
    attempts = {"count": 0}

    def flaky_stage(source, destination, *, expected_sha256, target, on_created=None):
        attempts["count"] += 1
        if attempts["count"] == 1:
            destination.mkdir()
            if on_created is not None:
                on_created(destination)
            (destination / "partial.txt").write_text("partial")
            raise PermissionError("transient Windows Defender lock")
        return real_stage(source, destination, expected_sha256=expected_sha256, target=target, on_created=on_created)

    async def fast_sleep(_):
        pass

    monkeypatch.setattr(consumer_bundles, "stage_bundle", flaky_stage)
    monkeypatch.setattr(refresh.asyncio, "sleep", fast_sleep)

    result = await refresh.refresh(t.service, t.home, process=t.process)
    assert attempts["count"] == 2
    assert result["ok"] is True and result["state"] == "refreshed"
    assert native.qualification(t.root)["qualification"]["version"] == t.new[0]
    assert not (t.root / "launcher-not-used").exists()
    assert not (t.root / "launcher-not-used-2").exists()


@pytest.mark.asyncio
async def test_on_created_callback_failure_removes_empty_directory(installed, monkeypatch):
    t = installed
    real_write = refresh.write_json

    def fail_prepare_write(home, name, value):
        if name == refresh.PREPARE:
            raise OSError("disk full writing PREPARE")
        return real_write(home, name, value)

    monkeypatch.setattr(refresh, "write_json", fail_prepare_write)
    result = await refresh.refresh(t.service, t.home, process=t.process)
    assert result["ok"] is False and result["state"] == "unchanged"
    assert t.service.events == []
    assert not (t.root / "launcher-not-used").exists()
    assert refresh.read_json(t.home, refresh.PREPARE) is None


@pytest.mark.asyncio
async def test_post_rename_directory_substitution_preserves_substituted_dir_on_rollback(installed, monkeypatch):
    t = installed
    real_move = refresh._move
    moves = {"count": 0}
    substituted_sentinel = None

    async def hijacked_move(source, target):
        nonlocal substituted_sentinel
        moves["count"] += 1
        if moves["count"] == 2:
            # Second move is staging -> host; plant a different directory at host instead.
            Path(target).mkdir()
            substituted_sentinel = Path(target) / "unexpected-owner.txt"
            substituted_sentinel.write_text("must survive rollback")
            return
        return await real_move(source, target)

    monkeypatch.setattr(refresh, "_move", hijacked_move)
    result = await refresh.refresh(t.service, t.home, process=t.process)
    assert result["ok"] is False and result["rolledBack"] is True and result["ready"] is True
    assert native.runtime(t.root).manifest["source"] == t.old[1]
    # The unexpected directory moved from host -> unused must NOT have been deleted.
    unused = t.root / "launcher-not-used-2"
    assert (unused / "unexpected-owner.txt").read_text() == "must survive rollback"
    assert str(unused) in result["message"]


@pytest.mark.asyncio
async def test_public_recover_and_host_not_ready_closure_sweep_abandoned_prepare_while_check_is_readonly(installed, monkeypatch):
    t = installed
    abandoned = t.root / "launcher-not-used"
    abandoned.mkdir()
    (abandoned / "partial.txt").write_text("partial")
    ident = refresh._directory_identity(abandoned, owned_root=t.root)
    refresh.write_json(t.home, refresh.PREPARE, {
        "schema": 1, "staging": str(abandoned), "manifestSha256": "0" * 64, "dirIdentity": ident,
    })

    # --check must remain strictly read-only.
    check_res = await refresh.refresh(t.service, t.home, check=True)
    assert check_res["ok"] is True and abandoned.exists()
    assert refresh.read_json(t.home, refresh.PREPARE) is not None

    # Public --recover sweeps abandoned PREPARE under the lock without stopping the service.
    rec_res = await refresh.refresh(t.service, t.home, recover=True)
    assert rec_res["ok"] is True and t.service.events == []
    assert not abandoned.exists()
    assert refresh.read_json(t.home, refresh.PREPARE) is None

    # Host-side expired not-ready closure via follow._poll_once also sweeps abandoned PREPARE.
    abandoned2 = t.root / "launcher-not-used"
    abandoned2.mkdir()
    ident2 = refresh._directory_identity(abandoned2, owned_root=t.root)
    refresh.write_json(t.home, refresh.PREPARE, {
        "schema": 1, "staging": str(abandoned2), "manifestSha256": "0" * 64, "dirIdentity": ident2,
    })
    run_id = _attach_run_controls(t)
    req = _request_for(t, hold=None)
    req["at"] = 1.0
    refresh.write_json(t.home, refresh.REQUEST, req)
    refresh.write_json(t.home, refresh.RECORD, {
        "schema": 1, "request": req["id"], "state": "preparing", "run": run_id, "prepared": False,
    })

    class DummyService:
        lock = asyncio.Lock()
        state = {"updates": {"launcherRefresh": {}}}

        def _save_changes(self, **kw):
            pass

    manager = SimpleNamespace(home=t.home, service=DummyService(), closed=False)
    follow = follow_mod._Follow(
        spec=SimpleNamespace(registration_id=t.service.registration),
        run=run_id, request=req, opened_here=True, fence=True, phase="waiting",
    )
    monkeypatch.setattr(follow_mod, "_stopping", lambda f: False)
    async def noop(*a, **kw):
        pass
    monkeypatch.setattr(follow_mod, "_publish", noop)
    monkeypatch.setattr(follow_mod, "_remove", noop)
    done = await follow_mod._poll_once(manager, follow)
    assert done is True
    assert not abandoned2.exists()
    assert refresh.read_json(t.home, refresh.PREPARE) is None


@pytest.mark.asyncio
async def test_undo_disposes_unpromoted_staging_after_restarting_service(installed, monkeypatch):
    t = installed
    order = []
    orig_start = t.service.start
    real_dispose = refresh._dispose_staging

    def traced_start():
        order.append("start")
        orig_start()

    async def traced_dispose(*args, **kwargs):
        order.append("dispose")
        return await real_dispose(*args, **kwargs)

    # Trigger refusal after stop but before swap by mutating consumer-install.json during stop.
    orig_stop = t.service.stop
    mutated = {"done": False}

    def mutate_once():
        orig_stop()
        if not mutated["done"]:
            mutated["done"] = True
            receipt = json.loads((t.root / native.RECEIPT).read_text())
            (t.root / native.RECEIPT).write_text(json.dumps(receipt, indent=2))

    t.service.stop = mutate_once
    t.service.start = traced_start
    monkeypatch.setattr(refresh, "_dispose_staging", traced_dispose)

    result = await refresh.refresh(t.service, t.home, process=t.process)
    assert result["ok"] is False and result["ready"] is True
    assert order == ["start", "dispose"]


@pytest.mark.asyncio
async def test_on_created_callback_failure_preserves_substituted_directory_sentinel(installed, monkeypatch):
    t = installed
    real_write = refresh.write_json
    sentinel = None

    def substitute_and_fail(home, name, value):
        nonlocal sentinel
        if name == refresh.PREPARE:
            staging = Path(value["staging"])
            staging.rename(t.root / "moved-by-attacker")
            staging.mkdir()
            sentinel = staging / "sentinel.txt"
            sentinel.write_text("must not be recursively deleted")
            raise OSError("failed persisting PREPARE after substitution")
        return real_write(home, name, value)

    monkeypatch.setattr(refresh, "write_json", substitute_and_fail)
    result = await refresh.refresh(t.service, t.home, process=t.process)
    assert result["ok"] is False and result["state"] == "unchanged"
    assert t.service.events == []
    assert sentinel is not None and sentinel.read_text() == "must not be recursively deleted"
    assert refresh.read_json(t.home, refresh.PREPARE) is None


@pytest.mark.asyncio
async def test_interruption_between_journal_retire_and_staging_disposal_recovers_via_public_recover(installed, monkeypatch):
    t = installed
    staging = t.root / "launcher-not-used"
    staging.mkdir()
    (staging / "payload-file.txt").write_text("data")
    ident = refresh._directory_identity(staging, owned_root=t.root)
    pointer = t.home / "updates/application-active.json"
    import base64

    journal = {
        "schema": 1,
        "registration": t.service.registration,
        "request": None,
        "prefix": str(t.service.launcher),
        "previous": str(t.root / "launcher-1.0.0-12345678"),
        "old": generations.bootstrap_identity(t.service.launcher),
        "from": {"version": t.old[0], "revision": t.old[1]},
        "to": {"version": t.new[0], "revision": t.new[1]},
        "wasRunning": True,
        "pointer": base64.b64encode(pointer.read_bytes()).decode("ascii"),
        "root": str(t.root),
        "consumer": {
            name: base64.b64encode((t.root / name).read_bytes()).decode("ascii")
            for name in refresh.RECEIPTS
        },
        "entries": {},
        "unused": str(t.root / "launcher-not-used-2"),
        "wheel": None,
        "packaged": True,
        "settlesAtBootstrap": True,
        "replacementManifestSha256": "0" * 64,
        "staging": str(staging),
        "stagingIdentity": ident,
    }
    refresh.write_json(t.home, refresh.JOURNAL, journal)

    class Interrupted(BaseException):
        pass

    async def abort_at_dispose(*args, **kwargs):
        raise Interrupted("process killed right after _retire and before disposal")

    real_dispose = refresh._dispose_staging
    monkeypatch.setattr(refresh, "_dispose_staging", abort_at_dispose)
    with pytest.raises(Interrupted):
        await refresh._undo(t.service, t.home, journal, wait=1, earlier=True)

    # Journal was retired, but PREPARE durably owns staging for public --recover.
    assert refresh.unfinished(t.home) is None
    assert refresh.read_json(t.home, refresh.PREPARE)["staging"] == str(staging)
    assert staging.exists()

    monkeypatch.setattr(refresh, "_dispose_staging", real_dispose)
    rec = await refresh.refresh(t.service, t.home, recover=True)
    assert rec["ok"] is True and t.service.events == []
    assert not staging.exists()
    assert refresh.read_json(t.home, refresh.PREPARE) is None


@pytest.mark.asyncio
async def test_failed_prepare_transfer_during_undo_retains_journal_until_disposal(installed, monkeypatch):
    t = installed
    staging = t.root / "launcher-not-used"
    staging.mkdir()
    (staging / "payload-file.txt").write_text("data")
    ident = refresh._directory_identity(staging, owned_root=t.root)
    pointer = t.home / "updates/application-active.json"
    import base64

    journal = {
        "schema": 1,
        "registration": t.service.registration,
        "request": None,
        "prefix": str(t.service.launcher),
        "previous": str(t.root / "launcher-1.0.0-12345678"),
        "old": generations.bootstrap_identity(t.service.launcher),
        "from": {"version": t.old[0], "revision": t.old[1]},
        "to": {"version": t.new[0], "revision": t.new[1]},
        "wasRunning": True,
        "pointer": base64.b64encode(pointer.read_bytes()).decode("ascii"),
        "root": str(t.root),
        "consumer": {
            name: base64.b64encode((t.root / name).read_bytes()).decode("ascii")
            for name in refresh.RECEIPTS
        },
        "entries": {},
        "unused": str(t.root / "launcher-not-used-2"),
        "wheel": None,
        "packaged": True,
        "settlesAtBootstrap": True,
        "replacementManifestSha256": "0" * 64,
        "staging": str(staging),
        "stagingIdentity": ident,
    }
    refresh.write_json(t.home, refresh.JOURNAL, journal)

    real_write = refresh.write_json
    real_dispose = refresh._dispose_staging
    journal_present_at_dispose = []

    def fail_prepare(home, name, value):
        if name == refresh.PREPARE:
            raise OSError("PREPARE write failed")
        return real_write(home, name, value)

    async def check_journal_then_dispose(*args, **kwargs):
        # Journal MUST still be present because PREPARE transfer failed.
        journal_present_at_dispose.append(refresh.unfinished(t.home) is not None)
        return await real_dispose(*args, **kwargs)

    monkeypatch.setattr(refresh, "write_json", fail_prepare)
    monkeypatch.setattr(refresh, "_dispose_staging", check_journal_then_dispose)

    res = await refresh._undo(t.service, t.home, journal, wait=1, earlier=True)
    assert res["state"] == "unchanged"
    assert journal_present_at_dispose == [True]
    # After disposal succeeds, deferred retirement removes JOURNAL.
    assert not staging.exists()
    assert refresh.unfinished(t.home) is None


@pytest.mark.asyncio
async def test_discard_cancellation_joins_deletion_thread_before_returning(tmp_path, monkeypatch):
    import threading
    folder = tmp_path / "launcher-not-used"
    folder.mkdir()
    (folder / "f.txt").write_text("x")

    entered = threading.Event()
    finished = threading.Event()
    real_rmtree = refresh.shutil.rmtree

    def slow_rmtree(path, ignore_errors=False):
        entered.set()
        import time
        time.sleep(0.05)
        real_rmtree(path, ignore_errors=ignore_errors)
        finished.set()

    monkeypatch.setattr(refresh.shutil, "rmtree", slow_rmtree)

    task = asyncio.create_task(refresh._discard(folder))
    while not entered.is_set():
        await asyncio.sleep(0.005)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    # Worker thread MUST have completed before CancelledError propagated to release locks.
    assert finished.is_set()
    assert not folder.exists()


def test_task_time_budget_matches_xml_execution_time_limit():
    from amplifier_web import windows_launcher_task as task
    assert task.TASK_EXECUTION_TIME_LIMIT == "PT1H"
    assert task.TASK_TIME_BUDGET_SECONDS == 3600


@pytest.mark.skipif(__import__("os").name != "nt", reason="Requires Windows TokenUser/NTFS/private DACL")
@pytest.mark.asyncio
async def test_native_windows_directory_identity_rename_and_extended_discard(tmp_path):
    """Exercise real Windows NTFS directory identity across rename and \\\\?\\ extended-path discard."""
    from amplifier_web.windows_files import create_private_directory
    root = tmp_path / "Amplifier"
    create_private_directory(root)
    staging = root / "launcher-not-used"
    create_private_directory(staging)
    ident_before = refresh._directory_identity(staging, owned_root=root)
    # Must round-trip cleanly through JSON with exact equality.
    assert json.loads(json.dumps(ident_before)) == ident_before
    # Same-volume rename preserves path-independent NTFS identity & ACL.
    promoted = root / "host"
    staging.rename(promoted)
    assert refresh._directory_identity(promoted, owned_root=root) == ident_before
    # A distinct directory at the same path has a different NTFS file index.
    other = root / "launcher-not-used"
    create_private_directory(other)
    assert refresh._directory_identity(other, owned_root=root) != ident_before
    # _discard handles nested paths cleanly via _io_path (\\?\).
    deep = other / ("a" * 80) / ("b" * 80) / ("c" * 80)
    deep.mkdir(parents=True)
    (deep / "file.txt").write_text("ok")
    assert await refresh._discard(other) is None
    assert not other.exists()
