"""A spent root claim keeps only its real descendants' pause dependency."""
from types import SimpleNamespace

import pytest

from amplifier_foundation.session import SharedSessionStore, SessionBusyError
from amplifier_web import execution_suspension as saved
from test_execution_suspension import BINDING, _paused_record


def child(parent, identity, workspace, state="completed"):
    record = {**_paused_record(identity), "kind": "child", "state": state,
              "workspace": str(workspace), "delegation": {
                  "parent_session_id": parent, "child_session_id": identity,
                  "tool_call_id": "call-" + identity}}
    record.pop("envelope")
    return record


def reference(record):
    return {key: record[key] for key in ("sessionId", "workspace", "delegation")}


@pytest.fixture
def tree(tmp_path):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    root = {**_paused_record(), "state": "claimed"}
    leaf = child("native", "child", workspace)
    root["children"] = [reference(leaf)]
    for record in (root, leaf):
        saved.save(tmp_path, record["sessionId"], record, lambda: None)
    held = SharedSessionStore(workspace, "native").acquire(app="new-owner")
    requests = []

    async def request_pause(epoch):
        requests.append(epoch)

    runtime = SimpleNamespace(stop_requested=False, pause_epoch=None, suspended=None,
        generation={"id": "new-generation"}, closed=False, pause_supported=lambda: True,
        request_pause=request_pause)
    owner = saved.Suspension(tmp_path, SimpleNamespace(session_id="native"), runtime,
        binding=BINDING, interruption_revision=lambda: 2,
        check_writer=held.check, checkpoint=None)
    try:
        yield SimpleNamespace(home=tmp_path, workspace=workspace, root=root, child=leaf,
                              held=held, owner=owner, requests=requests)
    finally:
        held.release()


@pytest.mark.parametrize("terminal", ["completed", "cancelled"])
async def test_terminal_child_chain_allows_new_pause_without_rewriting_children(tree, terminal):
    leaf = child("child", "grandchild", tree.workspace, terminal)
    middle = {**tree.child, "state": terminal, "children": [reference(leaf)]}
    for record in (middle, leaf):
        saved.save(tree.home, record["sessionId"], record, tree.held.check)
    before = {identity: saved.path(tree.home, identity).read_bytes()
              for identity in ("child", "grandchild")}
    result = await tree.owner.request("fresh-pause")
    assert result["epoch"] == "fresh-pause" and result["state"] == "requested"
    assert tree.requests == ["fresh-pause"]
    assert saved.read(tree.home, "native")["children"] == []
    assert before == {identity: saved.path(tree.home, identity).read_bytes() for identity in before}


@pytest.mark.parametrize("state", ["requested", "checkpointed", "paused", "claimed"])
async def test_retained_child_refuses_new_pause_without_replay_or_record_changes(tree, state):
    saved.save(tree.home, "child", {**tree.child, "state": state}, tree.held.check)
    before = {identity: saved.path(tree.home, identity).read_bytes() for identity in ("native", "child")}
    with pytest.raises(ValueError, match="Earlier delegated work"):
        await tree.owner.request("fresh-pause")
    assert not tree.requests
    assert before == {identity: saved.path(tree.home, identity).read_bytes() for identity in before}


@pytest.mark.parametrize("missing", [False, True])
def test_missing_or_terminal_child_needs_its_native_writer(tree, missing):
    if missing:
        saved.path(tree.home, "child").unlink()
    held = SharedSessionStore(tree.workspace, "child").acquire(app="old-child")
    try:
        with pytest.raises(SessionBusyError):
            saved.children_settled(tree.home, tree.root, tree.held.check)
    finally:
        held.release()
    assert saved.children_settled(tree.home, tree.root, tree.held.check)
    assert saved.read(tree.home, "native") == tree.root
    assert saved.read(tree.home, "child") == (None if missing else tree.child)


@pytest.mark.parametrize("field", ["epoch", "runtime", "interruptionRevision", "delegation", "workspace"])
def test_child_with_changed_pause_binding_refuses_settlement(tree, field):
    changes = {"epoch": "other-pause", "runtime": {**BINDING, "generation": "f" * 32},
               "interruptionRevision": 3,
               "delegation": {**tree.child["delegation"], "tool_call_id": "another-call"},
               "workspace": str(tree.home)}
    saved.save(tree.home, "child", {**tree.child, field: changes[field]}, tree.held.check)
    with pytest.raises(ValueError, match="no longer belongs"):
        saved.children_settled(tree.home, tree.root, tree.held.check)
    assert saved.read(tree.home, "native") == tree.root


@pytest.mark.parametrize("identity", ["native", "child"])
def test_changed_record_during_inspection_refuses_settlement(tree, monkeypatch, identity):
    original = saved.read
    reads = 0

    def changed(home, current):
        nonlocal reads
        record = original(home, current)
        if current == identity:
            reads += 1
            if reads > 1:
                return {**record, "revision": record["revision"] + 1}
        return record

    monkeypatch.setattr(saved, "read", changed)
    with pytest.raises(ValueError, match="changed during inspection"):
        saved.children_settled(tree.home, tree.root, tree.held.check)
    # Every acquired child handle was released even on refusal.
    held = SharedSessionStore(tree.workspace, "child").acquire(app="after-inspection")
    held.release()


@pytest.mark.parametrize("state", ["paused", "claimed"])
async def test_terminal_child_keeps_retained_grandchild_until_existing_cancel_settles_it(tree, state):
    leaf = child("child", "grandchild", tree.workspace, state)
    middle = {**tree.child, "children": [reference(leaf)]}
    for record in (middle, leaf):
        saved.save(tree.home, record["sessionId"], record, tree.held.check)
    assert not saved.children_settled(tree.home, tree.root, tree.held.check)
    assert saved.read(tree.home, "grandchild") == leaf
    assert await saved.cancel_saved_children(tree.home, "native", tree.held.check)
    assert saved.read(tree.home, "grandchild")["state"] == "cancelled"
    assert saved.read(tree.home, "child") == middle
    assert saved.children_settled(tree.home, tree.root, tree.held.check)
    await tree.owner.request("fresh-pause")
    assert tree.requests == ["fresh-pause"]


def test_settlement_reads_only_recorded_descendants(tree, monkeypatch):
    unrelated = saved.path(tree.home, "unrelated")
    unrelated.parent.mkdir()
    unrelated.write_text("{malformed unrelated control state")
    original = saved.read
    identities = set()

    def observed(home, identity):
        assert identity in {"native", "child"}
        identities.add(identity)
        return original(home, identity)

    monkeypatch.setattr(saved, "read", observed)
    assert saved.children_settled(tree.home, tree.root, tree.held.check)
    assert identities == {"native", "child"}
