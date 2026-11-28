"""Lifetime policy, legacy compatibility and the reserve-before-spawn boundary."""
from contextlib import contextmanager
from dataclasses import replace
import json
import os
from pathlib import Path
from types import SimpleNamespace
import xml.etree.ElementTree as ET

import pytest

from amplifier_web import windows_service as service
from amplifier_web import windows_service_lifetime as lifetime
ENROLLMENT_READER = lifetime.enrolled
HOLD_READER = lifetime.hold_reason

SID = "S-1-5-21-100-200-300-1001"


def spec(**values):
    return service.TaskSpec(**{
        "sid": SID, "python": r"C:\test\Scripts\pythonw.exe", "data_dir": r"C:\data",
        "workspace": r"C:\work", "state_home": r"C:\state", "tool_path": r"C:\tools",
        "registration_id": "a" * 32, "supervised": True,
        **values,
    })


@pytest.fixture
def disk(monkeypatch):
    state = {"bytes": None, "writes": [], "locks": [], "time": 100000}

    class Pinned:
        def read_private(self, name, *, limit):
            assert name == lifetime.RECORD and limit == 4096
            if state["bytes"] is None:
                raise FileNotFoundError(name)
            if state.get("read_error"):
                raise PermissionError("test read refused")
            return state["bytes"]

        def publish_private(self, name, raw, *, replace):
            assert name == lifetime.RECORD and replace and len(raw) < 4096
            if state.get("write_error"):
                raise PermissionError("test write refused")
            state["bytes"] = raw
            state["writes"].append(json.loads(raw))

    @contextmanager
    def store(_, *, writing=True):
        state["locks"].append(writing)
        yield Pinned()

    monkeypatch.setattr(lifetime, "enrolled", lambda _: True)
    monkeypatch.setattr(lifetime, "hold_reason", lambda *a, **k: None)
    monkeypatch.setattr(lifetime, "store", store)
    monkeypatch.setattr(lifetime.time, "time", lambda: state["time"])

    return state


def saved(disk):
    return json.loads(disk["bytes"])


def seed(disk, *, manual=False):
    return lifetime.owner_choice(spec(), stop=False, manual=manual)


def test_stop_while_down_is_saved_and_elapsed_time_never_clears_it(disk):
    lifetime.owner_choice(spec(), stop=True)
    before = disk["bytes"]
    for offset in (1, 6 * 3600, 30 * 86400):
        disk["time"] += offset
        with pytest.raises(lifetime.Paused, match="stopped by you"):
            lifetime.admit(spec())
        assert disk["bytes"] == before
    lifetime.owner_choice(spec(), stop=False)
    assert lifetime.admit(spec()) == saved(disk)["intent"]
    assert saved(disk)["starts"] == []  # An explicit start is not an automatic start.


def test_missing_record_grants_no_automatic_repeating_start_but_explicit_start_works(disk):
    with pytest.raises(lifetime.Paused):
        lifetime.admit(spec())
    intent = lifetime.owner_choice(spec(), stop=False)
    assert lifetime.admit(spec()) == intent


@pytest.mark.parametrize("failure", ["missing", "malformed", "deep-json", "unreadable"])
def test_explicit_start_does_not_require_a_successful_new_read(disk, failure):
    if failure == "malformed":
        disk["bytes"] = b"not json"
    elif failure == "deep-json":
        disk["bytes"] = b"[" * 1100 + b"]" * 1100
    elif failure == "unreadable":
        seed(disk)
        disk["read_error"] = True
    intent = lifetime.owner_choice(spec(), stop=False)
    disk.pop("read_error", None)
    assert lifetime.admit(spec()) == intent
    assert saved(disk)["manual"] is False


def test_record_has_no_sign_in_gate(disk):
    seed(disk)
    assert set(saved(disk)) == {"schema", "registration", "ownerSid", "enrolled", "intent",
                               "stopped", "manual", "starts", "lastTime"}
    assert not hasattr(lifetime, "native_sign_in")


def test_limit_is_shared_across_entries_and_refills_only_after_six_hours(disk):
    seed(disk)
    for _ in range(3):
        lifetime.admit(spec())
        disk["time"] += 1
    assert len(saved(disk)["starts"]) == 3
    with pytest.raises(lifetime.Paused, match="three automatic starts"):
        lifetime.admit(spec())
    first = saved(disk)["starts"][0]
    disk["time"] = first + lifetime.WINDOW - 1
    with pytest.raises(lifetime.Paused):
        lifetime.admit(spec())
    disk["time"] += 1
    lifetime.admit(spec())
    assert saved(disk)["starts"] == [first + 1, first + 2, disk["time"]]


def test_explicit_start_keeps_automatic_reservations(disk):
    seed(disk)
    for _ in range(3):
        lifetime.admit(spec())
    starts = saved(disk)["starts"]
    with pytest.raises(lifetime.Paused):
        lifetime.admit(spec())
    lifetime.owner_choice(spec(), stop=False)
    lifetime.admit(spec())  # Explicit start is allowed through the full budget.
    assert saved(disk)["starts"] == starts
    with pytest.raises(lifetime.Paused):
        lifetime.admit(spec())


@pytest.mark.parametrize("failure", ["backward-clock", "malformed", "write-error"])
def test_automatic_uncertainty_pauses_and_does_not_spend_a_lost_reservation(disk, failure):
    seed(disk)
    before = disk["bytes"]
    if failure == "backward-clock":
        disk["time"] -= 1
    elif failure == "malformed":
        disk["bytes"] = b"{}"
        before = disk["bytes"]
    else:
        disk["write_error"] = True
    with pytest.raises(lifetime.Paused):
        lifetime.admit(spec())
    assert disk["bytes"] == before


def test_stop_and_later_start_supersede_an_earlier_start_ticket(disk):
    old = seed(disk)
    assert lifetime.allowed(spec(), old, exact=True)
    lifetime.owner_choice(spec(), stop=True)
    assert not lifetime.allowed(spec(), old)
    new = lifetime.owner_choice(spec(), stop=False)
    assert new != old
    assert lifetime.allowed(spec(), old)  # A running host need not end for another Open.
    assert not lifetime.allowed(spec(), old, exact=True)  # A delayed request must not replay.
    assert lifetime.allowed(spec(), new, exact=True)


def test_legacy_missing_record_and_unknown_launcher_keep_the_old_start_path(disk, monkeypatch):
    monkeypatch.setattr(lifetime, "enrolled", lambda _: False)
    monkeypatch.setattr(lifetime, "store", lambda _: pytest.fail("unknown launcher must be left alone"))
    assert lifetime.admit(spec()) is None
    assert lifetime.owner_choice(spec(), stop=True) is None


@pytest.mark.parametrize("operation", ["start", "stop", "restart"])
def test_legacy_controls_are_not_blocked_by_an_unreadable_new_record(disk, monkeypatch, operation):
    value = spec()
    monkeypatch.setattr(lifetime, "enrolled", lambda _: False)
    disk["read_error"], disk["write_error"] = True, True
    monkeypatch.setattr(service, "_read", lambda _: ({"instances": 0, "xml": "old"}, value))
    effects = []
    monkeypatch.setattr(service, "_scheduler", lambda op, *a, **k: effects.append(op))
    service.command(operation, value.data_dir)
    assert effects == ([] if operation == "stop" else ["start"])
    assert lifetime.admit(value) is None


def test_host_watcher_adds_no_lifetime_read(disk, monkeypatch):
    from amplifier_web import windows_task_runtime as runtime
    runner = runtime.Runner.__new__(runtime.Runner)
    runner.spec, runner.record = spec(), {}
    monkeypatch.setattr(runtime, "stop_requested", lambda *a, **k: False)
    monkeypatch.setattr(lifetime, "store", lambda *a, **k: pytest.fail("no lifetime watch read"))
    for _ in range(100):
        assert not runner.stop_requested()
    monkeypatch.setattr(runtime, "stop_requested", lambda *a, **k: True)
    assert runner.stop_requested()  # The exact-run signal still works.


@pytest.mark.parametrize("field, bad", [
    ("schema", True), ("ownerSid", "foreign"), ("registration", "b" * 32),
    ("intent", "not-random"), ("manual", 1), ("starts", [100001]),
    ("starts", [1, 2, 3, 4]), ("starts", [True]), ("lastTime", -1),
    ("unexpected", "refused"),
])
def test_closed_record_refuses_changed_fields(disk, field, bad):
    seed(disk)
    value = saved(disk)
    value[field] = bad
    with pytest.raises(ValueError):
        lifetime.validate(value, spec())


def test_duplicate_or_foreign_state_does_not_grant_a_start(disk):
    seed(disk)
    disk["bytes"] = disk["bytes"][:-1] + b', "schema": 1}'
    with pytest.raises(lifetime.Paused):
        lifetime.admit(spec())


def test_main_xml_is_byte_identical_to_main_b7a36633(monkeypatch):
    import hashlib
    old = spec()
    assert not hasattr(old, "repeat_start")
    xml = service.task_xml(old)
    # Computed from the unchanged main encoder at b7a36633, not this branch.
    assert hashlib.sha256(xml.encode()).hexdigest() == "578a188f9995e1a08abf64dfc343a0350bf944b559031a4f3df7db95ab8b5d39"
    assert service.owned_spec(xml, SID) == old
    from amplifier_web import host_dependencies, shared_state, windows_files
    monkeypatch.setattr(service, "_require_python", lambda: None)
    monkeypatch.setattr(service, "_background_python", lambda _: old.python)
    monkeypatch.setattr(host_dependencies, "tool_path", lambda: old.tool_path)
    monkeypatch.setattr(shared_state, "shared_state_home", lambda: old.state_home)
    monkeypatch.setattr(windows_files, "address", lambda value: value)
    for key in service.LAUNCH_ROOTS:
        monkeypatch.delenv(key, raising=False)
    assert not hasattr(service._new_spec(old.data_dir, old.workspace, SID, None), "repeat_start")


@pytest.mark.parametrize("change", ["repeat", "disabled"])
def test_main_reader_refuses_timer_and_disabled_main(change):
    xml = ET.fromstring(service.task_xml(spec()))
    if change == "repeat":
        ET.SubElement(xml.find(service._q("Triggers")), service._q("TimeTrigger"))
    else:
        xml.find(f"{service._q('Settings')}/{service._q('Enabled')}").text = "false"
    with pytest.raises(service.TaskNotConfirmed):
        service.owned_spec(ET.tostring(xml, encoding="unicode"), SID)


def test_launcher_saves_reservation_before_starting_a_child_and_blocks_on_save_failure(disk, monkeypatch):
    from amplifier_web import windows_jobs
    seed(disk)
    value = spec()
    monkeypatch.setattr(service, "_require_python", lambda: None)
    monkeypatch.setattr(service, "_owner", lambda: SID)
    monkeypatch.setattr(service, "_read", lambda _: ({"state": 4, "instances": 1}, value))
    monkeypatch.setattr(service.os, "chdir", lambda _: None)
    monkeypatch.setattr(windows_jobs, "contain_current_host", lambda: None)
    calls = []

    def supervise(_, *, intent):
        before = list(saved(disk)["starts"])
        try:
            lifetime.admit(value, expected=intent)  # The child boundary owns it once.
        except lifetime.Paused:
            return 0
        assert before == []  # Outer entry inspected, never reserved.
        assert saved(disk)["starts"] == [disk["time"]]
        assert saved(disk)["intent"] == intent
        calls.append(intent)
        return 0

    monkeypatch.setattr(service, "_supervise", supervise)
    with pytest.raises(SystemExit) as ended:
        service._run(value.encoded())
    assert ended.value.code == 0 and len(calls) == 1
    disk["write_error"] = True
    from amplifier_web import windows_task_runtime
    monkeypatch.setattr(windows_task_runtime, "record_failure", lambda *a: None)
    with pytest.raises(SystemExit) as ended:
        service._run(value.encoded())
    assert ended.value.code == 0 and len(calls) == 1


def test_owner_stop_while_down_and_internal_maintenance_use_different_paths(disk, monkeypatch):
    value = spec()
    monkeypatch.setattr(service, "_read", lambda _: ({"instances": 0, "xml": "owned"}, value))
    service.command("stop", value.data_dir)
    assert saved(disk)["stopped"] is True
    before = disk["bytes"]
    monkeypatch.setattr(service, "_scheduler", lambda *a, **k: None)
    service.command("start", value.data_dir, internal=True)
    assert disk["bytes"] == before
    service.command("start", value.data_dir)
    assert saved(disk)["stopped"] is False


@pytest.mark.parametrize("why", ["stop", "budget"])
def test_paused_tick_changes_no_record_lock_or_failure_file(disk, monkeypatch, why):
    from amplifier_web import windows_task_runtime
    seed(disk)
    if why == "stop":
        lifetime.owner_choice(spec(), stop=True)
    else:
        for _ in range(3):
            lifetime.admit(spec())
    disk["locks"].clear()
    before, writes = disk["bytes"], len(disk["writes"])
    value = spec()
    monkeypatch.setattr(service, "_require_python", lambda: None)
    monkeypatch.setattr(service, "_owner", lambda: SID)
    monkeypatch.setattr(service, "_read", lambda _: ({"state": 4, "instances": 1}, value))
    monkeypatch.setattr(service.os, "chdir", lambda _: None)
    monkeypatch.setattr(windows_task_runtime, "record_failure", lambda *a: pytest.fail("not a failure"))
    for _ in range(4):
        with pytest.raises(SystemExit) as ended:
            service._run(value.encoded())
        assert ended.value.code == 0
    assert disk["locks"] == [False] * 4
    assert disk["bytes"] == before and len(disk["writes"]) == writes
    assert lifetime.status(value) == (lifetime.STOPPED if why == "stop" else lifetime.BUDGET)


def test_selection_off_reads_and_writes_nothing(monkeypatch):
    monkeypatch.setattr(lifetime, "SELECTED", False)
    monkeypatch.setattr(lifetime, "supported", lambda _: pytest.fail("no capability or disk read"))
    assert not ENROLLMENT_READER(spec())
    assert lifetime.owner_choice(spec(), stop=True) is None
    assert lifetime.admit(spec()) is None
    assert lifetime.status(spec()) is None


def test_enrollment_needs_record_or_helper_and_missing_required_state_is_not_legacy(disk, monkeypatch):
    monkeypatch.setattr(lifetime, "SELECTED", True)
    monkeypatch.setattr(lifetime, "supported", lambda _: True)
    monkeypatch.setattr(service, "_scheduler", lambda *a, **k: {"exists": False})
    assert not ENROLLMENT_READER(spec())
    monkeypatch.setattr(service, "_scheduler", lambda *a, **k: {"exists": True})
    assert ENROLLMENT_READER(spec())
    with pytest.raises(lifetime.Paused):
        lifetime.admit(spec())
    seed(disk)
    monkeypatch.setattr(service, "_scheduler", lambda *a, **k: pytest.fail("saved enrollment persists without helper"))
    assert ENROLLMENT_READER(spec())


def test_child_start_boundary_owns_reservation_once(disk, monkeypatch):
    import asyncio
    from amplifier_web import windows_jobs, windows_task_runtime
    seed(disk)
    intent = lifetime.admit(spec(), reserve=False)
    assert saved(disk)["starts"] == []
    monkeypatch.setattr(windows_task_runtime, "read", lambda _: None)

    class ReachedChild(Exception):
        pass

    async def start(*a, **k):
        assert saved(disk)["starts"] == [disk["time"]]
        raise ReachedChild

    monkeypatch.setattr(windows_jobs.WindowsOwnedProcess, "start", start)
    with pytest.raises(ReachedChild):
        asyncio.run(service._launch_owned_host(spec(), spec().python, None, intent=intent))
    assert saved(disk)["starts"] == [disk["time"]]
    lifetime.owner_choice(spec(), stop=True)
    assert asyncio.run(service._launch_owned_host(spec(), spec().python, None, intent=intent)) == (None, 0, False)


@pytest.mark.parametrize("status", ["prepared", "restoring", "restored"])
def test_fresh_entry_cannot_replay_unfinished_app_handoff(disk, monkeypatch, status):
    from amplifier_web import windows_app_recovery
    monkeypatch.setattr(lifetime, "hold_reason", HOLD_READER)
    monkeypatch.setattr(windows_app_recovery, "read", lambda _: {"status": status, "restart": {"exact": True}})
    seed(disk)
    with pytest.raises(lifetime.Paused, match="finishing an update"):
        lifetime.admit(spec(), reserve=False)