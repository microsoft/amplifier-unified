"""A refresh owns a fresh start only after its new native identity is confirmed.

Portable protocol tests exercise the real adapter, service stop and private
stop matching. Native Scheduler/process qualification remains a separate owner.
"""
from contextlib import contextmanager
import json
from types import SimpleNamespace

import pytest

from amplifier_web import windows_launcher_refresh as refresh
from amplifier_web import windows_service as service
from amplifier_web import windows_task_runtime as runtime


class LaunchBoundary:
    def __init__(self, tmp_path, monkeypatch, delay, *, queued=0):
        self.now, self.delay, self.queued = 0.0, delay, queued
        self.started = self.exited = False
        self.published = False
        self.exit_at = self.owner_change_at = None
        self.start_error = None
        self.native = {}
        self.signals, self.operations = [], []
        self.spec = SimpleNamespace(
            python=str(tmp_path / "tools/amplifier-unified/Scripts/pythonw.exe"),
            data_dir=str(tmp_path / "app"), sid="S-1-5-21-1-2-3-1001",
            tool_path="tools", launch_roots={}, github_access="auto",
            registration_id="a" * 32,
        )
        self.old = {"schema": 1, "registration": self.spec.registration_id,
                    "run": "b" * 32, "pid": 100, "created": "123",
                    "image": r"C:\Python\pythonw.exe", "phase": "stopped"}
        self.new = {**self.old, "run": "c" * 32, "pid": 200,
                    "created": "456", "phase": "starting"}
        self.receipt = self.old
        self.installed = self.spec
        monkeypatch.setattr(service, "_read", lambda home: (self.task(), self.installed))
        monkeypatch.setattr(service, "_scheduler", self.scheduler)
        monkeypatch.setattr(runtime, "read", self.read)
        monkeypatch.setattr(runtime, "publish", self.publish)
        monkeypatch.setattr(runtime, "process", self.process)
        clock = SimpleNamespace(monotonic=lambda: self.now, sleep=self.sleep)
        # Do not replace the process-wide time module used by other owners.
        monkeypatch.setattr(service, "time", clock)
        monkeypatch.setattr(runtime, "time", clock)
        monkeypatch.setattr(refresh, "time", clock)
        self.adapter = refresh.TaskService(tmp_path / "app")

    def advance(self):
        if self.owner_change_at is not None and self.now >= self.owner_change_at:
            self.installed = SimpleNamespace(**{**vars(self.spec), "registration_id": "d" * 32})
        if self.started and self.exit_at is not None and self.now >= self.exit_at:
            self.exited = True
        if (self.started and not self.published and self.delay is not None
                and self.now >= max(self.delay, self.queued)):
            self.receipt = self.new
            self.published = True
        if self.receipt is self.new and runtime.stop_requested(self.spec, self.new):
            self.exited = True

    def sleep(self, seconds):
        self.now += seconds
        self.advance()

    def task(self):
        return {"exists": True, "xml": "unchanged owned task", "state": 4,
                "instances": int(self.started and self.now >= self.queued and not self.exited)}

    def scheduler(self, operation, sid, **kwargs):
        assert sid == self.spec.sid
        self.operations.append(operation)
        if operation == "start":
            assert kwargs == {"previous": "unchanged owned task", "require_stopped": True}
            self.started = True
            self.advance()
            if self.start_error is not None:
                raise self.start_error
        else:
            assert operation == "query"
        return self.task()

    def read(self, spec, name=runtime.RECEIPT):
        assert spec is self.spec
        if name == runtime.RECEIPT:
            return self.receipt
        return next((record for signal, record in reversed(self.signals)
                     if signal == name), None)

    def publish(self, spec, record, name=runtime.RECEIPT):
        assert spec is self.spec and name == runtime.STOP
        self.signals.append((name, dict(record)))

    @contextmanager
    def process(self, pid):
        # The old receipt belongs to an already exited native process. The new
        # process has distinct birth/image identity; no PID reuse is assumed.
        assert pid in (self.old["pid"], self.new["pid"])
        yield None if pid == self.old["pid"] or self.native.get("absent") else {
            **self.new, **self.native,
            "exited": lambda: self.exited or self.native.get("exited", False),
        }


@pytest.mark.parametrize("delay", [0, 20])
def test_fresh_start_waits_for_new_identity_then_rollback_stops_that_host(tmp_path, monkeypatch, delay):
    boundary = LaunchBoundary(tmp_path, monkeypatch, delay=delay)
    boundary.adapter.start()
    assert boundary.receipt is boundary.new
    assert delay <= boundary.now < delay + 0.11
    assert boundary.signals == []

    boundary.adapter.stop()

    assert boundary.signals == [(runtime.STOP, boundary.new)]
    assert boundary.exited and not boundary.adapter.running()
    assert boundary.operations.count("start") == 1
    assert set(boundary.operations) == {"start", "query"}


def test_queued_start_can_have_no_instance_before_its_first_native_receipt(tmp_path, monkeypatch):
    boundary = LaunchBoundary(tmp_path, monkeypatch, delay=20, queued=5)
    boundary.adapter.start()
    assert 20 <= boundary.now < 20.11
    boundary.adapter.stop()
    assert boundary.signals == [(runtime.STOP, boundary.new)]


def test_observed_instance_exit_is_not_adopted_as_another_fresh_start(tmp_path, monkeypatch):
    boundary = LaunchBoundary(tmp_path, monkeypatch, delay=20)
    boundary.exit_at = 1
    with pytest.raises(RuntimeError, match="fresh task stopped or changed"):
        boundary.adapter.start()
    assert 1 <= boundary.now < 1.11 and not boundary.published
    with pytest.raises(RuntimeError, match="identity is not confirmed"):
        boundary.adapter.stop()
    assert boundary.signals == [] and boundary.operations == ["start"]


def test_already_running_task_is_not_claimed_by_refresh_start(tmp_path, monkeypatch):
    boundary = LaunchBoundary(tmp_path, monkeypatch, delay=0)
    boundary.started = True
    boundary.advance()
    with pytest.raises(RuntimeError, match="not stopped"):
        boundary.adapter.start()
    assert boundary.operations == [] and boundary.signals == []


@pytest.mark.parametrize("when", ["before", "during"])
def test_changed_registration_prevents_start_ownership(tmp_path, monkeypatch, when):
    boundary = LaunchBoundary(tmp_path, monkeypatch, delay=20)
    boundary.owner_change_at = 0 if when == "before" else 1
    boundary.advance()
    with pytest.raises(RuntimeError, match="not stopped|fresh task stopped or changed"):
        boundary.adapter.start()
    assert boundary.operations == ([] if when == "before" else ["start"])
    assert boundary.signals == []


@pytest.mark.parametrize("native", [
    {"absent": True}, {"created": "999"}, {"pid": 201},
    {"image": r"C:\Other\pythonw.exe"}, {"exited": True},
])
def test_new_receipt_requires_matching_live_native_process(tmp_path, monkeypatch, native):
    boundary = LaunchBoundary(tmp_path, monkeypatch, delay=0)
    boundary.native = native
    with pytest.raises(RuntimeError, match="native process identity was not confirmed"):
        boundary.adapter.start()
    with pytest.raises(RuntimeError, match="identity is not confirmed"):
        boundary.adapter.stop()
    assert boundary.operations == ["start"] and boundary.signals == []


@pytest.mark.parametrize("queued", [0, 10])
def test_unknown_start_acknowledgement_does_not_retry_or_signal_stale_receipt(tmp_path, monkeypatch, queued):
    boundary = LaunchBoundary(tmp_path, monkeypatch, delay=20, queued=queued)
    boundary.start_error = service.WindowsServiceError("Scheduler outcome may be unknown")
    with pytest.raises(service.WindowsServiceError, match="outcome may be unknown"):
        boundary.adapter.start()
    with pytest.raises(RuntimeError, match="identity is not confirmed"):
        boundary.adapter.stop()
    with pytest.raises(RuntimeError, match="not confirmed|not stopped|pending|reconcile"):
        boundary.adapter.start()
    assert boundary.operations == ["start"] and boundary.signals == []


def test_identity_timeout_keeps_pending_intent_and_refuses_late_receipt(tmp_path, monkeypatch):
    boundary = LaunchBoundary(tmp_path, monkeypatch, delay=None, queued=10)
    monkeypatch.setattr(refresh, "MAX_START_SECONDS", 1)
    with pytest.raises(RuntimeError, match="did not publish its identity"):
        boundary.adapter.start()
    assert 1 <= boundary.now < 1.11
    # A delayed receipt does not retroactively resolve this object's unknown
    # start. Recovery is a separate explicit inspection, never a blind retry.
    boundary.delay = 2
    boundary.sleep(20)
    with pytest.raises(RuntimeError, match="identity is not confirmed"):
        boundary.adapter.stop()
    with pytest.raises(RuntimeError, match="not confirmed|not stopped|pending|reconcile"):
        boundary.adapter.start()
    assert boundary.operations == ["start"] and boundary.signals == []


@pytest.mark.parametrize("change", ["run", "registration"])
def test_rollback_never_follows_a_changed_run_after_confirmed_start(tmp_path, monkeypatch, change):
    boundary = LaunchBoundary(tmp_path, monkeypatch, delay=0)
    boundary.adapter.start()
    if change == "run":
        boundary.receipt = {**boundary.new, "run": "d" * 32}
    else:
        boundary.installed = SimpleNamespace(**{**vars(boundary.spec), "registration_id": "d" * 32})
    with pytest.raises(RuntimeError, match="expected task run changed|task changed"):
        boundary.adapter.stop()
    assert boundary.signals == [] and boundary.adapter._started_run is not None


def test_expected_previous_run_is_never_retargeted_to_the_new_host(tmp_path, monkeypatch):
    boundary = LaunchBoundary(tmp_path, monkeypatch, delay=0)
    boundary.adapter.start()

    with pytest.raises(RuntimeError, match="expected task run changed"):
        boundary.adapter.stop_exact(refresh.run_identity(boundary.old))

    assert boundary.signals == []
    assert boundary.adapter.running() and not boundary.exited


@pytest.mark.parametrize("required", [False, True])
def test_scheduler_start_transports_explicit_stopped_requirement(monkeypatch, required):
    sid, requests = "S-1-5-21-1-2-3-1001", []
    monkeypatch.setattr(service, "_owner", lambda: sid)
    monkeypatch.setattr(service, "_powershell", lambda: "powershell.exe")

    def run(*args, **kwargs):
        requests.append(json.loads(kwargs["input"]))
        return SimpleNamespace(returncode=0, stdout=json.dumps({
            "exists": True, "xml": "owned", "state": 4, "instances": 1,
        }).encode())

    monkeypatch.setattr(service.subprocess, "run", run)
    service._scheduler("start", sid, previous="owned", require_stopped=required)
    assert requests == [{"op": "start", "sid": sid, "name": service.task_name(sid),
                         "previous": "owned", "xml": None, "requireStopped": required}]


@pytest.mark.parametrize("operation", ["query", "create", "replace", "remove", "retire"])
def test_stopped_requirement_is_rejected_for_other_scheduler_operations(monkeypatch, operation):
    sid = "S-1-5-21-1-2-3-1001"
    monkeypatch.setattr(service, "_owner", lambda: sid)
    monkeypatch.setattr(service.subprocess, "run", lambda *a, **kw: pytest.fail("No transport allowed"))
    with pytest.raises(ValueError, match="only for a fresh start"):
        service._scheduler(operation, sid, require_stopped=True)
