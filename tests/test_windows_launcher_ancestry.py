"""Refresh custody distinguishes native process identity from recycled PIDs."""
from contextlib import contextmanager
import importlib.util
import json
from pathlib import Path
from types import SimpleNamespace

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
        self.active = {}
        spec = SimpleNamespace(python=str(tmp_path / "tools/amplifier-unified/Scripts/pythonw.exe"),
                               tool_path="tools", launch_roots={}, github_access="auto",
                               registration_id="a" * 32)
        monkeypatch.setattr(service, "_read", lambda home: ({"instances": int(self.running)}, spec))
        monkeypatch.setattr(runtime, "read", lambda spec: self.record)
        monkeypatch.setattr(runtime, "process", self.process)
        monkeypatch.setattr(runtime, "parent_pid", self.parent)
        monkeypatch.setattr(refresh, "os", SimpleNamespace(getpid=lambda: 10))
        self.adapter = refresh.TaskService(tmp_path / "app")

    @contextmanager
    def process(self, pid):
        self.opened.append(pid)
        self.active[pid] = self.active.get(pid, 0) + 1
        try:
            node = self.nodes.get(pid)
            if isinstance(node, Exception):
                raise node
            yield None if node is None else {**node, "exited": lambda: node.get("exited", False)}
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
    if relationship == "same":
        monkeypatch.setattr(refresh, "os", SimpleNamespace(getpid=lambda: 77))
    elif relationship == "child":
        tree.parents[10] = 77
    assert tree.adapter.inside_host() is True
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
