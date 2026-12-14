"""Public SDK peer exercising the external Canvas HTTP MCP endpoint; no model."""
import asyncio
import json
import ssl
import sys

import httpx2
from acp import run_agent
from acp.schema import AgentMessageChunk, McpCapabilities, PromptResponse, TextContentBlock
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client

from external_acp_agent import Fixture

MANIFEST = {
    'version': 1,
    'stateSchema': {
        'type': 'object',
        'properties': {'choice': {'type': 'string'}},
        'required': ['choice'],
        'additionalProperties': False,
    },
    'events': {
        'pick': {
            'schema': {
                'type': 'object',
                'properties': {'value': {'type': 'string'}},
                'required': ['value'],
            },
            'updates': {'choice': 'value'},
        }
    },
}


class CanvasPeer(Fixture):
    def __init__(self, home, ca_path=None):
        super().__init__(home, True)
        self.ca_path = ca_path or None
        self.servers = []

    async def initialize(self, **kwargs):
        result = await super().initialize(**kwargs)
        result.agent_capabilities.mcp_capabilities = McpCapabilities(http=True)
        return result

    def _record_servers(self, kind, mcp_servers):
        self.servers = list(mcp_servers or [])
        summary = [
            {'type': server.type, 'name': server.name, 'url': server.url,
             'headerNames': [row.name for row in (server.headers or [])]}
            for server in self.servers
        ]
        self.record(kind + '-mcp', servers=summary)

    async def new_session(self, cwd, mcp_servers=None, additional_directories=None, **kwargs):
        self._record_servers('new', mcp_servers)
        return await super().new_session(cwd, mcp_servers=mcp_servers, additional_directories=additional_directories, **kwargs)

    async def resume_session(self, session_id, cwd, mcp_servers=None, additional_directories=None, **kwargs):
        self._record_servers('resume', mcp_servers)
        return await super().resume_session(session_id, cwd, mcp_servers=mcp_servers, additional_directories=additional_directories, **kwargs)

    async def prompt(self, session_id, prompt, **kwargs):
        text = prompt[-1].text
        self.record('prompt', sessionId=session_id, text=text)
        canvas = next((s for s in self.servers if s.name == 'amplifier-canvas'), None)
        if canvas is None:
            reply = 'No canvas server attached'
        else:
            headers = {row.name: row.value for row in canvas.headers}
            verify = ssl.create_default_context(cafile=self.ca_path) if self.ca_path else True
            try:
                async with httpx2.AsyncClient(headers=headers, verify=verify) as http:
                    async with streamable_http_client(canvas.url, http_client=http) as streams:
                        async with ClientSession(*streams) as client:
                            await client.initialize()
                            shown = (await client.call_tool('canvas_show', {
                                'kind': 'markdown',
                                'title': 'Status summary',
                                'content': '# Ready\n\nRendered via external MCP.',
                            })).model_dump(by_alias=True)
                            assert not shown.get('isError'), shown
                            created = (await client.call_tool('canvas_apps_create', {
                                'title': 'Action picker',
                                'content': '<main><h1>Pick one</h1></main>',
                                'manifest': MANIFEST,
                                'initialState': {'choice': 'alpha'},
                            })).model_dump(by_alias=True)
                            assert not created.get('isError'), created
                            self.record('canvas-called', sessionId=session_id,
                                        showId=shown['structuredContent']['id'],
                                        appId=created['structuredContent']['id'])
                            reply = f"Canvas ready: {created['structuredContent']['id']}"
            except Exception as error:
                self.record('canvas-error', sessionId=session_id, kind=type(error).__name__,
                            message=str(error).replace(headers.get('Authorization', ''), '[redacted]'))
                reply = 'Canvas unavailable'
        await self.client.session_update(
            session_id=session_id,
            update=AgentMessageChunk(content=TextContentBlock(text=reply)),
        )
        return PromptResponse(stop_reason='end_turn')


if __name__ == '__main__':
    ca = sys.argv[2] if len(sys.argv) > 2 else None
    asyncio.run(run_agent(CanvasPeer(sys.argv[1], ca), use_unstable_protocol=True))
