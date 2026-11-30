"""Public MCP fixture: synthetic shared device, no browser/native input."""
import asyncio
import json
from pathlib import Path
import sys
from mcp.server import MCPServer
from mcp.types import CallToolResult, TextContent, ImageContent

server = MCPServer('Amplifier Reach fixture')
folder = Path(sys.argv[1])
folder.mkdir(exist_ok=True)
PNG='iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAIAAACQd1PeAAAADElEQVR4nGP4z8AAAAMBAQDJ/pLvAAAAAElFTkSuQmCC'
TARGET={'id':'owned-page','kind':'browser','document':'exact-document'}
TARGETS=[TARGET,{'id':'second-page','kind':'browser','document':'second-document'}]
DECISIONS={}

@server.tool()
async def amplifier_reach_call(method: str, params: dict | None = None, request_id: str | None = None) -> CallToolResult:
    params=params or {}
    if method.startswith('caller.') and set(params) - ({'section'} if method == 'caller.handoff' else {'require_native','profile_id'} if method == 'caller.readiness' else set()):
        raise TypeError('Unexpected caller parameter')
    if method == 'caller.readiness':
        native = (folder/'mac-needs-access').exists()
        value={'ready':not (native and params.get('require_native')), 'status':'needs_setup' if native and params.get('require_native') else 'ready',
            'device':{'device_id':'fixture','access_mode':'full-computer' if native else 'browser-only'},
            'capabilities':{'native':{'platform':'macos'}} if native else {},
            'issues':[{'code':'native_setup_required','missing':['screen_capture']}] if native and params.get('require_native') else []}
    elif method == 'native.request_permissions':
        (folder/'permission-requested').write_text(params['kind'])
        value={'requested':True}
    elif method == 'browser.open': value={'request_id':request_id, 'device_id':'fixture', 'result':{'target':TARGETS[1]}}
    elif method == 'browser.targets': value=TARGETS
    elif method == 'caller.handoff': value={'url':'http://127.0.0.1:7331/#handoff=SECRET','local_only':True}
    elif method == 'browser.observe':
        target=params.get('target')
        if target not in TARGETS: raise ValueError('Unknown synthetic target')
        return CallToolResult(content=[TextContent(type='text',text=json.dumps({'target':target,'geometry':{'width':1,'height':1}})),ImageContent(type='image',data=PNG,mimeType='image/png')])
    elif method == 'browser.action':
        (folder/'started').write_text(params['task'])
        while not (folder/'interrupt').exists(): await asyncio.sleep(.02)
        value={'status':'interrupted','effect':'unknown','target':TARGET,'work':{'generation':1}}
    else: value={'target':TARGET,'value':params}
    return CallToolResult(content=[TextContent(type='text',text=json.dumps(value))])

@server.tool()
def amplifier_reach_interrupt(scope: str = 'device') -> dict:
    (folder/'interrupt').write_text(scope)
    if scope in DECISIONS:
        DECISIONS[scope].set()
    return {'interrupted':True,'scope':scope}

@server.tool()
async def amplifier_reach_decide(request: dict, task_id: str) -> dict:
    event = DECISIONS['task:' + task_id] = asyncio.Event()
    (folder / 'decision-started').write_text(task_id)
    try:
        await event.wait()
        return {'status':'interrupted', 'effect':'none', 'same_process':True}
    finally:
        DECISIONS.pop('task:' + task_id, None)

@server.tool()
def amplifier_reach_methods() -> dict:
    return {'methods':['browser.observe','browser.action']}

if __name__=='__main__': server.run()
