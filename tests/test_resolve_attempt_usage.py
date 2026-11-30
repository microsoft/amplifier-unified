import asyncio
import json
from unittest.mock import AsyncMock

import pytest

from amplifier_web import resolve_attempt_usage
from amplifier_web.errors import AppError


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
