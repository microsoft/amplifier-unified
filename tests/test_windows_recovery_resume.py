"""Maintenance permission is bound to saved intent and one main launcher."""
from contextlib import contextmanager
from copy import deepcopy
from types import SimpleNamespace

import pytest

from amplifier_web import windows_service as service, windows_service_lifetime as life
from amplifier_web import windows_launcher_refresh as refresh, windows_app_recovery as app

SID = "S-1-5-21-100-200-300-1001"


def spec():
    return service.TaskSpec(SID, r"C:\tools\Scripts\pythonw.exe", r"C:\data", r"C:\work",
                            r"C:\state", r"C:\tools", "a" * 32, supervised=True)


@pytest.fixture
def disk(monkeypatch):
    value = {"schema": 1, "registration": spec().registration_id, "ownerSid": SID, "enrolled": True,
             "intent": "b" * 32, "stopped": False, "manual": False, "starts": [], "lastTime": 1000}
    state = {"choice": value, "binding": {"launcher": "exact", "app": "qualified"},
             "owner": {"pid": 123, "created": "456", "image": "pythonw.exe"}, "files": {}, "effects": []}

    @contextmanager
    def store(*a, **k):
        yield None

    monkeypatch.setattr(life, "enrolled", lambda _: True)
    monkeypatch.setattr(life, "store", store)
    monkeypatch.setattr(life, "read", lambda *a: deepcopy(state["choice"]))
    monkeypatch.setattr(life, "write", lambda p, s, v: state.update(choice=deepcopy(v)))
    monkeypatch.setattr(life.time, "time", lambda: 1000)
    monkeypatch.setattr(life, "protocol", lambda _: True)
    monkeypatch.setattr(refresh, "_resume_binding", lambda _: deepcopy(state["binding"]))
    monkeypatch.setattr(refresh, "_resume_owner", lambda: deepcopy(state["owner"]))
    monkeypatch.setattr(refresh, "read_json", lambda home, name: deepcopy(state["files"].get(name)))
    monkeypatch.setattr(refresh, "write_json", lambda home, name, v:
                        state["files"].update({name: deepcopy(v)}))
    monkeypatch.setattr(refresh, "unfinished", lambda home: deepcopy(state["files"].get(refresh.JOURNAL)))
    monkeypatch.setattr(app, "read", lambda _: None)
    state["files"][refresh.JOURNAL] = {"registration": spec().registration_id,
                                     "ownerIntent": value["intent"], "request": "c" * 32}
    return state


@pytest.mark.parametrize("source", [refresh.JOURNAL, refresh.REQUEST])
def test_resume_is_single_claim_and_process_bound(disk, source):
    if source == refresh.REQUEST:
        disk["files"][source] = {**disk["files"].pop(refresh.JOURNAL), "status": "open"}
    assert refresh.arm_resume(spec(), "b" * 32)
    ticket = refresh.claim_resume(spec())
    assert ticket and refresh.resume_current(spec(), ticket)
    assert refresh.claim_resume(spec()) is None
    disk["owner"]["created"] = "another birth"
    assert not refresh.resume_current(spec(), ticket)


@pytest.mark.parametrize("cut", ["before-arm", "after-arm", "after-claim"])
def test_later_stop_wins_at_every_refresh_cut(disk, cut):
    ticket = None
    if cut != "before-arm":
        assert refresh.arm_resume(spec(), "b" * 32)
    if cut == "after-claim":
        ticket = refresh.claim_resume(spec())
    disk["choice"].update(stopped=True, intent="d" * 32)
    assert not refresh.arm_resume(spec(), "b" * 32)
    assert refresh.claim_resume(spec()) is None
    assert life.capture(spec()) == ""
    assert not life.allowed(spec(), "b" * 32, exact=True)
    if ticket:
        assert not life.allowed(spec(), ticket["resume"]["intent"])


def test_timer_cannot_use_armed_or_claimed_refresh_permission(disk):
    assert refresh.arm_resume(spec(), "b" * 32)
    # This is the same admission API used by the periodic checker.
    monkey = pytest.MonkeyPatch()
    try:
        monkey.setattr(life, "hold_reason", lambda s, **kw:
                        None if kw.get("refresh") and refresh.resume_current(s, kw["refresh"]) else "held")
        with pytest.raises(life.Paused, match="held"):
            life.admit(spec(), reserve=False)
        ticket = refresh.claim_resume(spec())
        with pytest.raises(life.Paused, match="held"):
            life.admit(spec(), reserve=False)
        assert life.admit(spec(), reserve=False, refresh=ticket) == "b" * 32
        assert disk["choice"]["starts"] == []
        assert life.admit(spec(), expected="b" * 32, refresh=ticket) == "b" * 32
        assert disk["choice"]["starts"] == [1000]
    finally:
        monkey.undo()


def test_resume_cannot_follow_changed_pointer_or_another_refresh(disk):
    refresh.arm_resume(spec(), "b" * 32)
    disk["binding"]["app"] = "different"
    assert refresh.claim_resume(spec()) is None
    disk["binding"]["app"] = "qualified"
    ticket = refresh.claim_resume(spec())
    disk["files"][refresh.REQUEST] = {"status": "open", "registration": spec().registration_id,
                                     "ownerIntent": "b" * 32, "id": "f" * 32}
    assert not refresh.resume_current(spec(), ticket)


def test_recovery_after_cut_cannot_rearm_for_a_new_owner_choice(disk):
    assert refresh.arm_resume(spec(), "b" * 32)
    disk["choice"]["intent"] = "d" * 32
    assert not refresh.arm_resume(spec(), "b" * 32)
    assert refresh.claim_resume(spec()) is None


def test_unknown_old_refresh_record_and_old_launcher_grant_no_permission(disk, monkeypatch):
    disk["files"][refresh.JOURNAL].pop("ownerIntent")
    assert not refresh.arm_resume(spec(), "b" * 32)
    disk["files"][refresh.JOURNAL]["ownerIntent"] = "b" * 32
    monkeypatch.setattr(life, "protocol", lambda _: False)
    with pytest.raises(refresh.Refused):
        refresh.arm_resume(spec(), "b" * 32)


def test_internal_start_never_rewrites_stop_or_calls_owner_start(disk, monkeypatch):
    disk["choice"].update(stopped=True, intent="d" * 32)
    monkeypatch.setattr(service, "_read", lambda _: ({"xml": "main", "instances": 0}, spec()))
    monkeypatch.setattr(service, "_owner_choice", lambda *a, **k: pytest.fail("not an owner Start"))
    monkeypatch.setattr(service, "_scheduler", lambda *a, **k: disk["effects"].append(a))
    service.command("start", spec().data_dir, internal=True)
    assert disk["effects"] == [] and disk["choice"]["stopped"]


def test_stopped_or_no_resume_entry_does_not_take_write_lock(disk, monkeypatch):
    @contextmanager
    def readonly(*a, writing=True, **kw):
        assert writing is False
        yield None
    monkeypatch.setattr(life, "store", readonly)
    assert refresh.claim_resume(spec()) is None
    disk["choice"]["stopped"] = True
    assert refresh.claim_resume(spec()) is None


def test_unreadable_resume_is_a_paused_entry_not_a_scheduler_failure(disk, monkeypatch):
    monkeypatch.setattr(life, "SELECTED", True)
    monkeypatch.setattr(service, "_require_python", lambda: None)
    monkeypatch.setattr(service, "_owner", lambda: SID)
    monkeypatch.setattr(service, "_read", lambda _: ({"state": 4, "instances": 1}, spec()))
    monkeypatch.setattr(service.os, "chdir", lambda _: None)
    monkeypatch.setattr(refresh, "claim_resume", lambda _: (_ for _ in ()).throw(PermissionError()))
    monkeypatch.setattr(service, "_supervise", lambda *a, **k: pytest.fail("no child"))
    with pytest.raises(SystemExit) as result:
        service._run(spec().encoded())
    assert result.value.code == 0


def test_new_owner_start_withdraws_old_unstarted_refresh_hold(disk, monkeypatch):
    import asyncio
    from amplifier_web import windows_launcher_follow as follow
    request = {"id": "e" * 32, "registration": spec().registration_id,
               "ownerIntent": "b" * 32, "status": "open"}
    disk["files"][refresh.REQUEST] = request
    disk["choice"]["intent"] = "f" * 32
    monkeypatch.setattr(refresh, "journal_kind", lambda *a: "none")
    seen = []
    async def finish(*a):
        seen.append(a[2])
        return True
    monkeypatch.setattr(follow, "_finish", finish)
    manager = SimpleNamespace(home=spec().data_dir)
    state = SimpleNamespace(spec=spec(), request=request)
    assert asyncio.run(follow._poll_once(manager, state))
    assert seen == ["withdrawn"]


@pytest.mark.parametrize("status", ["prepared", "restored"])
def test_app_handoff_requires_exact_saved_intent_and_not_a_fresh_entry(disk, monkeypatch, status):
    handoff = {"exact": "restart"}
    monkeypatch.setattr(app, "read", lambda _: {"status": status, "restart": handoff,
                                              "ownerIntent": "b" * 32})
    assert "finishing an update" in life.hold_reason(spec())
    # Even the exact handoff is still held by the separate refresh, not waived.
    assert "launcher update" in life.hold_reason(spec(), handoff=handoff)
    disk["choice"]["intent"] = "d" * 32
    assert "finishing an update" in life.hold_reason(spec(), handoff=handoff)