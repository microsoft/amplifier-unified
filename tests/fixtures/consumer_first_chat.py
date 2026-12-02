"""Actual packaged Work worker; real OpenAI provider against synthetic loopback inference."""
import argparse,asyncio,errno,json,os,socket,subprocess,sys,threading,time,uuid
from http.server import BaseHTTPRequestHandler,ThreadingHTTPServer
from pathlib import Path

def local_browser_boundary(payload, digest, task):
    """Probe the composed local-trust action before any provider/worker setup."""
    root=task/'local-trust-absent'; home=root/'app'
    request_path=task/'local-trust-request.json'
    result={'schemaVersion':1,'action':'local-browser-trust','ok':False}
    request_created=False
    try:
        if os.path.lexists(root) or os.path.lexists(home):
            raise RuntimeError('Local-trust boundary requires an absent owned installation')
        request={'schemaVersion':1,'action':'local-browser-trust','root':str(root),'home':str(home),
                 'origin':'https://localhost:8941','caFingerprint':':'.join(['00']*32),
                 'leafFingerprint':':'.join(['00']*32)}
        descriptor=os.open(request_path,os.O_WRONLY|os.O_CREAT|os.O_EXCL,0o600)
        request_created=True
        with os.fdopen(descriptor,'w') as stream:
            json.dump(request,stream)
        completed=subprocess.run([sys.executable,'-B','-I','-m','amplifier_web.consumer_setup',
                                  '--request',str(request_path)],capture_output=True,timeout=45)
        result['exitCode']=completed.returncode
        if len(completed.stdout)>65536:
            raise RuntimeError('Local-trust boundary returned an oversized response')
        response=json.loads(completed.stdout)
        result['response']=response
        if (completed.returncode==0 or not isinstance(response,dict)
                or type(response.get('schemaVersion')) is not int or response['schemaVersion']!=1
                or response.get('action')!='local-browser-trust' or response.get('ok') is not False
                or response.get('trust')!='not_requested' or not isinstance(response.get('message'),str)
                or not response['message']):
            raise RuntimeError('The composed payload did not recognize the local-trust refusal boundary')
        if os.path.lexists(root) or os.path.lexists(home):
            raise RuntimeError('Local-trust preview created an installation')
        validate_bundle(payload,expected_sha256=digest)
        result.update(ok=True,installationAbsent=True,payloadUnchanged=True)
    except Exception as error:
        result.update(errorType=type(error).__name__,error=str(error))
        raise
    finally:
        if request_created: request_path.unlink(missing_ok=True)
        (task/'local-browser-trust-result.json').write_text(json.dumps(result,indent=2))

def qualified_home(home, payload, digest, task):
    """Use only the Windows fixture's real, unactivated owned generation."""
    from amplifier_web.consumer_updates import runtime_qualification, runtime_delivery
    from amplifier_web.consumer_runtime import load_runtime
    home = home.absolute()
    if (sys.platform != 'win32' or home != task.parent / 'app'
            or home.resolve(strict=True) != home or not home.is_dir()):
        raise ValueError('Use the existing owned Windows qualification home')
    runtime = load_runtime(payload, expected_sha256=digest)
    qualification, _ = runtime_qualification(home, payload)
    runtime_delivery(runtime, qualification)
    return home

parser=argparse.ArgumentParser(description=__doc__)
parser.add_argument('--payload',type=Path,required=True)
parser.add_argument('--manifest-sha256',required=True)
parser.add_argument('--output',type=Path,required=True)
parser.add_argument('--qualified-home',type=Path,help='Existing canonical staged generation owner, Windows only')
parser.add_argument('--windows-firewall-group',help='Existing exact group owned by the native installation fixture')
parser.add_argument('--linux-host-network-namespace',help='Original namespace observed before unshare by the owning fixture')
args=parser.parse_args()
payload=args.payload.resolve(); digest=args.manifest_sha256; task=args.output.resolve()
# Prove the maintained platform boundary, not just one failed website request.
# Linux uses a fresh namespace; Mac uses a process-tree Seatbelt policy.
# Windows proves active rules for every shipped executable and states that
# narrower per-program boundary explicitly in the result.
if sys.platform=='linux':
    import runpy
    proof=runpy.run_path(str(Path(__file__).with_name('consumer_linux_network.py')))['prove']
    isolation=proof(args.linux_host_network_namespace)
elif sys.platform=='darwin':
    isolation='macos-seatbelt-loopback-only'
    for family,address in ((socket.AF_INET,'1.1.1.1'),(socket.AF_INET6,'2606:4700:4700::1111')):
        for kind in (socket.SOCK_STREAM,socket.SOCK_DGRAM):
            with socket.socket(family,kind) as probe:
                probe.settimeout(1)
                try:
                    if kind==socket.SOCK_STREAM: probe.connect((address,443))
                    else: probe.sendto(b'consumer-isolation-probe',(address,443))
                except OSError as error:
                    if error.errno!=errno.EPERM:
                        raise RuntimeError('External IP access was not positively denied by macOS') from error
                else: raise RuntimeError('Run under the consumer loopback-only macOS profile')
elif sys.platform=='win32':
    import runpy
    proof=runpy.run_path(str(Path(__file__).with_name('consumer_windows_network.py')))['prove']
    isolation=proof(payload,args.windows_firewall_group)
else:
    raise RuntimeError('No qualified process network isolation for this platform')
if sys.platform=='win32':
    from amplifier_web.windows_files import directory
    if task.exists(): raise RuntimeError('Use a new owned first-chat folder')
    with directory(task,owned_root=task,create=True): pass
else:
    task.mkdir(parents=True,exist_ok=False)
from amplifier_web.consumer_bundles import validate_bundle
initial=validate_bundle(payload,expected_sha256=digest)
import runpy
fixture_diagnostics=runpy.run_path(str(Path(__file__).with_name('consumer_fixture_diagnostics.py')))
payload_before=fixture_diagnostics['payload_snapshot'](payload)
(task/'payload-before.json').write_text(json.dumps(payload_before,indent=2))
if Path(sys.executable).resolve()!=(payload/initial['python']).resolve():
    raise RuntimeError('Run using this payload private interpreter')
if sys.platform=='darwin':
    local_browser_boundary(payload,digest,task)
for key in list(os.environ):
    if key.lower() in {'http_proxy','https_proxy','all_proxy'}: os.environ.pop(key)
state=(qualified_home(args.qualified_home,payload,digest,task) if args.qualified_home else task/'first-chat-home')
shared=task/'first-chat-shared'; workspace=task/'first-chat-workspace'
for path in ((shared,workspace) if args.qualified_home else (state,shared,workspace)):
    if sys.platform=='win32':
        with directory(path,owned_root=task,create=True): pass
    else: path.mkdir(parents=True,exist_ok=True)
os.environ.update(AMPLIFIER_WEB_HOME=str(state),AMPLIFIER_HOME=str(shared),AMPLIFIER_CONSUMER_BUNDLE=str(payload),AMPLIFIER_CONSUMER_BUNDLE_SHA256=digest,AMPLIFIER_RUNTIME_IMMUTABLE='1',PYTHONDONTWRITEBYTECODE='1',NO_PROXY='127.0.0.1,localhost')
network_blocked=False
try:
    with socket.create_connection(('1.1.1.1',443),timeout=1): pass
except OSError: network_blocked=True
if not network_blocked: raise RuntimeError('Run only in the isolated network namespace')
requests=[]
MARKER='Packaged Work completed this synthetic offline turn.'
class Fixture(BaseHTTPRequestHandler):
    def log_message(self,*args): pass
    def reply(self,data,status=200):
        content=json.dumps(data).encode();self.send_response(status);self.send_header('Content-Type','application/json');self.send_header('Content-Length',str(len(content)));self.end_headers();self.wfile.write(content)
    def do_GET(self):
        requests.append({'method':'GET','path':self.path})
        if self.path.endswith('/models'): self.reply({'object':'list','data':[{'id':'gpt-4.1-mini','object':'model','created':0,'owned_by':'fixture'}]})
        else: self.reply({'error':{'message':'Unsupported fixture route'}},404)
    def do_POST(self):
        data=json.loads(self.rfile.read(int(self.headers.get('Content-Length','0'))))
        requests.append({'method':'POST','path':self.path,'model':data.get('model'),'stream':data.get('stream',False),'inputCount':len(data.get('input',[]))})
        if self.path.endswith('/responses/input_tokens'):
            self.reply({'object':'response.input_tokens','input_tokens':2000});return
        if self.path.endswith('/responses'):
            if data.get('stream'): raise RuntimeError('Fixture configured for nonstreaming provider transport')
            response={'id':'resp_'+uuid.uuid4().hex,'object':'response','created_at':int(time.time()),'status':'completed','error':None,'incomplete_details':None,'model':data.get('model','gpt-4.1-mini'),'output':[{'id':'msg_'+uuid.uuid4().hex,'type':'message','role':'assistant','status':'completed','content':[{'type':'output_text','text':MARKER,'annotations':[]}]}],'parallel_tool_calls':True,'tool_choice':'auto','tools':[],'usage':{'input_tokens':2000,'input_tokens_details':{'cached_tokens':0},'output_tokens':10,'output_tokens_details':{'reasoning_tokens':0},'total_tokens':2010}}
            self.reply(response);return
        self.reply({'error':{'message':'Unsupported fixture route'}},404)
server=ThreadingHTTPServer(('127.0.0.1',0),Fixture)
thread=threading.Thread(target=server.serve_forever,daemon=True);thread.start()
(shared/'settings.yaml').write_text('''bundle:
  active: work
config:
  providers:
    - module: provider-openai
      source: git+https://github.com/microsoft/amplifier-module-provider-openai@main
      config:
        api_key: consumer-unused-synthetic-key
        default_model: gpt-4.1-mini
        base_url: http://127.0.0.1:PORT/v1
        use_streaming: false
        max_retries: 0
'''.replace('PORT',str(server.server_port)))
async def main():
    from amplifier_web.runtime import RuntimeManager
    from amplifier_web.service import AppService
    from amplifier_web.management import Management
    manager=RuntimeManager(startup_timeout=120,preparation_timeout=120)
    app=AppService(state,manager,workspace=workspace); app.management=Management(app)
    manager.app_bridge=app.app_bridge
    await app.dispatch('session.create',{'workspace':str(workspace),'bundle':'work'})
    session=app._session()
    events=[];done=asyncio.Event();start=time.monotonic(); result={}
    async def emit(kind,data):
        events.append({'type':kind,**data})
        await app.on_runtime_event(kind,data)
        if kind=='runtime.generation' and data.get('event') in {'generation.finished','generation.failed'}: done.set()
    try:
        selected=manager._consumer_runtime(None,home=state,session=session)
        if selected is None: raise RuntimeError('Ordinary Work/OpenAI settings did not select packaged runtime')
        result['command']=manager._command(None,home=state,packaged=selected)
        if result['command'][0]!=str(selected.python): raise RuntimeError('Worker did not select packaged Python')
        result['initialSessionConfigurationExists']=(state/'sessions'/session['id']/'configuration.json').exists()
        input_id='packaged-first-chat-'+uuid.uuid4().hex
        result['ack']=await asyncio.wait_for(manager.send(session,'Reply briefly to verify the installed Work chat.',input_id,emit),150)
        await asyncio.wait_for(done.wait(),90)
        finished=[e for e in events if e['type']=='runtime.generation' and e.get('event')=='generation.finished']
        replies=[e for e in events if e['type']=='assistant.message']
        if not finished or not any(MARKER in e.get('text','') for e in replies): raise RuntimeError('Worker did not report the synthetic response and completed generation')
        result.update(ok=True,elapsedSeconds=round(time.monotonic()-start,3),source=json.loads((payload/'bundle.json').read_text())['source'],profile='work',provider='provider-openai',inference='synthetic OpenAI-protocol fixture on loopback',externalNetworkBlocked=True,isolation=isolation,workerIdentity=manager.workers[session['id']].get('native_worker_pid'),readyReports=[e.get('report') for e in events if e['type']=='runtime.status' and e.get('status')=='ready'],requests=requests,completedGenerations=len(finished),assistantTexts=[e['text'] for e in replies],sessionId=session['id'])
    except BaseException as exc:
        result.update(ok=False,errorType=type(exc).__name__,error=str(exc),requests=requests)
        raise
    finally:
        result['events']=events
        result['workerStderr']={sid:row.get('stderr',[]) for sid,row in manager.workers.items()}
        import runpy
        capture=runpy.run_path(str(Path(__file__).with_name('consumer_fixture_diagnostics.py')))['startup_diagnostics']
        result['startupDiagnostics']=capture(state,events)
        # Keep startup evidence even if later cleanup or inventory validation
        # itself fails. This fixture has only synthetic state and credentials.
        (task/'first-chat-result.json').write_text(json.dumps(result,indent=2,default=str))
        await asyncio.wait_for(app.close(),45)
        result['workersExited']=all(row['process'].returncode is not None for row in manager.workers.values())
        payload_after=fixture_diagnostics['payload_snapshot'](payload)
        (task/'payload-after.json').write_text(json.dumps(payload_after,indent=2))
        result['payloadChanges']=fixture_diagnostics['payload_changes'](payload_before,payload_after)
        (task/'first-chat-result.json').write_text(json.dumps(result,indent=2,default=str))
        validate_bundle(payload,expected_sha256=digest)
        result['payloadUnchanged']=True
        if not result['workersExited']: raise RuntimeError('Owned worker did not exit')
        (task/'first-chat-result.json').write_text(json.dumps(result,indent=2,default=str))
        print(json.dumps({k:v for k,v in result.items() if k not in {'events','workerStderr'}},default=str),flush=True)
try: asyncio.run(main())
finally: server.shutdown();server.server_close();thread.join(timeout=5)
