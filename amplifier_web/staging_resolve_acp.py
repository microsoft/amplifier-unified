"""Discover a Resolve ACP attachment on every Unified external-agent launch."""

import argparse
import asyncio
import hashlib
import json
import os
import re
import subprocess
import sys
from pathlib import Path
from urllib.parse import urlsplit
from uuid import UUID

from aiohttp import (
    ClientError,
    ClientSession,
    ClientTimeout,
    TraceConfig,
    WSMsgType,
    WSServerHandshakeError,
)

COMMAND = "amplifier-staging-resolve-acp"
RESOLVE_AUDIENCE = "api://amplifier-resolve"
INGRESS_AUDIENCE = "https://auth.adcproxy.io"
MESSAGE_LIMIT = 4 * 1024 * 1024
SESSION_METHODS = {"session/new", "session/load", "session/resume"}
TERMINAL = {"completed", "failed", "cancelled", "crashed", "stopped"}


class AttachmentError(Exception):
    pass


def identifier(raw):
    if not isinstance(raw, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", raw):
        raise ValueError("Invalid Resolve identifier")
    return raw


def origin(raw):
    parts = urlsplit(raw)
    if (
        parts.scheme != "https"
        or not parts.hostname
        or parts.username is not None
        or parts.path not in {"", "/"}
        or parts.query
        or parts.fragment
    ):
        raise ValueError("Resolve origin must be an HTTPS origin")
    return f"https://{parts.netloc}"


def attachment(data, instance_id):
    auth = data["auth"]
    if (
        data["instance_id"] != instance_id
        or data["transport"] != "websocket"
        or type(data["binding_generation"]) is not int
        or data["binding_generation"] < 1
        or auth["scheme"] != "entra_bearer"
        or auth["audience"] != INGRESS_AUDIENCE
    ):
        raise ValueError("Invalid Resolve ACP attachment")
    identifier(data["attempt_id"])
    tenant = str(UUID(auth["tenant_id"]))
    endpoint = urlsplit(data["endpoint"])
    if (
        endpoint.scheme != "wss"
        or not endpoint.hostname
        or not endpoint.hostname.endswith(".adcproxy.io")
        or endpoint.username is not None
        or endpoint.port not in {None, 443}
        or endpoint.path != "/acp"
        or endpoint.query
        or endpoint.fragment
    ):
        raise ValueError("Invalid Azure ACP endpoint")
    return data["endpoint"], tenant


async def access_token(cli, audience, tenant=None):
    command = [
        str(cli),
        "account",
        "get-access-token",
        "--resource",
        audience,
        "--query",
        "accessToken",
        "--output",
        "tsv",
    ]
    if tenant:
        command.extend(["--tenant", tenant])
    result = await asyncio.to_thread(
        subprocess.run,
        command,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    token = result.stdout.strip()
    if result.returncode or not token or any(char.isspace() for char in token):
        raise AttachmentError("Azure CLI could not acquire the delegated access token")
    return token


def bearer(token):
    return {"Authorization": f"Bearer {token}"}


async def reject_redirect(*_):
    raise AttachmentError("ACP attachment request unexpectedly redirected")


async def resolve_request(client, cli, method, url, expected, **kwargs):
    token = await access_token(cli, RESOLVE_AUDIENCE)
    async with client.request(
        method, url, headers=bearer(token), allow_redirects=False, **kwargs
    ) as response:
        if response.status != expected:
            raise AttachmentError(f"Resolve {method} returned HTTP {response.status}")
        return await response.json()


def launch_settings(args):
    return {
        "label": "staging-resolve",
        "command": COMMAND,
        "args": [
            "--origin",
            args.origin,
            "--project-id",
            args.project_id,
            "--azure-cli",
            str(args.azure_cli),
            "attach",
            args.instance_id,
        ],
    }


def session_message(message, workspace):
    params = message.get("params")
    if not isinstance(params, dict):
        raise TypeError("Invalid ACP session params")
    if params.get("mcpServers") or params.get("additionalDirectories"):
        return {
            "jsonrpc": "2.0",
            "id": message["id"],
            "error": {
                "code": -32602,
                "message": "Client MCP servers and additional directories are disabled for this workspace",
            },
        }
    params["cwd"] = workspace
    return None


async def stdio_to_socket(socket, workspace):
    reader = asyncio.StreamReader(limit=MESSAGE_LIMIT)
    transport, _ = await asyncio.get_running_loop().connect_read_pipe(
        lambda: asyncio.StreamReaderProtocol(reader),
        sys.stdin.buffer,
    )
    try:
        while line := await reader.readline():
            message = json.loads(line)
            if message.get("method") in SESSION_METHODS:
                refusal = session_message(message, workspace)
                if refusal is not None:
                    print(json.dumps(refusal), flush=True)
                    continue
            await socket.send_json(message)
    finally:
        transport.close()


async def socket_to_stdio(socket):
    async for message in socket:
        if message.type is not WSMsgType.TEXT:
            raise AttachmentError("Azure ACP sent an invalid WebSocket message")
        print(json.dumps(json.loads(message.data)), flush=True)
    raise AttachmentError("Azure ACP connection closed")


async def relay(client, endpoint, token, workspace):
    async with client.ws_connect(
        endpoint, headers=bearer(token), max_msg_size=MESSAGE_LIMIT
    ) as socket:
        tasks = [
            asyncio.create_task(stdio_to_socket(socket, workspace)),
            asyncio.create_task(socket_to_stdio(socket)),
        ]
        try:
            done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            for task in done:
                task.result()
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)


async def run(args):
    trace = TraceConfig()
    trace.on_request_redirect.append(reject_redirect)
    project_path = f"/projects/{args.project_id}/instances"
    collection = args.origin + "/api" + project_path
    async with ClientSession(
        timeout=ClientTimeout(total=30), trace_configs=[trace]
    ) as client:
        if args.operation == "submit":
            request_bytes = args.request.read_bytes()
            body = json.loads(request_bytes)
            if body.get("resolver") != "amplifier-acp-session":
                raise ValueError(
                    "Expected a reviewed Amplifier ACP Session setup request"
                )
            # The submission API has no idempotency contract. Keep this marker even
            # when the effect is unknown so repeating this command cannot replay it.
            with args.record.open("x", encoding="utf-8") as record:
                json.dump(
                    {
                        "origin": args.origin,
                        "project_id": args.project_id,
                        "request_sha256": hashlib.sha256(request_bytes).hexdigest(),
                    },
                    record,
                )
                record.write("\n")
                record.flush()
                os.fsync(record.fileno())
                accepted = await resolve_request(
                    client, args.azure_cli, "POST", collection, 202, json=body
                )
                instance_id = identifier(accepted["instance_id"])
                json.dump({"instance_id": instance_id}, record)
                record.write("\n")
                record.flush()
                os.fsync(record.fileno())
            print(
                json.dumps(
                    {
                        "instance_url": f"{args.origin}{project_path}/{instance_id}",
                        "instance_id": instance_id,
                    }
                )
            )
            return

        resource = f"{collection}/{args.instance_id}"
        if args.operation == "observe":
            status = await resolve_request(
                client, args.azure_cli, "GET", resource + "?include_inputs=false", 200
            )
            if status["state"] in TERMINAL:
                raise AttachmentError(
                    f"Resolve Instance reached terminal state {status['state']}"
                )
            if status["state"] != "running":
                print(json.dumps({"state": status["state"], "attachment_ready": False}))
                return

        discovered = await resolve_request(
            client, args.azure_cli, "POST", resource + "/acp/attach", 200
        )
        endpoint, tenant = attachment(discovered, args.instance_id)
        if args.operation == "observe":
            print(
                json.dumps(
                    {
                        "instance_url": f"{args.origin}{project_path}/{args.instance_id}",
                        "attachment_ready": True,
                        "external_agent": launch_settings(args),
                    }
                )
            )
            return

        token = await access_token(args.azure_cli, INGRESS_AUDIENCE, tenant)
        await relay(client, endpoint, token, "/project/workspace")


def main():
    parser = argparse.ArgumentParser(prog=COMMAND)
    parser.add_argument("--origin", required=True, type=origin)
    parser.add_argument("--project-id", required=True, type=identifier)
    parser.add_argument("--azure-cli", required=True, type=Path)
    operations = parser.add_subparsers(dest="operation", required=True)
    for name in ("observe", "attach"):
        operations.add_parser(name).add_argument("instance_id", type=identifier)
    submit = operations.add_parser("submit")
    submit.add_argument("--request", required=True, type=Path)
    submit.add_argument("--record", required=True, type=Path)
    args = parser.parse_args()
    if not args.azure_cli.is_absolute():
        parser.error(
            "--azure-cli requires an absolute executable path on the Unified host"
        )
    try:
        asyncio.run(run(args))
    except AttachmentError as error:
        parser.exit(1, f"{error}\n")
    except WSServerHandshakeError as error:
        parser.exit(1, f"Azure ACP handshake returned HTTP {error.status}\n")
    except FileExistsError:
        parser.exit(
            1,
            "Submission record exists. Reconcile the original request before any new submission.\n",
        )
    except (
        ClientError,
        OSError,
        ValueError,
        KeyError,
        TypeError,
        TimeoutError,
        subprocess.TimeoutExpired,
    ) as error:
        parser.exit(1, f"{args.operation} failed ({type(error).__name__})\n")


if __name__ == "__main__":
    main()
