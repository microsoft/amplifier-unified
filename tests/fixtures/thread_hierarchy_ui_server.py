"""Real host + bundled browser, synthetic saved chats, no model execution."""
import asyncio
import copy
import hashlib
import json
import os
from pathlib import Path
import signal
import sys
import tempfile

from empty_host_ui_server import Runtime

ROOT = Path(__file__).resolve().parents[2]
HOST = Path(os.environ.get("AMPLIFIER_TEST_HOST_ROOT", ROOT)).resolve()
sys.path.insert(0, str(HOST))


async def main(home):
    from aiohttp import web
    from amplifier_web import server
    from amplifier_web.server import create_app

    assert Path(server.__file__).resolve() == HOST / "amplifier_web/server.py"
    workspace = home / "workspace"
    workspace.mkdir()
    shared = home / "shared"
    shared.mkdir()
    (shared / "settings.yaml").write_text(json.dumps({"config": {"providers": [
        {"module": "provider-fixture", "id": "fixture",
         "config": {"default_model": "fixture-model"}}]}}))
    runtime = Runtime()
    app = await create_app(home / "app", workspace=str(workspace), runtime=runtime,
                           voice=False, background_updates=False,
                           background_work=False, preload_providers=False)
    app["control_token"] = "fixture-browser-control-token"
    service = runtime.service = app["service"]
    rows = {}
    for title in ("Parent", "Commissioned child", "Worker child", "Needle grandchild",
                  "Independent", "Unknown origin", "Internal hidden"):
        rows[title] = service._new_session({"title": title}, new_root=True)
    parent = rows["Parent"]
    child = rows["Commissioned child"]
    child["collaboration"] = {"creatorSessionId": parent["id"], "requestId": "fixture-child"}
    rows["Worker child"].update(sessionKind="worker", parentId=parent["id"],
                                nativeParentId=parent["id"])
    rows["Needle grandchild"].update(sessionKind="worker", parentId=child["id"])
    rows["Needle grandchild"]["approvals"] = [{"id": "fixture-question", "status": "pending"}]
    rows["Internal hidden"].update(sessionKind="internal", parentId=parent["id"])
    # Unknown stays conservative: no guessed origin or made-up execution ancestry.
    rows["Unknown origin"].pop("threadCreation", None)
    for index in range(51):
        title = f"Extra child {index:02}"
        row = service._new_session({"title": title}, new_root=True)
        row["collaboration"] = {"creatorSessionId": parent["id"], "requestId": f"fixture-extra-{index}"}
        rows[title] = row
    for title, row in rows.items():
        row.update(status="idle", manualUnread="keep-unread", historyLoaded=True,
                   deferRuntimeUntilInteraction=True, historyManaged=False)
        row["messages"] = [
            {"id": f"{row['id']}-{index}", "role": "user" if index % 2 == 0 else "assistant",
             "text": f"{title} saved public message {index}", "createdAt": 1000 + index}
            for index in range(60 if title == "Parent" else 45 if title == "Commissioned child" else 3)]
    child["messages"].insert(0, {"id": "private-canary", "role": "assistant",
                                  "text": "PRIVATE PREVIEW CANARY", "private": True})
    service.state["sessions"] = list(rows.values())
    service.state["selectedSessionId"] = parent["id"]
    service.state["pinnedSessionIds"] = [parent["id"], child["id"]]
    service.state["view"].update(workSurface="chat", setupJourney="done", navPinned=True)
    service._publish_full(reason="Synthetic thread browser family")
    await service.dispatch("session.select", {"id": parent["id"]})
    actions = []
    dispatch = service.dispatch

    async def observed(action, args, *rest, **kwargs):
        actions.append({"action": action, "args": copy.deepcopy(args)})
        return await dispatch(action, args, *rest, **kwargs)

    service.dispatch = observed

    async def inspect(request):
        fields = ("id", "parentId", "nativeParentId", "sessionKind", "collaboration",
                  "manualUnread", "messages", "status", "ownership", "draft", "draftAttachments")
        return web.json_response({
            "ids": {title: row["id"] for title, row in rows.items()},
            "canonical": {title: {key: copy.deepcopy(row.get(key)) for key in fields}
                          for title, row in rows.items()},
            "selectedSessionId": service.state["selectedSessionId"],
            "settings": {key: value for key, value in service.state["settings"].items()
                         if key.startswith("focusOnMyChats")},
            "started": runtime.started, "sent": runtime.sent, "stopped": runtime.stopped,
            "actions": actions,
        })

    async def change_directory(request):
        # Real directory revision change after an already-read first page.
        row = rows["Extra child 50"]
        row["title"] = "Extra child changed"
        service._publish_changes(sessions={row["id"]})
        return web.json_response({"ok": True})

    app.router.add_get("/fixture", inspect)
    app.router.add_post("/fixture/change-directory", change_directory)
    inputs = ["amplifier_web/server.py", "amplifier_web/thread_preview.py",
              "amplifier_web/thread_navigation.py", "amplifier_web/static/build.json",
              "amplifier_web/static/client-component.json"]
    identity = {"hostRoot": str(HOST), "serverFile": str(Path(server.__file__).resolve()),
                "home": str(home),
                "inputs": {name: hashlib.sha256((HOST / name).read_bytes()).hexdigest()
                           for name in inputs if (HOST / name).is_file()}}

    async def provenance(request):
        return web.json_response(identity)

    app.router.add_get("/fixture/provenance", provenance)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    url = f"http://127.0.0.1:{site._server.sockets[0].getsockname()[1]}"
    app["allowed_origins"] = app["allowed_origins"] | {url}
    print(json.dumps({"fixture": "thread-hierarchy", "base": url, "pid": os.getpid()}), flush=True)
    stopped = asyncio.Event()
    loop = asyncio.get_running_loop()
    for name in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(name, stopped.set)
    try:
        await stopped.wait()
    finally:
        await runner.cleanup()


if __name__ == "__main__":
    output = Path(os.environ.get("AMPLIFIER_TEST_OUTPUT_DIR", ROOT / "working-files"))
    output.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="thread-host-", dir=output) as folder:
        home = Path(folder)
        os.environ.update(HOME=folder, AMPLIFIER_HOME=str(home / "shared"),
                          AMPLIFIER_SHARED_HOME=str(home / "shared"),
                          AMPLIFIER_WEB_HOME=str(home / "app"),
                          AMPLIFIER_SESSION_STATE_HOME=str(home / "sessions"),
                          AMPLIFIER_UNIFIED_IMPORT_HOME=str(home / "legacy"),
                          AMPLIFIER_CONTEXT_INTELLIGENCE_BASE_PATH=str(home / "capture"))
        from configured_browser import synthetic_discovery
        with synthetic_discovery():
            asyncio.run(main(home))
