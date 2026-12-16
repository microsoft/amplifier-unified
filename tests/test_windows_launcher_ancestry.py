"""Refresh custody distinguishes native process identity from recycled PIDs."""
from contextlib import contextmanager
import importlib.util
import json
import os
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from amplifier_web import windows_launcher_refresh as refresh
from amplifier_web import windows_service as service
from amplifier_web import windows_task_runtime as runtime


class Ancestry:
    def __init__(self, tmp_path, monkeypatch):
        self.host = {"pid": 77, "created": "100", "image": r"C:\Host\pythonw.exe"}
        self.record = dict(self.host)
        self.nodes = {77: self.host,
                      10: {"pid": 10, "created": "300", "image": r"C:\Caller\python.exe"},
                      20: {"pid": 20, "created": "200", "image": r"C:\Parent\python.exe"}}
        self.parents = {10: 20, 20: 77}
        self.running = True
        self.opened, self.closed, self.walked = [], [], []
        self.capabilities = []
        self.active = {}
        spec = SimpleNamespace(python=str(tmp_path / "tools/amplifier-unified/Scripts/pythonw.exe"),
                               tool_path="tools", launch_roots={}, github_access="auto",
                               registration_id="a" * 32)
        monkeypatch.setattr(service, "_read", lambda home: ({"instances": int(self.running)}, spec))
        monkeypatch.setattr(runtime, "read", lambda spec: self.record)
        monkeypatch.setattr(runtime, "process", self.process)
        monkeypatch.setattr(runtime, "parent_pid", self.parent)
        monkeypatch.setattr(refresh, "os", SimpleNamespace(getpid=lambda: 10, path=os.path))
        self.adapter = refresh.TaskService(tmp_path / "app")

    @contextmanager
    def process(self, pid, *, query_only=False):
        self.opened.append(pid)
        self.capabilities.append((pid, query_only))
        self.active[pid] = self.active.get(pid, 0) + 1
        try:
            node = self.nodes.get(pid)
            if isinstance(node, Exception):
                raise node
            identity = None if node is None else dict(node)
            if identity is not None and not query_only:
                identity["exited"] = lambda: node.get("exited", False)
            yield identity
        finally:
            self.active[pid] -= 1
            self.closed.append(pid)

    def parent(self, pid):
        # Neither the host nor already traversed identities may be released
        # while numeric ancestry is consulted.
        assert self.active[77] and self.active[pid]
        self.walked.append(pid)
        result = self.parents.get(pid, 0)
        if isinstance(result, Exception):
            raise result
        return result

    def settled(self):
        assert not any(self.active.values())
        assert sorted(self.opened) == sorted(self.closed)


@pytest.mark.parametrize("relationship", ["same", "child", "grandchild"])
def test_actual_host_and_descendants_still_refuse_refresh_custody(tmp_path, monkeypatch, relationship):
    tree = Ancestry(tmp_path, monkeypatch)
    query = Mock(side_effect=AssertionError("Native descendants need no metadata query"))
    monkeypatch.setattr(runtime, "process_births", query)
    if relationship == "same":
        monkeypatch.setattr(refresh, "os", SimpleNamespace(getpid=lambda: 77))
    elif relationship == "child":
        tree.parents[10] = 77
    assert tree.adapter.inside_host() is True
    query.assert_not_called()
    tree.settled()


def test_recycled_host_pid_cannot_be_ancestor_of_a_caller_born_first(tmp_path, monkeypatch):
    tree = Ancestry(tmp_path, monkeypatch)
    tree.host["created"] = tree.record["created"] = "400"
    # A stale Toolhelp parent field names the later live host's recycled PID.
    # The old PID-only implementation reported True for this impossible edge.
    tree.parents[10] = 77
    assert tree.adapter.inside_host() is False
    assert tree.walked == []
    tree.settled()


def test_verified_ancestor_older_than_host_proves_caller_is_outside(tmp_path, monkeypatch):
    tree = Ancestry(tmp_path, monkeypatch)
    tree.nodes[20]["created"] = "50"
    tree.parents[20] = 77  # Recycled parent field cannot override native birth.
    assert tree.adapter.inside_host() is False
    assert tree.walked == [10]
    assert tree.capabilities == [(77, False), (10, True), (20, True)]
    tree.settled()


@pytest.mark.parametrize("change", ["absent", "created", "image", "exited", "denied"])
def test_unknown_or_stale_host_identity_never_means_outside(tmp_path, monkeypatch, change):
    tree = Ancestry(tmp_path, monkeypatch)
    if change == "absent":
        tree.nodes[77] = None
    elif change == "denied":
        tree.nodes[77] = PermissionError("synthetic native access denial")
    else:
        tree.nodes[77] = {**tree.host, change: {"created": "101", "image": r"C:\Other\pythonw.exe",
                                               "exited": True}[change]}
    with pytest.raises(refresh.Refused, match="ancestry could not be confirmed"):
        tree.adapter.inside_host()
    tree.settled()


@pytest.mark.parametrize("failure", ["missing", "reused", "query_denied", "process_denied"])
def test_unconfirmed_intermediate_parent_keeps_guard_closed(tmp_path, monkeypatch, failure):
    tree = Ancestry(tmp_path, monkeypatch)
    if failure == "missing":
        tree.nodes[20] = None
    elif failure == "reused":
        tree.nodes[20]["created"] = "350"  # Not the original parent of caller300.
    elif failure == "query_denied":
        tree.parents[10] = PermissionError("synthetic snapshot failure")
    else:
        tree.nodes[20] = PermissionError("synthetic native access denial")
    with pytest.raises(refresh.Refused, match="ancestry could not be confirmed"):
        tree.adapter.inside_host()
    tree.settled()


def test_missing_live_host_receipt_is_not_proof_of_outside_custody(tmp_path, monkeypatch):
    tree = Ancestry(tmp_path, monkeypatch)
    tree.record = None
    with pytest.raises(refresh.Refused, match="ancestry could not be confirmed"):
        tree.adapter.inside_host()
    assert tree.opened == []


def test_stopped_task_needs_no_native_ancestry_walk(tmp_path, monkeypatch):
    tree = Ancestry(tmp_path, monkeypatch)
    tree.running = False
    assert tree.adapter.inside_host() is False
    assert tree.opened == []


def test_parentless_caller_is_outside_the_verified_host(tmp_path, monkeypatch):
    tree = Ancestry(tmp_path, monkeypatch)
    tree.parents[10] = 0
    assert tree.adapter.inside_host() is False
    tree.settled()


def test_cycle_is_unknown_and_closes_all_retained_handles(tmp_path, monkeypatch):
    tree = Ancestry(tmp_path, monkeypatch)
    tree.nodes[20]["created"] = "300"
    tree.parents[20] = 10
    with pytest.raises(refresh.Refused, match="ancestry could not be confirmed"):
        tree.adapter.inside_host()
    tree.settled()


def test_long_walk_has_a_fixed_work_bound(tmp_path, monkeypatch):
    tree = Ancestry(tmp_path, monkeypatch)
    tree.nodes[10]["created"] = "10000"
    tree.parents = {10: 1000, **{pid: pid + 1 for pid in range(1000, 1100)}}
    tree.nodes.update({pid: {"pid": pid, "created": str(10000 - pid),
                             "image": r"C:\Ancestor\python.exe"} for pid in range(1000, 1101)})
    with pytest.raises(refresh.Refused, match="ancestry could not be confirmed"):
        tree.adapter.inside_host()
    assert len(tree.walked) == 64
    tree.settled()


def denied_birth_fixture(tmp_path, monkeypatch):
    tree = Ancestry(tmp_path, monkeypatch)
    error = PermissionError(13, "private native error")
    error.winerror = 5
    error.native_operation = "OpenProcess"
    tree.nodes[20] = error
    births = {77: 100, 10: 300, 20: 50}

    def query(pids):
        assert pids == (77, 10, 20)
        assert tree.active[77] and tree.active[10]
        assert not tree.active[20]
        return dict(births)

    monkeypatch.setattr(runtime, "process_births", query)
    return tree, births


def test_access_denied_old_parent_uses_birth_proof_without_following_unpinned_row(tmp_path, monkeypatch):
    tree, _ = denied_birth_fixture(tmp_path, monkeypatch)
    tree.parents[20] = AssertionError("Never walk the inaccessible parent's PID")
    assert tree.adapter.inside_host() is False
    assert tree.walked == [10, 10]  # Same held child's edge, before and after query.
    assert tree.capabilities == [(77, False), (10, True), (20, True)]
    tree.settled()


@pytest.mark.parametrize("pid, created", [
    (20, 90), (20, 100), (20, 200), (20, 350),  # Overlap, peer, descendant, reused PID.
    (77, 80), (77, 120), (10, 280), (10, 320),  # Mismatched held native identities.
])
def test_denied_parent_birth_doubt_keeps_custody_closed(tmp_path, monkeypatch, pid, created):
    tree, births = denied_birth_fixture(tmp_path, monkeypatch)
    births[pid] = created
    with pytest.raises(refresh.Refused) as raised:
        tree.adapter.inside_host()
    assert raised.value.ancestry["operation"] == "checking-parent-birth"
    assert refresh._custody_failure(raised.value)["nativeOperation"] == "OpenProcess"
    tree.settled()


@pytest.mark.parametrize("offset", [-9, 9])
def test_cim_precision_can_match_held_native_birth_without_rounding_away_boundary(
        tmp_path, monkeypatch, offset):
    tree, _ = denied_birth_fixture(tmp_path, monkeypatch)
    tree.host["created"] = tree.record["created"] = str(100 + offset)
    tree.nodes[10]["created"] = str(300 + offset)
    assert tree.adapter.inside_host() is False
    tree.settled()


@pytest.mark.parametrize("change", ["host_exit", "new_run", "changed_parent", "missing_parent"])
def test_birth_proof_rechecks_liveness_run_and_held_parent_edge(tmp_path, monkeypatch, change):
    tree, births = denied_birth_fixture(tmp_path, monkeypatch)

    def query(pids):
        if change == "host_exit":
            tree.host["exited"] = True
        elif change == "new_run":
            tree.record = {**tree.record, "run": "new"}
        else:
            tree.parents[10] = 99 if change == "changed_parent" else ProcessLookupError()
        return births

    monkeypatch.setattr(runtime, "process_births", query)
    with pytest.raises(refresh.Refused) as raised:
        tree.adapter.inside_host()
    assert raised.value.ancestry["operation"] == "rechecking-host"
    tree.settled()


@pytest.mark.parametrize("failure", [TimeoutError, OSError, ValueError])
def test_birth_query_failure_refuses_without_retry(tmp_path, monkeypatch, failure):
    tree, _ = denied_birth_fixture(tmp_path, monkeypatch)
    query = Mock(side_effect=failure("private query detail"))
    monkeypatch.setattr(runtime, "process_births", query)
    with pytest.raises(refresh.Refused) as raised:
        tree.adapter.inside_host()
    query.assert_called_once_with((77, 10, 20))
    assert raised.value.ancestry["operation"] == "querying-parent-birth"
    assert "private query detail" not in json.dumps(refresh._custody_failure(raised.value))
    tree.settled()


@pytest.mark.parametrize("operation, winerror", [
    ("OpenProcess", 87), ("GetProcessTimes", 5), ("QueryFullProcessImageNameW", 5), ("unknown", 5),
])
def test_only_exact_parent_open_access_denial_can_consult_birth_metadata(
        tmp_path, monkeypatch, operation, winerror):
    tree, _ = denied_birth_fixture(tmp_path, monkeypatch)
    tree.nodes[20].native_operation = operation
    tree.nodes[20].winerror = winerror
    query = Mock(side_effect=AssertionError("No metadata query for this failure"))
    monkeypatch.setattr(runtime, "process_births", query)
    with pytest.raises(refresh.Refused):
        tree.adapter.inside_host()
    query.assert_not_called()
    tree.settled()


def fixture_module(monkeypatch):
    path = Path(__file__).parent / "fixtures/windows_launcher_follow_native.py"
    spec = importlib.util.spec_from_file_location("ancestry_native_fixture", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    monkeypatch.setattr(module, "os", SimpleNamespace(getpid=lambda: 10))
    return module


def test_refusal_diagnostic_keeps_only_bounded_identity_metadata(tmp_path, monkeypatch):
    tree = Ancestry(tmp_path, monkeypatch)
    tree.record["environment"] = "not-a-public-fact"
    tree.host["image"] = "x" * 32000
    tree.parents[20] = PermissionError("private error detail")
    report = fixture_module(monkeypatch).ancestry_observation(runtime, object())
    assert report["when"] == "after-refusal" and report["callerPid"] == 10
    assert report["errorType"] == "PermissionError"
    assert [row["pid"] for row in report["chain"]] == [10, 20]
    assert len(report["hostProcess"]["image"]) == 1024
    assert "not-a-public-fact" not in json.dumps(report)
    assert "private error detail" not in json.dumps(report)
    tree.settled()


def test_refusal_diagnostic_stops_at_its_fixed_chain_limit(tmp_path, monkeypatch):
    tree = Ancestry(tmp_path, monkeypatch)
    tree.parents = {10: 1000, **{pid: pid + 1 for pid in range(1000, 1100)}}
    tree.nodes.update({pid: {"pid": pid, "created": str(10000 - pid), "image": "x" * 32000}
                       for pid in range(1000, 1101)})
    report = fixture_module(monkeypatch).ancestry_observation(runtime, object())
    assert report["bounded"] is True and len(report["chain"]) == 32
    assert len(json.dumps(report)) < 40000
    tree.settled()


def automatic_request(tree, monkeypatch):
    # Portable private-file stand-in; actual native ancestry is qualified by
    # the separately retained hosted helper trial.
    monkeypatch.setattr(refresh, "_WINDOWS", False)
    def write_fixture(owner, path, raw):
        # _WINDOWS selects this unit test's ordinary reader/lock setup. The
        # production writer independently knows the real OS and must not be
        # asked to make a Windows private file without an ownership root.
        assert Path(owner) == tree.adapter.home
        assert Path(path).parent == refresh._services(tree.adapter.home)
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        Path(path).write_text(raw, encoding="utf-8")
    monkeypatch.setattr(refresh, "_write", write_fixture)
    request = {"schema": 1, "id": "b" * 32, "status": "open",
               "registration": tree.adapter.registration,
               "target": {"version": "1.2.3", "revision": "c" * 40}}
    refresh.write_json(tree.adapter.home, refresh.REQUEST, request)
    for name in ("stop", "start", "stop_exact"):
        monkeypatch.setattr(tree.adapter, name, Mock(side_effect=AssertionError("No service effects")))
    monkeypatch.setattr(refresh, "_retire_task", Mock(side_effect=AssertionError("No task reissue")))
    monkeypatch.setattr(refresh, "_first_automatic", AsyncMock(side_effect=AssertionError("No preparation")))
    return request


@pytest.mark.parametrize("failure", ["timeout", "uncertain_birth"])
async def test_denied_parent_metadata_failure_leaves_automatic_refresh_effect_free(
        tmp_path, monkeypatch, failure):
    tree, births = denied_birth_fixture(tmp_path, monkeypatch)
    request = automatic_request(tree, monkeypatch)
    if failure == "timeout":
        monkeypatch.setattr(runtime, "process_births", Mock(side_effect=TimeoutError("private detail")))
    else:
        births[20] = 90  # Precision overlaps the host, so no outside proof.
    with pytest.raises(refresh.Refused):
        await refresh.automatic(tree.adapter.home, request["id"], service=tree.adapter)
    record = refresh.read_json(tree.adapter.home, refresh.RECORD)
    assert record["state"] == "settled" and record["result"] == "refused"
    assert record["stoppedApp"] is False and record["attempts"] == 0
    assert not refresh.unfinished(tree.adapter.home)
    assert refresh.read_json(tree.adapter.home, refresh.REQUEST) == request
    assert "private detail" not in json.dumps(record)
    tree.settled()


@pytest.mark.parametrize("failure, operation", [
    ("descendant", "host-descendant"), ("denied", "opening-parent"),
    ("missing", "checking-parent"), ("launcher", "launcher-python"),
])
async def test_automatic_pre_effect_refusal_is_saved_without_service_effects(
        tmp_path, monkeypatch, failure, operation):
    tree = Ancestry(tmp_path, monkeypatch)
    request = automatic_request(tree, monkeypatch)
    if failure == "denied":
        error = PermissionError(13, "private native error text", r"C:\Private\source")
        error.winerror = 5
        tree.nodes[20] = error
    elif failure == "missing":
        tree.nodes[20] = None
    elif failure == "launcher":
        tree.nodes[20]["created"] = "50"
        monkeypatch.setattr(refresh, "sys", SimpleNamespace(prefix=tree.adapter.launcher))
    with pytest.raises(refresh.Refused):
        await refresh.automatic(tree.adapter.home, request["id"], service=tree.adapter)
    record = refresh.read_json(tree.adapter.home, refresh.RECORD)
    assert (record["request"], record["state"], record["result"]) == (request["id"], "settled", "refused")
    assert record["step"] == "checking refresh custody" and record["errorType"] == "Refused"
    assert record["preflightFailure"]["operation"] == operation
    if failure == "denied":
        assert record["preflightFailure"] == {"operation": operation, "processId": 20,
                                               "causeType": "PermissionError", "errno": 13, "winerror": 5}
    assert record["stoppedApp"] is False and record["attempts"] == 0
    assert refresh.read_json(tree.adapter.home, refresh.REQUEST) == request
    assert refresh.read_json(tree.adapter.home, refresh.JOURNAL) is None
    assert "private native error text" not in json.dumps(record)
    assert "Private" not in json.dumps(record)
    tree.settled()


@pytest.mark.parametrize("change", ["closed", "superseded", "registration", "removed"])
async def test_automatic_refusal_cannot_settle_a_changed_request(tmp_path, monkeypatch, change):
    tree = Ancestry(tmp_path, monkeypatch)
    request = automatic_request(tree, monkeypatch)
    replacement = {**request, **{"closed": {"status": "closed"}, "superseded": {"id": "d" * 32},
                               "registration": {"registration": "e" * 32}, "removed": {}}[change]}

    def changed():
        if change == "removed":
            (refresh._services(tree.adapter.home) / refresh.REQUEST).unlink()
        else:
            refresh.write_json(tree.adapter.home, refresh.REQUEST, replacement)
        raise refresh.Refused("Synthetic custody refusal")

    monkeypatch.setattr(tree.adapter, "inside_host", changed)
    with pytest.raises(refresh.Refused):
        await refresh.automatic(tree.adapter.home, request["id"], service=tree.adapter)
    assert refresh.read_json(tree.adapter.home, refresh.RECORD) is None
    assert refresh.read_json(tree.adapter.home, refresh.REQUEST) == (None if change == "removed" else replacement)


@pytest.mark.parametrize("prior", ["ready", "stopped", "waiting", "settled", "journal"])
async def test_automatic_refusal_preserves_existing_recovery_and_terminal_records(tmp_path, monkeypatch, prior):
    tree = Ancestry(tmp_path, monkeypatch)
    request = automatic_request(tree, monkeypatch)
    if prior == "journal":
        refresh.write_json(tree.adapter.home, refresh.JOURNAL, {
            "schema": 1, "prefix": "old", "previous": "previous", "unused": "unused", "pointer": "pointer",
            "old": {}, "entries": {}, "done": False, "registration": tree.adapter.registration})
    else:
        refresh._automatic_record(tree.adapter.home, request, state=prior, result="prior-result",
                                  stoppedApp=prior != "ready", attempts=3)
    paths = [refresh._services(tree.adapter.home) / name for name in (refresh.RECORD, refresh.JOURNAL)]
    before = [path.read_bytes() if path.exists() else None for path in paths]
    with pytest.raises(refresh.Refused):
        await refresh.automatic(tree.adapter.home, request["id"], service=tree.adapter)
    assert [path.read_bytes() if path.exists() else None for path in paths] == before
    tree.settled()


def test_custody_failure_projection_discards_unbounded_and_private_fields():
    error = refresh.Refused("private message")
    error.ancestry = {"operation": "x" * 10000, "processId": 2 ** 32, "path": "private path"}
    error.__cause__ = PermissionError(13, "private cause", "private filename")
    assert refresh._custody_failure(error) == {"operation": "outside-check", "causeType": "PermissionError", "errno": 13}


@pytest.mark.parametrize("outcome", ["stopped", "replaced"])
def test_outside_settle_retries_transient_exited_host_until_settled(tmp_path, monkeypatch, outcome):
    tree = Ancestry(tmp_path, monkeypatch)
    tree.nodes[77] = {**tree.host, "exited": True}
    sleeps = []

    def fake_sleep(seconds):
        sleeps.append(seconds)
        if outcome == "stopped":
            tree.running = False
        else:
            replacement = {"pid": 88, "created": "400", "image": r"C:\Host\pythonw.exe"}
            tree.record = dict(replacement)
            tree.nodes[88] = replacement
            tree.parents[10] = 0

    monkeypatch.setattr(refresh.time, "sleep", fake_sleep)
    refresh._outside(tree.adapter, settle=3.0)
    assert len(sleeps) == 1
    tree.settled()


def test_outside_settle_keeps_fail_closed_on_persistent_mismatch_or_access_denied(tmp_path, monkeypatch):
    tree = Ancestry(tmp_path, monkeypatch)
    tree.nodes[77] = PermissionError("synthetic native access denial")
    sleeps = []
    monkeypatch.setattr(refresh.time, "sleep", sleeps.append)
    with pytest.raises(refresh.Refused) as denied:
        refresh._outside(tree.adapter, settle=3.0)
    assert denied.value.ancestry["operation"] == "opening-host"
    assert not sleeps

    tree.nodes[77] = {**tree.host, "exited": True}
    now = [0.0]
    monkeypatch.setattr(refresh.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(refresh.time, "sleep", lambda s: (sleeps.append(s), now.__setitem__(0, now[0] + s)))
    with pytest.raises(refresh.Refused) as persistent:
        refresh._outside(tree.adapter, settle=0.4)
    assert persistent.value.ancestry["operation"] == "matching-host"
    assert len(sleeps) >= 1
    tree.settled()
