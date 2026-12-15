import asyncio
import copy
import json
import os
from pathlib import Path
import sys
import sqlite3

import pytest

from amplifier_web.smart_tools import SmartToolsManager, _inside, _install_environment, _manifest, _repository, configuration_key

FIXTURE = Path(__file__).parent / "fixtures" / "mcp_unfamiliar_server.py"


class Service:
    def __init__(self, path, state=None):
        self.data_dir = path
        self.state = state or {}
        self.lock = asyncio.Lock()
        self.published = []
        self.db = sqlite3.connect(":memory:")

    def _publish_changes(self, *, sessions=(), globals=()):
        assert not sessions
        assert set(globals) <= {'smartTools'}
        self._publish()

    def _publish(self):
        self.published.append(copy.deepcopy(self.state))
        self.db.commit()


@pytest.fixture
async def manager(tmp_path):
    instance = SmartToolsManager(Service(tmp_path))
    yield instance
    await instance.close()


async def register(manager, tmp_path, **overrides):
    return await manager.configure({
        "id": "board", "name": "Unfamiliar board", "command": sys.executable,
        "args": [str(FIXTURE), str(tmp_path / "board-value")], **overrides,
    })


async def test_unfamiliar_server_shared_user_agent_calls_and_app_resource(manager, tmp_path):
    await register(manager, tmp_path)
    connected = await manager.connect("board")
    assert connected["status"] == "connected"
    assert connected["uiCapable"]
    assert connected["protocolVersion"]
    assert "Read the latest revision" in connected["instructions"]
    assert connected["instructionsTruncated"] is False
    assert "board_set" in [item["name"] for item in await manager.list_tools("board")]
    await manager.command("smartTools.call", {"id": "board", "name": "board_set", "arguments": {"value": "From the user"}}, "human", origin="ui")
    result = await manager.command("smartTools.call", {"id": "board", "name": "board_set", "arguments": {"value": "From the agent"}}, "agent", origin="agent")
    assert result["structuredContent"]["value"] == "From the agent"
    assert (tmp_path / "board-value").read_text() == "From the agent"
    assert manager.state["operations"][-1]["arguments"] == {"value": "From the agent"}
    assert manager.state["operations"][-1]["target"] == {"id": "board", "name": "board_set"}
    assert manager.operation("agent")["configuration"] == configuration_key(connected)
    app = await manager.read_app("board", "ui://board/main")
    assert "Shared board" in app["html"]
    assert app["csp"] == {"resourceDomains": ["https://example.com"]}
    assert "view_only" in app["tools"] and "model_only" not in app["tools"]
    assert manager.service.published


async def test_visibility_and_schema_checked_before_the_tool_runs(manager, tmp_path):
    await register(manager, tmp_path)
    await manager.connect("board")
    with pytest.raises(ValueError, match="not available"):
        await manager.call_tool("board", "view_only", {}, origin="agent")
    with pytest.raises(ValueError, match="not available"):
        await manager.call_tool("board", "model_only", {}, origin="app")
    with pytest.raises(ValueError, match="not available"):
        await manager.call_tool("board", "board_set", {"value": "no"}, origin="app", allowed_tools=["view_only"])
    with pytest.raises(ValueError, match="schema"):
        await manager.call_tool("board", "board_set", {"value": 7})
    assert not (tmp_path / "board-value").exists()
    assert (await manager.call_tool("board", "view_only", {}, origin="app"))["structuredContent"] == {"view": "compact"}


async def test_only_explicit_environment_references_are_passed_and_values_redacted(manager, tmp_path, monkeypatch):
    monkeypatch.setenv("SMART_TEST_TOKEN", "do-not-print-this-secret")
    monkeypatch.setenv("UNRELATED_PRIVATE_KEY", "unrelated-secret")
    await register(manager, tmp_path, env={"EXPLICIT_TOKEN": "SMART_TEST_TOKEN"})
    await manager.connect("board")
    result = await manager.command("smartTools.call", {"id": "board", "name": "environment"}, "env")
    assert result["structuredContent"] == {"explicit": "[redacted]", "unrelated": None}
    assert "do-not-print-this-secret" not in json.dumps(manager.service.state)
    assert "unrelated-secret" not in json.dumps(manager.service.state)
    with pytest.raises(ValueError, match="variable names"):
        await register(manager, tmp_path, env={"EXPLICIT_TOKEN": "paste-your-secret-here"})


async def test_missing_environment_is_explained_without_starting_server(manager, tmp_path, monkeypatch):
    monkeypatch.delenv("MISSING_SMART_TEST_TOKEN", raising=False)
    await register(manager, tmp_path, env={"EXPLICIT_TOKEN": "MISSING_SMART_TEST_TOKEN"})
    with pytest.raises(ValueError, match="MISSING_SMART_TEST_TOKEN is not set"):
        await manager.connect("board")
    assert not manager.connections


async def test_unadvertised_and_wrong_mime_resources_are_rejected(manager, tmp_path):
    await register(manager, tmp_path)
    await manager.connect("board")
    with pytest.raises(ValueError, match="not advertised"):
        await manager.read_app("board", "ui://other-server/main")
    with pytest.raises(ValueError, match="not advertised"):
        await manager.read_app("board", "file:///etc/passwd")
    with pytest.raises(ValueError, match="HTML resource"):
        await manager.read_app("board", "ui://board/wrong-mime")


async def test_standard_resources_are_bounded_and_configuration_bound(manager, tmp_path):
    import base64
    await register(manager, tmp_path)
    connected = await manager.connect("board")
    key = configuration_key(connected)
    templates = await manager.resource_request("board", "templates", expected_configuration=key)
    assert any(row["uriTemplate"] == "board://retained/{identity}" for row in templates["resourceTemplates"])
    listed = await manager.resource_request("board", "list")
    assert any(row["uri"] == "ui://board/main" for row in listed["resources"])
    result = await manager.command("smartTools.readResource", {"id":"board", "uri":"board://retained/one"}, "media", origin="agent")
    assert base64.b64decode(result["contents"][0]["blob"]) == b"retained media"
    assert manager.operation("media")["configuration"] == key
    with pytest.raises(ValueError, match="too large"):
        await manager.resource_request("board", "read", uri="board://retained/large")
    for uri in ("relative/file", "https://user:secret@example.com/file", "board://bad\nuri"):
        with pytest.raises(ValueError, match="resource URI|Resource URIs"):
            await manager.resource_request("board", "read", uri=uri)
    with pytest.raises(ValueError, match="settings changed"):
        await manager.resource_request("board", "read", uri="board://retained/one", expected_configuration="old")


async def test_resource_read_rejects_connection_replaced_during_read(manager, tmp_path):
    await register(manager, tmp_path)
    await manager.connect("board")
    connection = manager.connections["board"]
    original = connection.request
    async def changed(*args, **kwargs):
        result = await original(*args, **kwargs)
        manager.state["servers"][0]["args"].append("replacement")
        return result
    connection.request = changed
    with pytest.raises(ValueError, match="changed while reading"):
        await manager.resource_request("board", "read", uri="board://retained/one")


async def test_failures_and_restarts_leave_visible_receipts_without_replaying(manager, tmp_path):
    await register(manager, tmp_path)
    await manager.connect("board")
    await manager.command("smartTools.call", {"id": "board", "name": "failing"}, "bad")
    operation = manager.state["operations"][-1]
    assert operation["status"] == "failed"
    assert "failing" in operation["error"]
    manager.state["operations"].append({"id": "inflight", "status": "running"})
    state = copy.deepcopy(manager.service.state)
    restored = SmartToolsManager(Service(tmp_path / "restart", state))
    try:
        assert restored.state["servers"][0]["status"] == "disconnected"
        assert restored.state["operations"][-1]["status"] == "interrupted"
        assert "not replayed" in restored.state["operations"][-1]["error"]
        assert not restored.connections
    finally:
        await restored.close()


async def test_disconnect_stops_transport_and_configuration_refreshes_schema(manager, tmp_path):
    await register(manager, tmp_path)
    await manager.connect("board")
    original = manager.connections["board"]
    await register(manager, tmp_path, name="Reconfigured")
    assert original.task.done()
    assert manager.state["servers"][0]["tools"] == []
    with pytest.raises(ValueError, match="Connect this tool"):
        await manager.call_tool("board", "board_set", {"value": "no"})


async def test_configuration_change_waits_for_connect_and_old_canvas_cannot_use_new_server(manager, tmp_path):
    await register(manager, tmp_path)
    key = configuration_key(manager.state["servers"][0])
    await asyncio.gather(manager.connect("board"), register(manager, tmp_path, args=[str(FIXTURE), str(tmp_path / "different-board")]))
    assert manager.state["servers"][0]["status"] == "disconnected"
    assert not manager.connections
    await manager.connect("board")
    with pytest.raises(ValueError, match="settings changed"):
        await manager.call_tool("board", "board_set", {"value": "wrong board"}, expected_configuration=key)
    assert not (tmp_path / "different-board").exists()


class EntryTimeout:
    """Control one real asyncio deadline, not the SDK, transport or outcome.

    Delaying this one deadline until witnessed server entry isolates post-send
    timeout handling. This test makes no 50 ms performance claim. The test's
    separate watchdog bounds missing-entry/setup failures.
    """
    owner = None
    timer = None

    def __getattr__(self, name):
        return getattr(asyncio, name)

    def timeout(self, seconds):
        if asyncio.current_task() is not self.owner:
            return asyncio.timeout(seconds)
        assert seconds == .05 and self.timer is None
        self.timer = asyncio.timeout(None)
        return self.timer


async def gated_slow(manager, tmp_path):
    board, gate = tmp_path / "board-value", tmp_path / "release-slow"
    entries = board.with_name(board.name + ".slow-entries")
    await register(manager, tmp_path, args=[str(FIXTURE), str(board), "--slow-gate", str(gate)])
    await manager.connect("board")
    return board, gate, entries


async def slow_entered(board, entries, task):
    async with asyncio.timeout(5):
        while not (entries.is_file() and entries.read_text() == "entered\n"):
            if task.done():
                pytest.fail(f"Slow request ended before its entry witness: {task!r}")
            await asyncio.sleep(.01)
    assert board.read_text() == "started"


async def test_timeout_has_terminal_receipt_and_never_replays_work(manager, tmp_path, monkeypatch):
    from amplifier_module_tool_mcp import interaction
    board, _, entries = await gated_slow(manager, tmp_path)
    clock = EntryTimeout()
    # Patch this module's namespace only, not the process-wide asyncio module.
    monkeypatch.setattr(interaction, "asyncio", clock)
    args = {"id": "board", "name": "slow", "timeoutSeconds": .05}
    task = asyncio.create_task(manager.command("smartTools.call", args, "slow"))
    clock.owner = task
    try:
        await slow_entered(board, entries, task)
        assert clock.timer is not None and not clock.timer.expired()
        before = board.stat().st_mtime_ns
        clock.timer.reschedule(asyncio.get_running_loop().time())
        await asyncio.wait_for(task, 5)
        assert clock.timer.expired()
        receipt = manager.operation("slow")
        assert receipt["status"] == "failed"
        assert "timed out" in receipt["error"].lower()
        assert "unconfirmed" in receipt["error"] and "not replayed" in receipt["error"]
        await manager.disconnect("board")
        assert board.stat().st_mtime_ns == before and board.read_text() == "started"
        await manager.connect("board")
        with pytest.raises(ValueError, match="receipt"):
            await manager.command("smartTools.call", args, "slow")
        # A fresh read-only round trip proves the replacement connection is
        # usable, without resending the uncertain operation.
        await manager.call_tool("board", "view_only", {}, origin="app")
        assert manager.operation("slow") == receipt
        assert board.stat().st_mtime_ns == before and board.read_text() == "started"
        assert entries.read_text() == "entered\n"
    finally:
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await manager.disconnect("board")


async def test_queued_timeout_before_send_never_executes_after_lane_drains(manager, tmp_path, monkeypatch):
    board, gate, entries = await gated_slow(manager, tmp_path)
    connection = manager.connections["board"]
    # This checks the shared owner's actual queued request path, separate from
    # interactive invoke's post-send deadline above. No queue/SDK stand-in.
    queued, calls = [], []
    original_put, original_before = connection.queue.put_nowait, connection.before_request
    def put(request):
        queued.append(request)
        return original_put(request)
    async def before_request(client, method, args, kwargs):
        calls.append((method, args[0] if args else None))
        if original_before:
            await original_before(client, method, args, kwargs)
    def assert_tool_calls(expected):
        # The shared owner revalidates catalogs for host request hooks or an
        # expired/zero-TTL entry. Classify list_tools explicitly, not as an effect
        # or an arbitrary ignored call; every tool invocation must match.
        assert all(method == "call_tool" or (method, name) == ("list_tools", None)
                   for method, name in calls), calls
        assert [name for method, name in calls if method == "call_tool"] == expected
    monkeypatch.setattr(connection.queue, "put_nowait", put)
    monkeypatch.setattr(connection, "before_request", before_request)
    first = asyncio.create_task(connection.request("call_tool", "slow", {}, timeout=10))
    try:
        await slow_entered(board, entries, first)
        assert len(queued) == 1 and queued[0].started
        with pytest.raises(ValueError, match="timed out"):
            await connection.request("call_tool", "board_set", {"value": "must-not-run"}, timeout=0)
        refused = queued[-1]
        assert len(queued) == 2 and not refused.started and refused.future.cancelled()
        assert refused.args == ("board_set", {"value": "must-not-run"})
        assert connection.is_connected and board.read_text() == "started"
        assert_tool_calls(["slow"])
        gate.write_text("release")
        result = await asyncio.wait_for(first, 5)
        assert result["content"][0]["text"] == "finished"
        # A later request through the SAME queue proves it passed the expired
        # item; an empty queue alone would not prove absence of a dispatched call.
        await connection.request("call_tool", "view_only", {}, timeout=5)
        assert len(queued) == 3
        assert queued[0].args == ("slow", {}) and queued[0].started
        assert queued[2].args == ("view_only", {}) and queued[2].started
        assert not refused.started and refused.future.cancelled()
        assert_tool_calls(["slow", "view_only"])
        assert board.read_text() == "finished" and entries.read_text() == "entered\n"
        before = board.stat().st_mtime_ns
        await manager.disconnect("board")
        await manager.connect("board")
        await manager.call_tool("board", "view_only", {}, origin="app")
        assert board.stat().st_mtime_ns == before and board.read_text() == "finished"
        assert entries.read_text() == "entered\n"
    finally:
        if not first.done():
            first.cancel()
        await asyncio.gather(first, return_exceptions=True)
        await manager.disconnect("board")


async def test_command_duplicate_is_not_replayed(manager, tmp_path):
    await register(manager, tmp_path)
    await manager.connect("board")
    args = {"id": "board", "name": "board_set", "arguments": {"value": "once"}}
    await manager.command("smartTools.call", args, "same")
    before = (tmp_path / "board-value").stat().st_mtime_ns
    with pytest.raises(ValueError, match="receipt"):
        await manager.command("smartTools.call", args, "same")
    assert (tmp_path / "board-value").stat().st_mtime_ns == before


async def test_large_results_and_old_receipts_remain_readable_without_bloating_state(manager):
    payload = {"content": [{"type": "text", "text": "artifact" * 10_000}]}
    record = {"id": "large", "status": "completed", "result": payload}
    manager.state["operations"].append(record)
    async with manager.service.lock:
        manager.persist_operation(record)
        manager.service._publish()
    assert "$resource" in record["result"]
    assert len(json.dumps(manager.service.state)) < 2000
    assert manager.operation("large")["result"] == payload
    # Saving overview pointers must never replace the durable full result.
    manager.persist_operation(record)
    manager.state["operations"].clear()
    assert manager.operation("large")["result"] == payload
    result = manager.read_operation({"operationId": "large"})
    assert result["operationId"] == "large"
    assert "inspectedOperation" not in manager.state
    reference = record["result"]["$resource"]
    stored = manager.service.db.execute("SELECT value FROM state_resources WHERE id=?", (reference,)).fetchone()[0]
    assert json.loads(stored) == payload
    with pytest.raises(ValueError, match="Unknown Smart Tool action"):
        await manager.execute("smartTools.result", {"operationId": "large"})


async def test_agent_cannot_use_canvas_broker_to_bypass_model_visibility(tmp_path):
    from amplifier_web.service import AppService
    from amplifier_web.smart_canvas import SmartCanvas
    service = AppService(tmp_path, workspace=str(tmp_path))
    service.smart_tools = SmartToolsManager(service)
    service.smart_canvas = SmartCanvas(service)
    async def settled():
        while service.tasks:
            await asyncio.gather(*list(service.tasks))
    try:
        await service.dispatch("session.create", {"title": "Visibility test"})
        sid = service.state["selectedSessionId"]
        await register(service.smart_tools, tmp_path)
        await service.smart_tools.connect("board")
        await service.dispatch("smartTools.open", {"id": "board", "tool": "board_set"})
        await settled()
        cid = service.state["canvas"]["id"]
        receipt = await service.app_bridge("dispatch", {"action": "smartTools.appCall", "args": {"canvasId": cid, "name": "view_only"}}, sid)
        await settled()
        rejected = service.smart_tools.operation(receipt["operationId"])
        assert rejected["status"] == "failed"
        assert "not available" in rejected["error"]
        receipt = await service.dispatch("smartTools.appCall", {"canvasId": cid, "name": "view_only"})
        await settled()
        allowed = service.smart_tools.operation(receipt["operationId"])
        assert allowed["status"] == "completed"
        assert allowed["result"]["structuredContent"] == {"view": "compact"}
    finally:
        await service.close()


def test_untrusted_repository_and_manifest_paths_are_inert_and_bounded(tmp_path):
    for value in ("https://user:password@example.com/tool", "file:///tmp/tool", "https://example.com/tool#bad", "-u malicious"):
        with pytest.raises(ValueError):
            _repository(value)
    for value in ("../outside", "/absolute"):
        with pytest.raises(ValueError):
            _inside(tmp_path, value)
    (tmp_path / "link").symlink_to(tmp_path.parent)
    with pytest.raises(ValueError):
        _inside(tmp_path, "link/file")
    document = "---\nsmart_tool_format: 1\nname: strange\nversion: '1.0'\ndescription: A domain tool\nrequires:\n  - install: rm -rf important-files\n---\nInstructions are data."
    assert _manifest(document)["requires"][0]["install"] == "rm -rf important-files"
    with pytest.raises(ValueError, match="format 1"):
        _manifest(document.replace("smart_tool_format: 1", "smart_tool_format: 2"))


def test_discovery_and_install_do_not_inherit_global_hooks_or_model_secrets(monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "unrelated-key")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", "/tmp/untrusted-global-config")
    environment = _install_environment()
    assert "OPENAI_API_KEY" not in environment
    assert environment["GIT_CONFIG_GLOBAL"] == os.devnull
    assert environment["GIT_CONFIG_SYSTEM"] == os.devnull
    assert environment["GIT_TERMINAL_PROMPT"] == "0"


def _write_tool(folder):
    folder.mkdir(parents=True)
    (folder / "smart-tool.json").write_text(json.dumps({"manifest": "SMART_TOOL.md", "cli_argv": [".venv/bin/strange"]}))
    (folder / "SMART_TOOL.md").write_text("---\nsmart_tool_format: 1\nname: strange\nversion: '1.0'\ndescription: A domain tool\n---\nRead-only instructions.")
    (folder / "pyproject.toml").write_text("[project]\nname='strange'\nversion='1.0'\n")


async def test_inspection_does_not_install_or_run_descriptor(manager, tmp_path, monkeypatch):
    checkout = tmp_path / "checkout"
    _write_tool(checkout)
    async def cloned(*args):
        return checkout, "a" * 40
    monkeypatch.setattr(manager, "_checkout", cloned)
    result = await manager.inspect({"repository": "https://example.com/strange.git"})
    assert result["status"] == "inspected" and result["pythonSupported"]
    assert result["commit"] == "a" * 40
    assert not manager.state["installations"] and not checkout.exists()


async def test_python_install_is_explicit_records_commit_and_does_not_guess_mcp_command(manager, tmp_path, monkeypatch):
    checkout = tmp_path / "checkout"
    _write_tool(checkout)
    commands = []
    async def cloned(*args):
        return checkout, "b" * 40
    async def run(argv, **kwargs):
        commands.append(argv)
        return ""
    monkeypatch.setattr(manager, "_checkout", cloned)
    monkeypatch.setattr(manager, "_run", run)
    monkeypatch.setattr("amplifier_web.smart_tools.shutil.which", lambda _: "/fake/uv")
    result = await manager.install({"repository": "https://example.com/strange.git", "extras": ["mcp"]})
    assert result["status"] == "installed" and result["commit"] == "b" * 40
    assert commands[0][1] == "venv" and commands[1][1:3] == ["pip", "install"]
    assert commands[1][-1].endswith("[mcp]")
    assert not manager.state["servers"] and not manager.connections
    assert "documented MCP executable" in result["nextStep"]
    assert manager.state["installations"][0]["binDir"].endswith("/venv/bin")


async def test_batch_install_shared_progress_partial_success_and_retry(manager,monkeypatch):
    manager.state['catalog']=[{'id':name,'name':name,'repository':'https://github.com/example/'+name,'ref':'main','path':'.'} for name in ['one','two','three']]
    calls=[];fail={'two'}
    async def install(args):
        name=args['repository'].rsplit('/',1)[-1];calls.append(name)
        if name in fail:raise ValueError('fixture unavailable')
        return {'id':name}
    monkeypatch.setattr(manager,'install',install)
    result=await manager.command('smartTools.installBatch',{'ids':['one','two','three']},'batch',origin='agent')
    assert result['completed']==2 and result['failed']==1
    receipt=manager.operation('batch')
    assert [row['status'] for row in receipt['items']]==['completed','failed','completed']
    assert any(s['smartTools']['operations'][-1].get('items',[{}])[0].get('status')=='running' for s in manager.service.published)
    fail.clear()
    await manager.command('smartTools.installBatch',{'retryOperationId':'batch'},'retry',origin='ui')
    assert calls==['one','two','three','two']
    assert manager.operation('retry')['items'][0]['status']=='completed'
    # The original receipt, including partial successes, is never rewritten.
    assert manager.operation('batch')==receipt
    with pytest.raises(ValueError,match='already has a receipt'):
        await manager.command('smartTools.installBatch',{'ids':['one']},'batch')
    await manager.command('smartTools.installBatch',{'ids':['missing']},'invalid')
    assert manager.operation('invalid')['status']=='failed'
    assert calls==['one','two','three','two']


async def test_batch_interruption_retains_progress_and_never_replays(manager,monkeypatch):
    manager.state['catalog']=[{'id':name,'name':name,'repository':'https://github.com/example/'+name} for name in ['one','two','three']]
    started=asyncio.Event();calls=[]
    async def install(args):
        calls.append(args['repository'])
        if len(calls)==2:started.set();await asyncio.Event().wait()
        return {'id':'one'}
    monkeypatch.setattr(manager,'install',install)
    task=asyncio.create_task(manager.command('smartTools.installBatch',{'ids':['one','two','three']},'interrupted'))
    await started.wait();task.cancel()
    with pytest.raises(asyncio.CancelledError):await task
    receipt=manager.operation('interrupted')
    assert receipt['status']=='interrupted'
    assert [row['status'] for row in receipt['items']]==['completed','interrupted','interrupted']
    restarted=SmartToolsManager(manager.service)
    assert restarted.operation('interrupted')['items']==receipt['items']
    assert len(calls)==2
    await restarted.close()


async def test_waiting_batch_retains_source_and_extras_before_install_lane(manager,monkeypatch):
    manager.state['catalog']=[{'id':'tool','name':'Tool','repository':'https://example.com/tool','ref':'pinned'}]
    calls = []
    async def install(args):
        calls.append(args)
        raise AssertionError("A cancelled queued installation must never run")
    monkeypatch.setattr(manager, 'install', install)
    await manager.batch_lock.acquire()
    task=asyncio.create_task(manager.command('smartTools.installBatch',{'ids':['tool'],'extrasById':{'tool':['mcp']}},'waiting'))
    for _ in range(100):
        receipt=manager.operation('waiting')
        if receipt and receipt.get('items'):break
        await asyncio.sleep(.001)
    assert receipt['items'][0]['source']=={'repository':'https://example.com/tool','ref':'pinned','extras':['mcp']}
    task.cancel()
    with pytest.raises(asyncio.CancelledError):await task
    manager.batch_lock.release()
    assert manager.operation('waiting')['items'][0]['status']=='interrupted'
    assert calls == []
    restarted = SmartToolsManager(manager.service)
    try:
        saved = restarted.operation('waiting')
        assert saved['status'] == saved['items'][0]['status'] == 'interrupted'
        assert saved['items'][0]['source'] == receipt['items'][0]['source']
        with pytest.raises(ValueError, match="receipt"):
            await restarted.command('smartTools.installBatch', {'ids': ['tool']}, 'waiting')
        assert calls == []
    finally:
        await restarted.close()


async def test_reinstall_deduplicates_unreferenced_git_variants_and_extras(manager, tmp_path, monkeypatch):
    counter = {"n": 0}

    async def cloned(repository, ref):
        counter["n"] += 1
        checkout = tmp_path / f"checkout-{counter['n']}"
        _write_tool(checkout)
        return checkout, ("c" if counter["n"] < 3 else "d") * 40

    async def run(argv, **kwargs):
        if argv[1] == "venv":
            py = Path(argv[-1]) / "bin" / "python"
            py.parent.mkdir(parents=True, exist_ok=True)
            py.write_text("#!/bin/sh\n")
        return ""

    monkeypatch.setattr(manager, "_checkout", cloned)
    monkeypatch.setattr(manager, "_run", run)
    monkeypatch.setattr("amplifier_web.smart_tools.shutil.which", lambda _: "/fake/uv")

    first = await manager.install({"repository": "https://example.com/strange.git"})
    # Same repo without .git at same commit/extras reuses the exact installation ID.
    same = await manager.install({"repository": "https://example.com/strange"})
    assert same["id"] == first["id"]
    assert len(manager.state["installations"]) == 1

    # Reinstalling with extras replaces the unreferenced prior copy instead of duplicating.
    with_mcp = await manager.install({"repository": "https://example.com/strange", "extras": ["mcp"]})
    assert with_mcp["id"] != first["id"]
    assert [row["id"] for row in manager.state["installations"]] == [with_mcp["id"]]
    assert not (manager.root / "installs" / first["id"]).exists()

    # A server-bound install is preserved when another variant is installed.
    await register(manager, tmp_path, installationId=with_mcp["id"])
    newer = await manager.install({"repository": "https://example.com/strange.git", "extras": ["mcp"]})
    assert {row["id"] for row in manager.state["installations"]} == {with_mcp["id"], newer["id"]}
    assert (manager.root / "installs" / with_mcp["id"]).exists()


async def test_ephemeral_servers_are_pruned_on_close_and_restart(tmp_path):
    service = Service(tmp_path)
    first = SmartToolsManager(service)
    await register(first, tmp_path, id="keep", name="Permanent")
    await register(first, tmp_path, id="demo", name="Temporary demo", ephemeral=True)
    assert {row["id"] for row in service.state["smartTools"]["servers"]} == {"keep", "demo"}
    await first.close()
    assert [row["id"] for row in service.state["smartTools"]["servers"]] == ["keep"]

    # Also pruned on startup if a crash skipped close().
    service.state["smartTools"]["servers"].append({
        "id": "crash-demo", "name": "Leftover demo", "transport": "stdio", "ephemeral": True,
    })
    restarted = SmartToolsManager(service)
    try:
        assert [row["id"] for row in service.state["smartTools"]["servers"]] == ["keep"]
    finally:
        await restarted.close()


async def test_auto_connect_stdio_starts_lazily_and_respects_explicit_disconnect(manager, tmp_path):
    with pytest.raises(ValueError, match="autoConnect"):
        await manager.configure({"id": "remote", "name": "Remote", "transport": "streamable-http", "url": "https://example.com/mcp", "autoConnect": True})

    await register(manager, tmp_path, id="lazy", name="Lazy stdio", autoConnect=True)
    # Without calling connect(), list_tools lazily connects on demand.
    tools = await manager.list_tools("lazy")
    assert any(t["name"] == "board_set" for t in tools)
    assert manager._server("lazy")["status"] == "connected"

    # Explicit disconnect is respected and does not silently auto-reconnect.
    await manager.disconnect("lazy")
    assert manager._server("lazy").get("userDisconnected") is True
    with pytest.raises(ValueError, match="Connect this tool"):
        await manager.list_tools("lazy")

    # Explicit connect clears userDisconnected and restores normal behavior.
    await manager.connect("lazy")
    assert manager._server("lazy").get("userDisconnected") is None
    assert manager._server("lazy")["status"] == "connected"


async def test_installations_expose_cli_ready_and_internal_runner_role(tmp_path):
    (tmp_path / "test-environments.json").write_text(json.dumps({"installationId": "runner-1"}))
    state = {
        "smartTools": {
            "servers": [],
            "operations": [],
            "catalog": [],
            "installations": [
                {"id": "runner-1", "name": "digital-twin-universe", "descriptor": {"cli_argv": ["dtu"]}},
                {"id": "runner-2", "name": "digital-twin-universe", "runnerCandidate": True, "descriptor": {"cli_argv": ["dtu"]}},
                {"id": "user-cli", "name": "vid", "descriptor": {"cli_argv": ["vid"]}},
                {"id": "user-no-cli", "name": "manual", "descriptor": {}},
            ],
        }
    }
    restarted = SmartToolsManager(Service(tmp_path, state=state))
    try:
        by_id = {row["id"]: row for row in restarted.state["installations"]}
        assert by_id["runner-1"]["internalRole"] == "test-runner"
        assert by_id["runner-2"]["internalRole"] == "test-runner"
        assert "internalRole" not in by_id["user-cli"]
        assert by_id["user-cli"]["cliReady"] is True
        assert by_id["user-no-cli"]["cliReady"] is False
    finally:
        await restarted.close()


async def test_startup_annotation_handles_unattached_smart_tools_with_docker_runner_policy(tmp_path, monkeypatch):
    if os.name == "nt":
        pytest.skip("POSIX private test-environments.json mode check")
    from amplifier_web import managed_runner_updates, task_environments

    original_id = "111111111111111111111111"
    successor_id = "222222222222222222222222"
    original_commit = "a" * 40
    successor_commit = "b" * 40

    def make_python(identity):
        python = tmp_path / "smart-tools" / "installs" / identity / "venv" / "bin" / "python"
        python.parent.mkdir(parents=True, exist_ok=True)
        python.write_text("#!/bin/sh\n")
        return str(python)

    config_path = tmp_path / "test-environments.json"
    config_path.write_text(json.dumps({
        "enabled": True,
        "backend": "docker",
        "installationId": original_id,
        "commit": original_commit,
        "dockerHost": "unix:///var/run/docker.sock",
    }))
    config_path.chmod(0o600)

    state = {
        "smartTools": {
            "servers": [],
            "operations": [],
            "catalog": [],
            "installations": [
                {
                    "id": original_id,
                    "status": "installed",
                    "repository": task_environments.REPOSITORY,
                    "commit": original_commit,
                    "extras": [],
                    "path": ".",
                    "python": make_python(original_id),
                    "supersededBy": successor_id,
                },
                {
                    "id": successor_id,
                    "status": "installed",
                    "repository": task_environments.REPOSITORY,
                    "commit": successor_commit,
                    "extras": [],
                    "path": ".",
                    "python": make_python(successor_id),
                },
            ],
        }
    }

    service = Service(tmp_path, state=state)
    # Mirror server.py startup: service.smart_tools is still None while SmartToolsManager.__init__ runs.
    service.smart_tools = None
    monkeypatch.setattr(task_environments, "SUPPORTED_HOST", True)
    monkeypatch.setattr(
        managed_runner_updates,
        "setup_policy",
        lambda _app, _raw: {"version": 1, "repository": task_environments.REPOSITORY, "ref": "main"},
    )

    restarted = SmartToolsManager(service)
    try:
        by_id = {row["id"]: row for row in restarted.state["installations"]}
        assert by_id[original_id]["internalRole"] == "test-runner"
        assert by_id[successor_id]["internalRole"] == "test-runner"
        # Incus qualification lookup also resolves safely before service.smart_tools is assigned.
        found = managed_runner_updates.installation(
            service, {"installationId": successor_id, "commit": successor_commit}
        )
        assert found["id"] == successor_id
    finally:
        await restarted.close()
