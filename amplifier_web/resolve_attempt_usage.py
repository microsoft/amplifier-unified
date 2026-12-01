"""Read usage through the saved Resolve adapter's delegated credential."""

import asyncio
import json
from pathlib import Path
import re

from .errors import AppError


def attempt_id(endpoint):
    if Path(endpoint["command"]).name not in {
        "amplifier-staging-resolve-acp", "amplifier-staging-resolve-acp.exe",
    }:
        return None
    args = endpoint.get("args", [])
    if (len(args) != 10 or args[:6:2] != ["--origin", "--project-id", "--azure-cli"]
            or args[6] != "attach" or args[8] != "--expected-attempt-id"):
        return None
    return args[9] if re.fullmatch(r"[A-Za-z0-9_-]{1,128}", args[9]) else None


async def read(endpoint):
    identity = attempt_id(endpoint)
    if identity is None:
        raise AppError("This agent has no saved Resolve Attempt.", 409)
    args = endpoint["args"]
    try:
        process = await asyncio.create_subprocess_exec(
            endpoint["command"], *args[:6], "usage", *args[7:],
            cwd=endpoint.get("cwd"), stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )
        try:
            async with asyncio.timeout(35):
                output = await process.stdout.readline()
                if await process.wait() != 0:
                    raise ValueError()
            usage = json.loads(output)
            if not isinstance(usage, dict) or usage.get("attemptId") != identity:
                raise ValueError()
        finally:
            if process.returncode is None:
                try:
                    process.kill()
                except ProcessLookupError:
                    pass
                await process.wait()
    except (OSError, ValueError, TimeoutError):
        raise AppError("Resolve usage could not be read for the saved Attempt.", 502) from None
    return usage
