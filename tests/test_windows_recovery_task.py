"""D+ task policy. Native no-child timing belongs to the standard-user journey."""
from contextlib import contextmanager
from dataclasses import replace
import json
from pathlib import Path
from types import SimpleNamespace
import xml.etree.ElementTree as ET

import pytest

from amplifier_web import windows_recovery_task as task, windows_service as service
from amplifier_web import windows_service_lifetime as lifetime

SID = "S-1-5-21-100-200-300-1001"


def main():
    return service.TaskSpec(SID, r"C:\tools\Scripts\pythonw.exe", r"C:\data", r"C:\work",
                            r"C:\state", r"C:\tools", "a" * 32, supervised=True)


def spec():
    return task.RecoverySpec(main().encoded(), "b" * 40, "c" * 32,
                             r"C:\data\updates\a\cccccccccccccccccccccccccccccccc\tools\amplifier-unified\Scripts\pythonw.exe",
                             "2026-11-28T01:02:03+00:00")


def test_exact_task_roundtrip_and_main_unchanged():
    before = service.task_xml(main())
    value = spec()
    assert task.owned(task.task_xml(value), main()) == value
    root = ET.fromstring(task.task_xml(value))
    assert root.findtext(f"{service._q('Settings')}/{service._q('StartWhenAvailable')}") == "false"
    assert root.findtext(f"{service._q('Settings')}/{service._q('WakeToRun')}") == "false"
    timed = root.find(f"{service._q('Triggers')}/{service._q('TimeTrigger')}")
    assert timed.findtext(f"{service._q('Repetition')}/{service._q('Interval')}") == "PT5M"
    assert timed.find(f"{service._q('Repetition')}/{service._q('Duration')}") is None
    assert service.task_xml(main()) == before
    assert task.task_name(SID) not in before


@pytest.mark.parametrize("change", ["interval", "command", "disabled", "extra", "foreign", "metadata"])
def test_colliding_or_edited_task_is_not_adopted(change):
    root = ET.fromstring(task.task_xml(spec()))
    if change == "interval":
        root.find(f".//{service._q('Interval')}").text = "PT1M"
    elif change == "command":
        root.find(f".//{service._q('Command')}").text = r"C:\foreign.exe"
    elif change == "disabled":
        root.find(f"{service._q('Settings')}/{service._q('Enabled')}").text = "false"
    elif change == "extra":
        ET.SubElement(root.find(service._q("Actions")), service._q("Exec"))
    elif change == "metadata":
        root.find(f".//{service._q('Description')}").text = "not ours"
    else:
        with pytest.raises(ValueError):
            task.owned(ET.tostring(root, encoding="unicode"), replace(main(), registration_id="f" * 32))
        return
    with pytest.raises(ValueError):
        task.owned(ET.tostring(root, encoding="unicode"), main())


def test_tick_selection_off_has_no_observation_or_effect(monkeypatch):
    monkeypatch.setattr(lifetime, "SELECTED", False)
    monkeypatch.setattr(task, "live_host", lambda _: pytest.fail("no new read with switch off"))
    monkeypatch.setattr(task.service, "_scheduler", lambda *a, **k: pytest.fail("no registration with switch off"))
    assert task.tick(spec()) == "off"
    assert task.enroll(r"C:\data") == "off"


def test_healthy_tick_has_no_child_no_binding_scan_no_scheduler_and_no_write(monkeypatch):
    monkeypatch.setattr(lifetime, "SELECTED", True)
    monkeypatch.setattr(task, "live_host", lambda _: True)
    monkeypatch.setattr(task, "binding", lambda *a, **k: pytest.fail("not needed for no-effect return"))
    monkeypatch.setattr(task.service, "_scheduler", lambda *a, **k: pytest.fail("no PowerShell healthy child"))
    monkeypatch.setattr(task.subprocess, "Popen", lambda *a, **k: pytest.fail("no child"))
    monkeypatch.setattr(lifetime, "store", lambda *a, **k: pytest.fail("no choice write"))
    assert task.tick(spec()) == "running"


@pytest.fixture
def missing_host(monkeypatch):
    monkeypatch.setattr(lifetime, "SELECTED", True)
    monkeypatch.setattr(task, "live_host", lambda _: False)
    monkeypatch.setattr(task, "binding", lambda *a, **k: True)
    monkeypatch.setattr(task, "query", lambda _: ({"xml": "helper"}, spec()))
    monkeypatch.setattr(lifetime, "admit", lambda actual, **k: "d" * 32)
    monkeypatch.setattr(lifetime, "allowed", lambda *a, **k: True)
    monkeypatch.setattr(lifetime, "hold_reason", lambda _: None)
    monkeypatch.setattr(service, "_read", lambda _: ({"state": 3, "instances": 0, "xml": "main"}, main()))
    calls = []
    monkeypatch.setattr(service, "_scheduler", lambda *a, **k: calls.append((a, k)) or {})
    monkeypatch.setattr(service, "command", lambda *a, **k: pytest.fail("tick must never use public Start"))
    return calls


def test_absent_host_requests_main_only_and_spends_no_reservation(missing_host, monkeypatch):
    seen = []
    monkeypatch.setattr(lifetime, "admit", lambda value, **k: seen.append(k) or "d" * 32)
    assert task.tick(spec()) == "requested"
    assert seen == [{"reserve": False}]
    assert missing_host == [(("start", SID), {"previous": "main"})]


@pytest.mark.parametrize("state,instances", [(4, 1), (2, 0), (0, 0), (1, 0), (3, 1)])
def test_starting_queued_unknown_disabled_and_instances_get_no_run(missing_host, monkeypatch, state, instances):
    monkeypatch.setattr(service, "_read", lambda _: ({"state": state, "instances": instances}, main()))
    assert task.tick(spec()) == "no-request" and missing_host == []


@pytest.mark.parametrize("fault", ["stale", "old", "later-stop", "hold", "read-error", "budget"])
def test_tick_conservative_refusal(missing_host, monkeypatch, fault):
    if fault in {"stale", "old"}:
        monkeypatch.setattr(task, "binding", lambda *a, **k: None)
    elif fault == "later-stop":
        monkeypatch.setattr(lifetime, "allowed", lambda *a, **k: False)
    elif fault == "hold":
        monkeypatch.setattr(lifetime, "hold_reason", lambda _: "an update is finishing")
    elif fault == "read-error":
        monkeypatch.setattr(task, "query", lambda _: (_ for _ in ()).throw(OSError()))
    else:
        monkeypatch.setattr(lifetime, "admit", lambda *a, **k: (_ for _ in ()).throw(lifetime.Paused()))
    assert task.tick(spec()) in {"unavailable", "held", "paused"}
    assert not missing_host


def test_old_launcher_fails_actual_file_capability(tmp_path, monkeypatch):
    stable, app = tmp_path / "stable", tmp_path / "app"
    for root in (stable, app):
        (root / "amplifier_web").mkdir(parents=True)
    from amplifier_web import windows_launcher_files
    monkeypatch.setattr(windows_launcher_files, "_site", lambda prefix:
                        (stable if str(prefix) == str(Path(main().python).parent.parent) else app, None))
    for name in task.CAPABILITY:
        (app / "amplifier_web" / name).write_text("new code")
    assert task.capable(main(), tmp_path / "app-prefix") is False
    for name in task.CAPABILITY:
        (stable / "amplifier_web" / name).write_text("new code")
    assert task.capable(main(), tmp_path / "app-prefix") is True
    (stable / "amplifier_web/windows_service.py").write_text("old code")
    assert task.capable(main(), tmp_path / "app-prefix") is False


def test_retarget_rechecks_owned_definition_and_readback(monkeypatch):
    current = {"spec": spec(), "xml": "old", "instances": 0}
    monkeypatch.setattr(task, "query", lambda _: (dict(current), current["spec"]))
    effects = []
    desired = replace(spec(), generation="d" * 32)

    def scheduler(op, sid, **kw):
        effects.append((op, kw))
        current["spec"] = desired
        return {"exists": True}

    monkeypatch.setattr(service, "_scheduler", scheduler)
    task.ensure(main(), desired)
    assert effects[0][0] == "replace" and effects[0][1]["previous"] == "old"
    task.ensure(main(), desired)
    assert len(effects) == 1


def test_unknown_create_outcome_is_not_replayed(monkeypatch):
    monkeypatch.setattr(task, "query", lambda _: ({"exists": False}, None))
    calls = []
    def unknown(*a, **k):
        calls.append(a)
        raise TimeoutError("uncertain create")
    monkeypatch.setattr(service, "_scheduler", unknown)
    with pytest.raises(TimeoutError):
        task.ensure(main(), spec())
    assert len(calls) == 1


def test_missing_registration_readback_is_a_failure_not_another_create(monkeypatch):
    monkeypatch.setattr(task, "query", lambda _: ({"exists": False}, None))
    effects = []
    monkeypatch.setattr(service, "_scheduler", lambda *a, **k: effects.append(a) or {"exists": True})
    with pytest.raises(ValueError, match="could not be confirmed"):
        task.ensure(main(), spec())
    assert len(effects) == 1


def test_unsupported_or_failed_enrollment_never_fails_start(monkeypatch):
    monkeypatch.setattr(lifetime, "SELECTED", True)
    monkeypatch.setattr(task, "os", SimpleNamespace(name="nt", getpid=lambda: 123))
    monkeypatch.setattr(service, "update_owner", lambda _: main())
    monkeypatch.setattr(task, "capable", lambda *a: False)
    monkeypatch.setattr(task, "ensure", lambda *a: pytest.fail("old launcher enrolled"))
    assert task.enroll(main().data_dir) == "unavailable"


@pytest.mark.parametrize("fault", [None, "pointer", "pending", "old", "missing-python"])
def test_binding_requires_exact_accepted_generation_and_stable_capability(tmp_path, monkeypatch, fault):
    from amplifier_web import application_generations as generations, windows_app_recovery
    prefix = tmp_path / "generation"
    (prefix / "Scripts").mkdir(parents=True)
    (prefix / "Scripts/pythonw.exe").write_bytes(b"synthetic")
    reference = spec()
    monkeypatch.setattr(task, "PureWindowsPath", Path)
    # Preserve the real Windows-shaped payload validation, then substitute only
    # its interpreted path for this portable accepted-binding test.
    value = SimpleNamespace(main=main().encoded(), revision=reference.revision,
                            generation=reference.generation, python=str(prefix / "Scripts/pythonw.exe"))
    selected = {"prefix": prefix, "revision": value.revision, "generation": value.generation}
    monkeypatch.setattr(generations, "active", lambda _: {
        **selected, **({"generation": "d" * 32} if fault == "pointer" else {})})
    monkeypatch.setattr(windows_app_recovery, "read", lambda _: {
        "status": "prepared" if fault == "pending" else "acknowledged",
        "restart": {"target": {"revision": value.revision, "generation": value.generation}}})
    monkeypatch.setattr(task, "capable", lambda *a: fault != "old")
    if fault == "missing-python":
        (prefix / "Scripts/pythonw.exe").unlink()
    assert bool(task.binding(value)) == (fault is None)


def test_switch_off_enrollment_cannot_register_second_task(monkeypatch):
    monkeypatch.setattr(lifetime, "SELECTED", False)
    monkeypatch.setattr(service, "update_owner", lambda _: pytest.fail("off did work"))
    monkeypatch.setattr(task, "ensure", lambda *a: pytest.fail("off registered task"))
    assert task.enroll("synthetic") == "off"


@pytest.fixture
def accepted_host(monkeypatch):
    from pathlib import PureWindowsPath
    from amplifier_web import application_generations, windows_task_runtime
    monkeypatch.setattr(lifetime, "SELECTED", True)
    monkeypatch.setattr(task, "os", SimpleNamespace(name="nt", getpid=lambda: 123))
    monkeypatch.setattr(service, "update_owner", lambda _: main())
    monkeypatch.setattr(task, "capable", lambda *a: True)
    monkeypatch.setattr(lifetime, "hold_reason", lambda _: None)
    monkeypatch.setattr(windows_task_runtime, "read", lambda _: {"pid": 123, "phase": "listening"})
    monkeypatch.setattr(application_generations, "active", lambda _: {
        "prefix": PureWindowsPath(spec().python).parent.parent,
        "revision": spec().revision, "generation": spec().generation})
    monkeypatch.setattr(task, "binding", lambda *a, **k: True)
    monkeypatch.setattr(task, "query", lambda _: ({"exists": False}, None))
    records, effects = {}, []

    @contextmanager
    def store(_):
        yield SimpleNamespace()

    def read(*a):
        if "value" not in records:
            raise FileNotFoundError()
        return records["value"]

    monkeypatch.setattr(lifetime, "store", store)
    monkeypatch.setattr(lifetime, "read", read)
    monkeypatch.setattr(lifetime, "write", lambda p, s, v: records.update(value=v))
    monkeypatch.setattr(task, "ensure", lambda *a: effects.append("register"))
    return records, effects


def test_accepted_host_enrolls_once_without_resetting_later_stop(accepted_host):
    records, effects = accepted_host
    assert task.enroll(main().data_dir) == "available"
    assert effects == ["register"] and records["value"]["enrolled"] is True
    records["value"]["stopped"] = True
    assert task.enroll(main().data_dir) == "stopped"
    assert effects == ["register"] and records["value"]["stopped"] is True


def test_old_launcher_is_never_enrolled_even_with_accepted_host(accepted_host, monkeypatch):
    records, effects = accepted_host
    monkeypatch.setattr(task, "capable", lambda *a: False)
    assert task.enroll(main().data_dir) == "unavailable"
    assert effects == [] and records == {}


def test_switch_off_never_registers_even_with_accepted_host(accepted_host, monkeypatch):
    records, effects = accepted_host
    monkeypatch.setattr(lifetime, "SELECTED", False)
    assert task.enroll(main().data_dir) == "off"
    assert effects == [] and records == {}


def test_registration_failure_keeps_initial_enrollment_state_absent(accepted_host, monkeypatch):
    records, effects = accepted_host
    monkeypatch.setattr(task, "ensure", lambda *a: (_ for _ in ()).throw(OSError()))
    assert task.enroll(main().data_dir) == "unavailable"
    assert records == {}


def test_unfinished_refresh_cannot_enroll_even_after_capable_files_are_copied(accepted_host, monkeypatch):
    records, effects = accepted_host
    monkeypatch.setattr(lifetime, "hold_reason", lambda _: "An update is finishing.")
    assert task.enroll(main().data_dir) == "unavailable"
    assert effects == [] and records == {}