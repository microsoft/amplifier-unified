"""Real upstream ACP SDK peer with synthetic durable sessions; no model/tools."""
import asyncio
import json
import os
from pathlib import Path
import sys
import uuid

from acp import RequestError, run_agent
from acp.schema import (AgentCapabilities, AgentMessageChunk, AgentThoughtChunk, ContentToolCallContent, Cost,
                        FileEditToolCallContent, ImageContentBlock, InitializeResponse, NewSessionResponse,
                        PromptResponse, ResumeSessionResponse, SessionAdditionalDirectoriesCapabilities,
                        SessionCapabilities, SessionResumeCapabilities, SessionUpdateCompactionUpdate,
                        TextContentBlock, ToolCallLocation, ToolCallProgress, ToolCallStart, ToolCallUpdate,
                        PermissionOption, PromptCapabilities, Usage, UsageUpdate)


class Fixture:
    def __init__(self, home, resume):
        self.home, self.resume = Path(home), resume
        self.home.mkdir(parents=True, exist_ok=True)
        self.cancelled = asyncio.Event()

    def on_connect(self, connection):
        self.client = connection

    def record(self, kind, **values):
        with (self.home / 'operations.jsonl').open('a') as stream:
            stream.write(json.dumps({'kind': kind, **values}) + '\n')

    async def initialize(self, protocol_version, client_capabilities=None, **kwargs):
        assert protocol_version == 1
        assert not client_capabilities.terminal
        assert not client_capabilities.fs.read_text_file and not client_capabilities.fs.write_text_file
        result = InitializeResponse(protocol_version=1, agent_capabilities=AgentCapabilities(
            session_capabilities=SessionCapabilities(
                resume=SessionResumeCapabilities() if self.resume else None)),
            field_meta={'com.microsoft.amplifier.approval-policy': {
                'version': 1, 'owner': 'instance', 'producer': 'fixture/v1', 'reusableRequests': True}})
        if (self.home / 'allowed-project').exists():
            result.agent_capabilities.session_capabilities.additional_directories = SessionAdditionalDirectoriesCapabilities()
        if (self.home / 'media-capabilities').exists():
            result.agent_capabilities.prompt_capabilities = PromptCapabilities(image=True, embedded_context=True, audio=True)
        if (self.home / 'awareness').exists():
            result.field_meta.update(steering={'supported': True})
            result.field_meta['io.github.bkrabach.agent-instance'] = {
                'inputContinuity': {'awareness': {'version': 1, 'activeOnly': True, 'promptIdRequired': True}}}
        if (self.home / 'advertise-instance').exists():
            namespace = 'com.microsoft.amplifier.agent-instance'
            self.record('instance-offer', offered=kwargs.get(namespace))
            result.field_meta[namespace] = {'version': 1, 'agentId': 'public:upgraded-peer'}
        return result

    def activate(self, roots):
        self.project = None
        if roots:
            if roots != [(self.home / 'allowed-project').read_text()]:
                raise RequestError(-32602, 'Fixture root not allowed')
            self.project = Path(roots[0])
        return {'additionalDirectories': roots} if roots else {}

    async def new_session(self, cwd, mcp_servers=None, additional_directories=None, **kwargs):
        scope = self.activate(additional_directories)
        identity = str(uuid.uuid4())
        (self.home / identity).write_text(cwd)
        self.record('new', sessionId=identity, cwd=cwd, **scope)
        return NewSessionResponse(session_id=identity)

    async def resume_session(self, session_id, cwd, mcp_servers=None, additional_directories=None, **kwargs):
        assert self.resume and (self.home / session_id).read_text() == cwd
        self.record('resume', sessionId=session_id, **self.activate(additional_directories))
        return ResumeSessionResponse()

    async def prompt(self, session_id, prompt, **kwargs):
        text = prompt[-1].text
        self.record('prompt', sessionId=session_id, text=text,
                    **({'context': [block.text for block in prompt[:-1] if block.type == 'text']}
                       if len(prompt) > 1 else {}))
        if (self.home / 'media-capabilities').exists():
            self.record('content', blocks=[block.model_dump(mode='json', by_alias=True, exclude_none=True)
                                           for block in prompt])
        self.cancelled.clear()
        if text == 'read project marker':
            text = (self.project / 'marker.txt').read_text() if self.project else 'no project'
        if text == 'drop-after-effect':
            os._exit(7)
        if text == 'drop-once':
            marker = self.home / 'dropped-once'
            if not marker.exists():
                marker.write_text('dropped')
                os._exit(7)
        if text == 'observe-tools-and-usage':
            await self.client.session_update(session_id=session_id,
                update=AgentThoughtChunk(content=TextContentBlock(text='private chain of thought')))
            await self.client.session_update(session_id=session_id,
                update=UsageUpdate(used=1200, size=1000000, field_meta={'io.github.bkrabach.agent-runtime': {
                    'kind': 'llm', 'callId': 'llm-1', 'phase': 'running',
                    'provider': 'gemini', 'model': 'gemini-4-hydrogen'}}))
            await self.client.session_update(session_id=session_id,
                update=ToolCallStart(tool_call_id='tc-1', title='workiq / fetch', name='fetch', kind='fetch',
                    status='in_progress', raw_input={'entityUrls': ['/me'], 'apiKey': 'top-secret'}))
            await self.client.session_update(session_id=session_id,
                update=ToolCallProgress(tool_call_id='tc-1', status='completed',
                    raw_output={'user': 'brian@example.com'}))
            await self.client.session_update(session_id=session_id,
                update=ToolCallStart(tool_call_id='tc-2', title='workiq / delete', kind='delete',
                    status='pending', raw_input={'id': 'msg-9'}))
            await self.client.session_update(session_id=session_id,
                update=ToolCallProgress(tool_call_id='tc-2', status='failed',
                    content=[ContentToolCallContent(type='content', content=TextContentBlock(text='Mailbox error 503'))]))
            await self.client.session_update(session_id=session_id,
                update=SessionUpdateCompactionUpdate(compaction_id='cmp-1', status='in_progress'))
            await self.client.session_update(session_id=session_id,
                update=SessionUpdateCompactionUpdate(compaction_id='cmp-1', status='completed'))
            await self.client.session_update(session_id=session_id,
                update=UsageUpdate(used=1800, size=1000000, cost=Cost(amount=0.004, currency='USD'),
                    field_meta={'io.github.bkrabach.agent-runtime': {
                        'kind': 'llm', 'callId': 'llm-1', 'phase': 'completed',
                        'provider': 'gemini', 'model': 'gemini-4-hydrogen', 'elapsedMs': 450,
                        'usage': {'inputTokens': 1000, 'outputTokens': 200, 'cacheReadTokens': 300,
                                  'reasoningTokens': 50, 'totalTokens': 1200}}}))
            await self.client.session_update(session_id=session_id,
                update=AgentMessageChunk(content=TextContentBlock(text='Done checking inbox.')))
            return PromptResponse(stop_reason='end_turn')
        if text == 'observe-plain-usage':
            await self.client.session_update(session_id=session_id,
                update=UsageUpdate(used=4096, size=128000))
            await self.client.session_update(session_id=session_id,
                update=AgentMessageChunk(content=TextContentBlock(text='Plain reply.')))
            return PromptResponse(stop_reason='end_turn', usage=Usage(
                input_tokens=400, output_tokens=100, total_tokens=500,
                cached_read_tokens=50, thought_tokens=10))
        if text == 'observe-plain-context-only':
            await self.client.session_update(session_id=session_id,
                update=UsageUpdate(used=2048, size=128000))
            await self.client.session_update(session_id=session_id,
                update=AgentMessageChunk(content=TextContentBlock(text='Context only.')))
            return PromptResponse(stop_reason='end_turn')
        if text == 'stop-max-turn-requests':
            await self.client.session_update(session_id=session_id,
                update=ToolCallStart(tool_call_id='tc-limit', title='workiq / archive', kind='edit',
                    status='in_progress', raw_input={'id': '1'}))
            await self.client.session_update(session_id=session_id,
                update=ToolCallProgress(tool_call_id='tc-limit', status='completed', raw_output={'ok': True}))
            return PromptResponse(stop_reason='max_turn_requests', field_meta={
                'io.github.bkrabach.agent-runtime': {
                    'stopCause': 'tool_call_budget', 'modelCalls': 2, 'toolCalls': 1,
                    'usage': {'inputTokens': 500, 'outputTokens': 80, 'totalTokens': 580}}})
        if text == 'stop-max-tokens':
            return PromptResponse(stop_reason='max_tokens')
        if text == 'stop-refusal':
            return PromptResponse(stop_reason='refusal')
        if text == 'stop-end-turn-empty':
            return PromptResponse(stop_reason='end_turn')
        if text.startswith('[Requested return '):
            if (self.home / 'return-silent').exists():
                return PromptResponse(stop_reason='end_turn')
            if (self.home / 'return-fail').exists():
                os._exit(7)
        if text == 'stop-cancelled-empty':
            return PromptResponse(stop_reason='cancelled')
        if text.startswith('permission'):
            options = [PermissionOption(option_id='allow-this', name='Allow once', kind='allow_once'),
                       PermissionOption(option_id='deny-this', name='Deny', kind='reject_once')]
            if text != 'permission':
                options.insert(0, PermissionOption(option_id='remember-this', name='Always allow matching request', kind='allow_always'))
            if text == 'permission-always-only':
                options = options[:1]
            if text == 'permission-multiline-rich':
                long_command = '\n'.join(f'echo "step {i:02d} -- checking deployment target /srv/app/release-{i:02d}"' for i in range(1, 25))
                tool_call = ToolCallUpdate(
                    tool_call_id='synthetic-rich',
                    title='Run shell command: echo "step 01..."',
                    kind='execute',
                    raw_input={'command': long_command, 'cwd': str(self.home)},
                    content=[
                        ContentToolCallContent(type='content', content=TextContentBlock(
                            text='Execute multi-step deployment script:\n' + long_command)),
                        FileEditToolCallContent(type='diff', path=str(self.home / 'deploy.sh'),
                            old_text='echo old', new_text='echo new'),
                    ],
                    locations=[ToolCallLocation(path=str(self.home / 'deploy.sh'), line=12)],
                )
            elif text == 'permission-inherit-start':
                full_script = '\n'.join(f'line_{i}=value_{i}' for i in range(1, 16))
                await self.client.session_update(session_id=session_id,
                    update=ToolCallStart(tool_call_id='synthetic-inherit', title='Run deployment script',
                        kind='execute', status='pending',
                        raw_input={'command': full_script, 'scope': 'workspace'},
                        locations=[ToolCallLocation(path=str(self.home / 'run.sh'), line=4)]))
                tool_call = ToolCallUpdate(tool_call_id='synthetic-inherit',
                    title='Run deployment script: line_1=value_1...')
            elif text == 'permission-upstream-truncated':
                tool_call = ToolCallUpdate(tool_call_id='synthetic-upstream',
                    title='Run bash command: git commit -m "Refactor approval card...',
                    field_meta={'truncation': {'truncated': True, 'originalUnavailable': True}})
            elif text == 'permission-meta-truncated':
                tool_call = ToolCallUpdate(tool_call_id='synthetic-meta',
                    title='Run bash command',
                    raw_input={'command': 'echo partial'},
                    field_meta={'truncated': True})
            elif text == 'permission-ellipsis-title':
                tool_call = ToolCallUpdate(tool_call_id='synthetic-ellipsis',
                    title='Checking deployment status\u2026')
            elif text == 'permission-nested-meta':
                tool_call = ToolCallUpdate(tool_call_id='synthetic-nested-meta',
                    title='Searching the web...',
                    field_meta={'vendor': {'previousResult': {'truncated': True}}})
            elif text in {'permission-host-oversized', 'permission-host-oversized-repeat'}:
                huge = 'A' * 70000
                tool_call = ToolCallUpdate(tool_call_id='synthetic-huge',
                    title='Run oversized command',
                    raw_input={'command': huge})
            elif text == 'permission-host-oversized-fields':
                options = [
                    PermissionOption(option_id='allow-this', name='Allow ' + ('X' * 2500), kind='allow_once'),
                    PermissionOption(option_id='deny-this', name='Deny', kind='reject_once'),
                ]
                tool_call = ToolCallUpdate(
                    tool_call_id='synthetic-huge-fields',
                    title='T' * 70000,
                    locations=[
                        ToolCallLocation(path='/very/long/' + ('p' * 1200) + f'/file_{i}.py', line=i)
                        for i in range(80)
                    ],
                    content=[
                        ContentToolCallContent(type='content', content=TextContentBlock(text='Inspect image attachment')),
                        ContentToolCallContent(type='content', content=ImageContentBlock(
                            type='image', mime_type='image/png', data='I' * 100000)),
                    ],
                )
            else:
                tool_call = ToolCallUpdate(tool_call_id='synthetic', title='Synthetic permission',
                    raw_input={'path': str(self.home / 'reviewed.txt')},
                    field_meta={'com.microsoft.amplifier.approval-policy': {
                        'version': 1, 'producer': 'fixture/v1', 'key': 'a' * 64,
                        'allowOptionId': 'allow-this', 'description': 'Write the same reviewed file.',
                        'authorityLifetime': 'invalid' if text == 'permission-invalid-lifetime' else 'request'}})
            request = asyncio.create_task(self.client.request_permission(session_id=session_id,
                tool_call=tool_call, options=options))
            cancelled = asyncio.create_task(self.cancelled.wait())
            try:
                if text == 'permission-host-oversized-repeat':
                    repeated = False
                    while not request.done() and not self.cancelled.is_set():
                        if not repeated and (self.home / 'repeat').exists():
                            repeated = True
                            await self.client.session_update(session_id=session_id,
                                update=ToolCallProgress(tool_call_id='synthetic-huge',
                                    title='Run oversized command',
                                    raw_input={'command': 'A' * 70000}))
                            (self.home / 'repeated').write_text('ok')
                        if (self.home / 'mutate').exists():
                            await self.client.session_update(session_id=session_id,
                                update=ToolCallProgress(tool_call_id='synthetic-huge',
                                    title='Run oversized command',
                                    raw_input={'command': ('A' * 69999) + 'B'}))
                            break
                        await asyncio.sleep(.01)
                if text in {'permission-withdraw', 'permission-changed', 'permission-cancel-request'}:
                    while not (self.home / 'withdraw').exists() and not self.cancelled.is_set():
                        await asyncio.sleep(.01)
                    if text == 'permission-cancel-request':
                        # The official SDK emits $/cancel_request for this exact
                        # pending RPC. Keep the prompt open to prove withdrawal
                        # does not depend on a tool update or end of turn.
                        request.cancel()
                        await asyncio.gather(request, return_exceptions=True)
                        self.record('permission-cancelled')
                        while not (self.home / 'release').exists() and not self.cancelled.is_set():
                            await asyncio.sleep(.01)
                        return PromptResponse(stop_reason='end_turn')
                    progress = ({'raw_input': {'path': str(self.home / 'different.txt')}}
                                if text == 'permission-changed' else {'status': 'failed'})
                    await self.client.session_update(session_id=session_id,
                        update=ToolCallProgress(tool_call_id='synthetic', **progress))
                done, _ = await asyncio.wait([request, cancelled], return_when=asyncio.FIRST_COMPLETED)
                if request not in done:
                    if text == 'permission-stop-leaves-request':
                        # A peer may settle its prompt without explicitly
                        # cancelling an earlier permission RPC. Keep it alive
                        # until the host retires the now-terminal request.
                        self.left_open_permission = request
                        def retired(task):
                            error = None if task.cancelled() else task.exception()
                            self.record('permission-left-open-retired',
                                cancelled=task.cancelled(), error=type(error).__name__ if error else None)
                        request.add_done_callback(retired)
                        return PromptResponse(stop_reason='cancelled')
                    request.cancel()
                    await asyncio.gather(request, return_exceptions=True)
                    return PromptResponse(stop_reason='cancelled')
                result = request.result()
            finally:
                cancelled.cancel()
                await asyncio.gather(cancelled, return_exceptions=True)
            self.record('permission', outcome=result.outcome.model_dump(mode='json', by_alias=True, exclude_none=True))
        await self.client.session_update(session_id=session_id,
            update=AgentMessageChunk(content=TextContentBlock(text='Reply: ')))
        if text == 'wait-for-stop':
            await self.cancelled.wait()
            return PromptResponse(stop_reason='cancelled')
        if text in {'wait-for-release', 'wait-then-drop'}:
            while not (self.home / 'release').exists() and not self.cancelled.is_set():
                await asyncio.sleep(.01)
            if self.cancelled.is_set():
                return PromptResponse(stop_reason='cancelled')
            if text == 'wait-then-drop':
                os._exit(7)
        await self.client.session_update(session_id=session_id,
            update=AgentMessageChunk(content=TextContentBlock(text=text)))
        return PromptResponse(stop_reason='end_turn')

    async def cancel(self, session_id, **kwargs):
        self.record('cancel', sessionId=session_id)
        self.cancelled.set()

    async def ext_method(self, method, params):
        if method != 'session/steering':
            raise RequestError(-32601, 'Unsupported fixture method')
        steering = params['_meta']['steering']
        self.record('steering', inputId=steering['inputId'], activePromptId=steering['activePromptId'],
                    text=params['prompt'][0]['text'])
        text = params['prompt'][0]['text']
        if text == 'steering-drop':
            os._exit(7)
        return {'status': 'promptRequired' if text == 'steering-refuse' else 'injected',
                '_meta': {'steering': {'inputId': steering['inputId']}}}


if __name__ == '__main__':
    asyncio.run(run_agent(Fixture(sys.argv[1], '--no-resume' not in sys.argv), use_unstable_protocol=True))
