import asyncio
import json
from unittest.mock import AsyncMock

import pytest

from amplifier_web import resolve_attempt_usage
from amplifier_web.errors import AppError
from test_automatic_history import app_factory


@pytest.mark.asyncio
async def test_retained_read_only_uses_saved_attempt(monkeypatch):
    endpoint = {
        "command": "/tools/resolve-staging-acp",
        "args": [
            "--state", "/state", "--service", "staging", "--binding-id", "saved",
            "--project-id", "project", "--expected-attempt-id", "attempt", "instance",
        ],
    }
    output = asyncio.StreamReader()
    output.feed_data(json.dumps({"attemptId": "attempt", "tokens": {"input": 0}}).encode() + b"\n")
    output.feed_eof()
    process = AsyncMock()
    process.stdout = output
    process.wait.return_value = process.returncode = 0
    launch = AsyncMock(return_value=process)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", launch)
    assert (await resolve_attempt_usage.read(endpoint))["tokens"] == {"input": 0}
    assert launch.call_args.args == (
        "/tools/resolve-staging-acp", "--usage-attempt-id", "attempt", *endpoint["args"],
    )
    with pytest.raises(AppError, match="no saved Resolve Attempt"):
        await resolve_attempt_usage.read({**endpoint, "command": "/tools/ordinary-acp"})
    launch.assert_awaited_once()


@pytest.mark.asyncio
async def test_conversation_read_resolves_private_saved_source(app_factory, monkeypatch):
    app = app_factory()
    endpoint = {
        "id": "resolve", "label": "Resolve", "command": "/tools/resolve-staging-acp",
        "args": [
            "--state", "/private/state", "--service", "staging", "--binding-id", "saved",
            "--project-id", "project", "--expected-attempt-id", "attempt", "instance",
        ],
    }
    app.server_config = {"externalAgents": [endpoint]}
    created = await app.dispatch("session.create", {
        "workspace": app.default_workspace, "externalAgentId": "resolve",
    })
    sid = created["result"]["sessionId"]
    binding = app._session(sid)["externalAgent"]
    assert binding["resolveAttemptUsage"] is True
    assert "/private/state" not in json.dumps(binding)
    assert not binding.get("sessionId")
    read = AsyncMock(return_value={"attemptId": "attempt", "tokens": {"input": 0}})
    monkeypatch.setattr(resolve_attempt_usage, "read", read)
    args = {"sessionId": sid, "participantId": "resolve"}
    result = await app.dispatch("conversation.resolveAttemptUsage", args)
    assert result["result"] == {"attemptId": "attempt", "tokens": {"input": 0}}
    read.assert_awaited_once_with(endpoint)
    endpoint["args"][-2] = "newer"
    with pytest.raises(AppError, match="endpoint changed"):
        await app.dispatch("conversation.resolveAttemptUsage", args)
    read.assert_awaited_once()
