"""Opt-in experience tools on the existing conversation-bound MCP desk."""
from __future__ import annotations

from typing import Any

from .errors import AppError
from .external_canvas import ACCESS, _optional_args


def register_tools(mcp, owner):
    @mcp.tool(structured_output=True)
    async def owner_outbox_submit(requestId: str, kind: str, title: str, content: str,
                                 options: list[dict[str, Any]] | None = None,
                                 notify: bool = True, untrusted: bool = False,
                                 sourceOutboxId: str | int | None = None) -> dict[str, Any]:
        """Retain a private assistant notice; requires externalOutbox.

        kind: briefing, decision, interrupt or fyi. Decisions also require
        externalQuestions. No prompt starts and no tool authority is granted.
        Keep requestId stable across retries; retention is not human acknowledgement.
        """
        from .external_outbox import ingest
        from mcp.server.mcpserver.exceptions import ToolError
        try:
            return await ingest(owner, ACCESS.get(), _optional_args({
                'requestId': requestId, 'kind': kind, 'title': title,
                'content': content, 'options': options, 'notify': notify,
                'untrusted': untrusted, 'sourceOutboxId': sourceOutboxId}))
        except (AppError, PermissionError, ValueError, KeyError):
            raise ToolError('Owner-outbox item is invalid, conflicting or unavailable.') from None

    @mcp.tool(structured_output=True)
    async def outputs_write(requestId: str, title: str, content: str,
                            variant: str = 'document', subject: str | None = None) -> dict[str, Any]:
        """Save a typed deliverable in this conversation. Requires externalOutputs.

        Keep requestId stable for retries. Saves locally; never sends or publishes.
        Remote paths are not host file access.
        """
        return await owner.dispatch('outputs.write', _optional_args({
            'title': title, 'content': content, 'variant': variant, 'subject': subject}),
            request_id='output:' + requestId)

    @mcp.tool(structured_output=True)
    async def outputs_read(id: str, offset: int = 0, limit: int = 4000) -> dict[str, Any]:
        """Read one exact saved output in this conversation; requires externalOutputs."""
        return await owner.dispatch('outputs.read', {'id': id, 'offset': offset, 'limit': limit})

    @mcp.tool(structured_output=True)
    async def questions_ask(requestId: str, prompt: str, dependency: str,
                            required: bool = True, options: list[dict[str, Any]] | None = None,
                            allowFreeText: bool = True) -> dict[str, Any]:
        """Raise a durable decision card in a direct agent chat; requires externalQuestions.

        Keep requestId stable for retries. Pending is not answered or approval.
        Read its exact question ID for the saved answer and delivery receipt.
        """
        return await owner.dispatch('question.create', {
            'prompt': prompt, 'dependency': dependency, 'required': required,
            'options': options or [], 'allowFreeText': allowFreeText}, request_id='question:' + requestId)

    @mcp.tool(structured_output=True)
    async def questions_read(id: str) -> dict[str, Any]:
        """Read a question and its human answer receipt, only in this conversation."""
        return await owner.dispatch('question.read', {'id': id})
