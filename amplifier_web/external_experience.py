"""Opt-in experience tools on the existing conversation-bound MCP desk."""
from __future__ import annotations

from typing import Any

from .external_canvas import _optional_args


def register_tools(mcp, owner):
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

    @mcp.tool(structured_output=True)
    async def requested_return_schedule(
        requestId: str,
        purpose: str,
        afterSeconds: int | None = None,
        returnAt: str | float | None = None,
    ) -> dict[str, Any]:
        """Schedule one bounded future return to this conversation. Requires externalReturns.

        Provide exactly one of afterSeconds (10..604800) or returnAt (ISO-8601 with timezone or epoch seconds within 10s..7d).
        Keep requestId stable for idempotent retries. Returns execute in this same conversation without adding a user message;
        ending the turn with no reply stays silent.
        """
        return await owner.requested_return('schedule', {
            'requestId': requestId,
            'purpose': purpose,
            'afterSeconds': afterSeconds,
            'returnAt': returnAt,
        })

    @mcp.tool(structured_output=True)
    async def requested_return_list() -> dict[str, Any]:
        """List pending and recent settled requested returns in this conversation. Requires externalReturns."""
        return await owner.requested_return('list', {})

    @mcp.tool(structured_output=True)
    async def requested_return_cancel(id: str) -> dict[str, Any]:
        """Cancel one pending requested return in this conversation. Requires externalReturns."""
        return await owner.requested_return('cancel', {'id': id})
