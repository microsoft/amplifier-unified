"""Exercise the Resolve external agent through Unified's ordinary ACP participant."""

import asyncio
import json
import sys
from pathlib import Path

import pytest
from aiohttp import web

from amplifier_web import staging_resolve_acp as agent
from amplifier_web.acp_participant import ACPParticipant


@pytest.mark.skipif(sys.platform == "win32", reason="Uses the POSIX stdio transport")
async def test_external_agent_rediscovers_endpoint_and_resumes(
    aiohttp_server, tmp_path
):
    tenant = "00000000-0000-4000-8000-000000000001"
    endpoints = ["one", "two"]
    visits = []

    async def discover(request):
        assert request.headers["Authorization"] == "Bearer fixture-resolve"
        name = endpoints.pop(0)
        visits.append(("discover", name))
        return web.json_response(
            {
                "instance_id": "fixture-instance",
                "attempt_id": "fixture-attempt",
                "binding_generation": len(visits),
                "transport": "websocket",
                "endpoint": f"wss://{name}.fixture.adcproxy.io/acp",
                "auth": {
                    "scheme": "entra_bearer",
                    "audience": agent.INGRESS_AUDIENCE,
                    "tenant_id": tenant,
                },
            }
        )

    async def peer(request):
        assert request.headers["Authorization"] == "Bearer fixture-ingress"
        name = request.match_info["name"]
        socket = web.WebSocketResponse()
        await socket.prepare(request)
        async for wire in socket:
            message = json.loads(wire.data)
            method = message["method"]
            visits.append((method, name))
            params = message["params"]
            if method == "initialize":
                result = {
                    "protocolVersion": 1,
                    "agentCapabilities": {"sessionCapabilities": {"resume": {}}},
                }
            elif method == "session/new":
                assert params["cwd"] == "/project/workspace"
                result = {"sessionId": "saved-session"}
            else:
                assert method == "session/resume"
                assert params["cwd"] == "/project/workspace"
                assert params["sessionId"] == "saved-session"
                result = {}
            await socket.send_json(
                {"jsonrpc": "2.0", "id": message["id"], "result": result}
            )
        return socket

    app = web.Application()
    app.router.add_post(
        "/api/projects/fixture-project/instances/fixture-instance/acp/attach", discover
    )
    app.router.add_get("/{name}/acp", peer)
    server = await aiohttp_server(app)
    base = str(server.make_url("")).rstrip("/")
    # Keep the subprocess and ACP stdio real. The fixture supplies test tokens
    # and maps validated Azure endpoint names onto its local WebSocket routes.
    code = """
import sys
from urllib.parse import urlsplit
from amplifier_web import staging_resolve_acp as agent
base = sys.argv.pop(1)
tenant = sys.argv.pop(1)
agent.origin = lambda _: base
validate = agent.attachment
def attachment(data, instance):
    endpoint, tenant_id = validate(data, instance)
    name = urlsplit(endpoint).hostname.split(".")[0]
    return base.replace("http:", "ws:") + "/" + name + "/acp", tenant_id
agent.attachment = attachment
async def token(cli, audience, tenant_id=None):
    if audience == agent.RESOLVE_AUDIENCE:
        assert tenant_id is None
        return "fixture-resolve"
    assert audience == agent.INGRESS_AUDIENCE and tenant_id == tenant
    return "fixture-ingress"
agent.access_token = token
agent.main()
"""
    entry = {
        "command": sys.executable,
        "args": [
            "-c",
            code,
            base,
            tenant,
            "--origin",
            "https://resolve.example.invalid",
            "--project-id",
            "fixture-project",
            "--azure-cli",
            sys.executable,
            "attach",
            "fixture-instance",
        ],
        "cwd": str(Path(agent.__file__).resolve().parents[1]),
    }
    binding = {}

    async def save(value):
        binding.update(value)

    async def unexpected(*_):
        pytest.fail("Unexpected ACP update or permission request")

    for _ in range(2):
        participant = ACPParticipant(
            entry, str(tmp_path), update=unexpected, permission=unexpected
        )
        try:
            await asyncio.wait_for(participant.connect(binding, save), timeout=10)
            assert binding["sessionId"] == "saved-session"
        finally:
            await participant.close()

    assert visits == [
        ("discover", "one"),
        ("initialize", "one"),
        ("session/new", "one"),
        ("discover", "two"),
        ("initialize", "two"),
        ("session/resume", "two"),
    ]


def test_attachment_rejects_untrusted_host():
    data = {
        "instance_id": "fixture-instance",
        "attempt_id": "fixture-attempt",
        "binding_generation": 1,
        "transport": "websocket",
        "endpoint": "wss://azure.adcproxy.io.example.invalid/acp",
        "auth": {
            "scheme": "entra_bearer",
            "audience": agent.INGRESS_AUDIENCE,
            "tenant_id": "00000000-0000-4000-8000-000000000001",
        },
    }
    with pytest.raises(ValueError, match="Invalid Azure ACP endpoint"):
        agent.attachment(data, "fixture-instance")


async def test_setup_reports_accepted_instance_then_verified_attachment(
    aiohttp_server, tmp_path, monkeypatch, capsys
):
    collection = "/api/projects/fixture-project/instances"
    instance = collection + "/fixture-instance"
    operations = []
    setup = {
        "resolver": "amplifier-acp-session",
        "pool_id": "fixture-pool",
        "params": {
            "repository": {
                "url": "https://example.invalid/team/repo.git",
                "revision": "1" * 40,
                "checkout_path": "repo",
            },
            "setup_profile": "default",
        },
    }

    async def fixture(request):
        assert request.headers["Authorization"] == "Bearer fixture-resolve"
        operations.append((request.method, request.path))
        if request.path == collection:
            assert await request.json() == setup
            return web.json_response({"instance_id": "fixture-instance"}, status=202)
        if request.path == instance:
            state = "starting" if len(operations) == 2 else "running"
            return web.json_response({"state": state})
        return web.json_response(
            {
                "instance_id": "fixture-instance",
                "attempt_id": "fixture-attempt",
                "binding_generation": 1,
                "transport": "websocket",
                "endpoint": "wss://one.fixture.adcproxy.io/acp",
                "auth": {
                    "scheme": "entra_bearer",
                    "audience": agent.INGRESS_AUDIENCE,
                    "tenant_id": "00000000-0000-4000-8000-000000000001",
                },
            }
        )

    async def token(_cli, audience):
        assert audience == agent.RESOLVE_AUDIENCE
        return "fixture-resolve"

    from argparse import Namespace

    app = web.Application()
    app.router.add_post(collection, fixture)
    app.router.add_get(instance, fixture)
    app.router.add_post(instance + "/acp/attach", fixture)
    server = await aiohttp_server(app)
    base = str(server.make_url("")).rstrip("/")
    monkeypatch.setattr(agent, "access_token", token)
    request = tmp_path / "setup.json"
    request.write_text(json.dumps(setup), encoding="utf-8")
    record = tmp_path / "submission.jsonl"
    args = Namespace(
        operation="submit",
        origin=base,
        project_id="fixture-project",
        azure_cli=Path(sys.executable),
        request=request,
        record=record,
        instance_id="fixture-instance",
    )

    await agent.run(args)
    accepted = json.loads(capsys.readouterr().out)
    assert accepted["instance_id"] == "fixture-instance"
    assert (
        json.loads(record.read_text().splitlines()[1])["instance_id"]
        == "fixture-instance"
    )
    with pytest.raises(FileExistsError):
        await agent.run(args)

    args.operation = "observe"
    await agent.run(args)
    assert json.loads(capsys.readouterr().out) == {
        "state": "starting",
        "attachment_ready": False,
    }
    await agent.run(args)
    ready_json = capsys.readouterr().out
    ready = json.loads(ready_json)
    assert ready["attachment_ready"] is True
    assert (
        ready["instance_url"]
        == accepted["instance_url"]
        == base + instance.removeprefix("/api")
    )
    assert ready["external_agent"] == agent.launch_settings(args)
    assert "fixture-resolve" not in ready_json
    assert "adcproxy.io" not in ready_json
    assert operations == [
        ("POST", collection),
        ("GET", instance),
        ("GET", instance),
        ("POST", instance + "/acp/attach"),
    ]
