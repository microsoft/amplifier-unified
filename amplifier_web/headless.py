"""One-shot, pipeline and direct-tool workflows over the same app actions."""
from __future__ import annotations

import asyncio
from dataclasses import dataclass
import json
from pathlib import Path
import ssl
import sys
from types import SimpleNamespace
import uuid
import aiohttp
from aiohttp import web
from .session_navigation import is_top_level


@dataclass(frozen=True)
class _HostTarget:
    base: str
    ssl_option: ssl.SSLContext | aiohttp.Fingerprint | None = None
    host_header: str | None = None
    trust_env: bool = True
    local_bind: bool = False


def _app_owned_tls(config: dict) -> bool:
    return (config["tls"].get("cert"), config["tls"].get("key")) == (
        "config/tls/leaf.crt", "config/tls/leaf.key")


def _connection_context(data_dir: Path, config: dict) -> ssl.SSLContext | None:
    if config["tls"]["method"] == "none":
        return None
    if not _app_owned_tls(config):
        return ssl.create_default_context()
    ca = data_dir / "config" / "tls" / "ca.crt"
    if not ca.is_file():
        raise ValueError("Configured HTTPS requires the app-owned local CA.")
    return ssl.create_default_context(cafile=str(ca))


def _local_probe_targets(data_dir: Path, config: dict) -> tuple[list[str], aiohttp.Fingerprint | None]:
    """Resolve local numeric listener targets using the canonical health/owner rules."""
    from .browser_entry import is_windows, _owner_probe_targets
    from .update_readiness import probe_targets
    effective = {"bind": ["127.0.0.1"], **config}
    if is_windows() and effective["tls"]["method"] == "ca" and _app_owned_tls(effective):
        # On Windows, app-owned HTTPS uses the private leaf-pin boundary rather
        # than generic pathname reads. HTTP and supplied TLS still use the
        # standard local bind probe without triggering BrowserEntryUnavailable.
        return _owner_probe_targets(data_dir, effective)
    manager = SimpleNamespace(home=data_dir, service=SimpleNamespace(
        server_config=effective, port=effective["port"]))
    return probe_targets(manager)


def _connection_targets(data_dir: Path, config: dict, context: ssl.SSLContext | None) -> list[_HostTarget]:
    """Configured public origins use CA/system trust; local binds follow without weakening trust."""
    from .browser_entry import BrowserEntryUnavailable
    targets: list[_HostTarget] = []
    seen: set[str] = set()
    for origin in config["public_origins"]:
        if origin not in seen:
            seen.add(origin)
            targets.append(_HostTarget(origin, ssl_option=context, trust_env=True))
    host_header = f"localhost:{config['port']}"
    urls: list[str] = []
    pin: aiohttp.Fingerprint | None = None
    try:
        urls, pin = _local_probe_targets(data_dir, config)
    except BrowserEntryUnavailable:
        # On Windows, app-owned HTTPS uses the private leaf-pin boundary; never
        # silently downgrade a private-boundary refusal to a pathname ca.crt read
        # when no explicit public_origins exist.
        if not targets:
            raise
    except (OSError, ValueError):
        # A staged/incomplete TLS certificate (e.g. method=ca with empty cert or
        # missing leaf.crt) cannot be leaf-pinned, so fall back to configured
        # public origins or local bind targets verified by context without
        # leaking an unhandled OSError traceback.
        if not targets:
            from .update_readiness import probe_targets
            unpinned_config = {"bind": ["127.0.0.1"], **config, "tls": {"method": "none", "cert": "", "key": ""}}
            scheme = "https" if config["tls"]["method"] != "none" else "http"
            try:
                raw_urls, _ = probe_targets(SimpleNamespace(home=data_dir, service=SimpleNamespace(
                    server_config=unpinned_config, port=config["port"])))
                urls = [
                    f"{scheme}{url.removeprefix('http')}" if scheme == "https" else url
                    for url in raw_urls
                ]
            except (OSError, ValueError):
                urls = []
    # Pin the exact configured leaf certificate for local numeric bind targets so
    # custom CA/DNS or non-127.0.0.1/IPv6 deployments authenticate locally without
    # routing the control token through a proxy or loosening TLS verification.
    # Public origins remain first and keep CA/system verification; if a configured
    # public origin already failed TLS certificate verification, local pinning is
    # never used to bypass that certificate error.
    local_ssl = pin if pin is not None else context
    plain_loopback = f"http://127.0.0.1:{config['port']}"
    for url in urls:
        base = url.removesuffix("/api/health")
        if base not in seen:
            seen.add(base)
            target_host_header = None if (local_ssl is None and base == plain_loopback) else host_header
            targets.append(_HostTarget(base, ssl_option=local_ssl, host_header=target_host_header,
                                       trust_env=False, local_bind=True))
    if not targets:
        scheme = "https" if config["tls"]["method"] != "none" else "http"
        targets.append(_HostTarget(f"{scheme}://127.0.0.1:{config['port']}", ssl_option=context,
                                   trust_env=False, local_bind=True))
    return targets


def _client_connector(context: ssl.SSLContext | None) -> aiohttp.TCPConnector:
    return aiohttp.TCPConnector(ssl=context) if context is not None else aiohttp.TCPConnector()


async def _existing_host(client: aiohttp.ClientSession, origins: list[str | _HostTarget], data_identity: str,
                         *, local_client: aiohttp.ClientSession | None = None):
    """Find a configured host with the app's identity, never trusting port ownership."""
    invalid_host = False
    public_verification_error = None
    verification_error = None
    for entry in origins:
        target = entry if isinstance(entry, _HostTarget) else _HostTarget(entry)
        if public_verification_error is not None and target.local_bind and isinstance(target.ssl_option, aiohttp.Fingerprint):
            # A configured public origin already failed CA/hostname verification;
            # do not bypass that failure with a pinned local bind fallback.
            continue
        active_client = client if (target.trust_env or local_client is None) else local_client
        request_kwargs = {"timeout": aiohttp.ClientTimeout(total=2), "allow_redirects": False}
        if isinstance(entry, _HostTarget):
            if target.ssl_option is not None:
                request_kwargs["ssl"] = target.ssl_option
            if target.host_header:
                request_kwargs["headers"] = {"Host": target.host_header}
        try:
            async with active_client.get(target.base + "/api/health", **request_kwargs) as response:
                if response.status != 200:
                    continue
                connected = await response.json()
        except (aiohttp.ClientConnectorCertificateError, aiohttp.ServerFingerprintMismatch) as exc:
            if not target.local_bind and public_verification_error is None:
                public_verification_error = exc
            if verification_error is None:
                verification_error = exc
            continue
        except (aiohttp.ClientError, TimeoutError, ValueError):
            continue
        if connected.get("app") == "amplifier-unified" and connected.get("dataIdentity") == data_identity:
            return entry
        invalid_host = True
    if invalid_host:
        raise ValueError("A configured origin belongs to a different or older host. Choose its matching data directory, update it, or select another port.")
    if verification_error is not None:
        raise verification_error
    return None


async def run(args, *, config=None):
    runner = None
    from .auth import control_token, data_identity
    from .deployment import load_server_config
    data_dir = Path(args.data_dir)
    if config is not None:
        effective_config = {**config, "port": args.port} if getattr(args, "port", None) else config
    else:
        effective_config = load_server_config(data_dir, overrides={"port": args.port})
    context = _connection_context(data_dir, effective_config)
    headers = {"Authorization": "Bearer " + control_token(data_dir)}
    expected = data_identity(data_dir)
    targets = _connection_targets(data_dir, effective_config, context)
    async with (
        aiohttp.ClientSession(headers=headers, connector=_client_connector(context)) as client,
        aiohttp.ClientSession(headers=headers, connector=_client_connector(context), trust_env=False) as local_client,
    ):
        selected = await _existing_host(client, targets, expected, local_client=local_client)
        if selected is None:
            from .server import create_app
            passive = {'background_work': False, 'preload_providers': False, 'voice': False} if args.command == 'access' else {}
            runner = web.AppRunner(await create_app(data_dir, workspace=args.workspace, background_updates=False,
                                                    server_config=effective_config, **passive))
            await runner.setup(); site = web.TCPSite(runner, "127.0.0.1", 0); await site.start()
            port = site._server.sockets[0].getsockname()[1]
            selected = _HostTarget(f"http://127.0.0.1:{port}", trust_env=False)
        elif isinstance(selected, str):
            selected = _HostTarget(selected, ssl_option=context)
        active_client = client if selected.trust_env else local_client
        base = selected.base
        request_options = {}
        if selected.ssl_option is not None:
            request_options["ssl"] = selected.ssl_option
        if selected.host_header:
            request_options["headers"] = {"Host": selected.host_header}
        async def state(identity=None):
            # A browser may switch chats while this terminal command is running.
            # Ask for its explicit target without changing the shared selection.
            async with active_client.get(base+'/api/state', params={'sessionId':identity} if identity else {}, **request_options) as response:
                payload = await response.json()
                if response.status >= 400:
                    raise RuntimeError(payload.get('error', 'Cannot read the target conversation'))
                return payload
        async def dispatch(action,values):
            identity=str(uuid.uuid4())
            async with active_client.post(base+'/api/actions',json={'action':action,'args':values,'id':identity}, **request_options) as response:
                payload=await response.json()
                if response.status>=400:raise RuntimeError(payload.get('error','Action failed'))
                return {**payload,'commandId':identity}
        async def access_preference(target, mode):
            current = (await dispatch('access.get', {
                key: value for key, value in target.items()
                if key != 'scope' or value in {'app', 'externalAgent'}}))['result']
            if mode != 'status':
                current = (await dispatch('access.set', {
                    **target, 'mode': mode, 'expectedRevision': current['revision']}))['result']
            return current
        async def answer_approvals(snapshot,identity):
            session=next((s for s in snapshot['sessions'] if s['id']==identity),{})
            pending=[approval for approval in session.get('approvals',[]) if approval.get('status')=='pending']
            if not pending:return
            access=await dispatch('access.get',{'sessionId':identity})
            if access['result']['mode']=='full':
                # The host owns standing decisions and exact waiter delivery.
                # A terminal must not race that decision with a prompt or Deny.
                return
            for approval in pending:
                if approval.get('requiresHuman') is True:
                    continue
                decision='deny'
                if sys.stdin.isatty():
                    print(approval.get('prompt','Approval required'),file=sys.stderr)
                    print('Allow this operation? [y/N] ',end='',file=sys.stderr,flush=True)
                    answer=await asyncio.to_thread(sys.stdin.readline)
                    decision='allow' if answer.strip().lower() in {'y','yes'} else 'deny'
                await dispatch('approval.respond',{'sessionId':identity,'id':approval['id'],'decision':decision})

        async def control(identity,operation,values):
            receipt=await dispatch('runtime.control',{'sessionId':identity,'operation':operation,'args':values})
            while True:
                snapshot=await state(identity);management=snapshot.get('managementResults',{}).get(receipt['commandId'],{})
                await answer_approvals(snapshot,identity)
                if management.get('phase')=='error':raise RuntimeError(management.get('error'))
                value=snapshot.get('runtimeControl',{}).get(identity,{}).get(operation)
                if management.get('phase')=='ready' and value is not None:return value
                await asyncio.sleep(.2)
        try:
            if args.command == 'access':
                target = {'scope': args.scope}
                if args.session:
                    target['sessionId'] = args.session
                if getattr(args, 'external_agent', None):
                    target['externalAgentId'] = args.external_agent
                current = await access_preference(target, args.mode)
                if args.json:
                    print(json.dumps(current, ensure_ascii=False))
                else:
                    saved = current['overrides'][args.scope]['mode']
                    label = 'External agent' if args.scope == 'externalAgent' else args.scope.capitalize()
                    print(f"{label} preference: {saved}. Effective access: {current['mode']} ({current['source']}).")
                return 0
            snapshot=await state()
            identity=getattr(args,'resume',None)
            if args.command=='continue' and not identity:
                if snapshot.get('library', {}).get('bounded'):
                    identity = snapshot['library']['continueSessionId']
                else:
                    roots=[s for s in snapshot['sessions'] if is_top_level(s)]
                    selected=snapshot.get('selectedSessionId')
                    identity=next((s['id'] for s in roots if s['id']==selected),roots[0]['id'] if roots else None)
            bundle=getattr(args,'bundle',None) or snapshot['settings']['bundle']
            if identity:await dispatch('session.select',{'id':identity})
            elif args.command=='tool':
                # A direct tool call is not a conversation. Use one hidden,
                # reusable internal session per folder and bundle.
                result=await dispatch('session.create',{'purpose':'terminal-tool','workspace':args.workspace,'bundle':bundle})
                identity=result['sessionId']
            else:
                # No title: the first message becomes an automatic fallback
                # title, so generated naming stays enabled.
                result=await dispatch('session.create',{'workspace':args.workspace,'bundle':bundle})
                identity=result['state']['selectedSessionId']
            if getattr(args, 'access', None):
                await access_preference({'sessionId': identity, 'scope': 'session'}, args.access)
            if getattr(args,'provider',None) or getattr(args,'model',None):
                await control(identity,'provider.select',{'provider':args.provider,'model':args.model})
            if getattr(args,'max_tokens',None):await control(identity,'budget.set',{'maxOutputTokens':args.max_tokens})
            if args.command=='tool':
                result=await control(identity,'tool.invoke',{'name':args.name,'arguments':json.loads(args.args)})
                print(json.dumps(result,ensure_ascii=False,indent=2));return 0
            prompt=args.prompt or ''
            if not prompt and not sys.stdin.isatty():prompt=sys.stdin.read()
            if not prompt.strip():raise ValueError('Provide a prompt or pipe text into this command')
            receipt=await dispatch('conversation.send',{'sessionId':identity,'text':prompt,'via':'chat'})
            submitted=(await state(identity))['sessions'];session=next(s for s in submitted if s['id']==identity)
            baseline=next(i+1 for i,m in enumerate(session['messages']) if m.get('inputId')==receipt['commandId'])
            async with asyncio.timeout(args.timeout):
                while True:
                    snapshot=await state(identity);session=next(s for s in snapshot['sessions'] if s['id']==identity)
                    await answer_approvals(snapshot,identity)
                    if session['status']=='error':raise RuntimeError(session.get('error','Execution failed'))
                    if session['status'] in {'stopped','interrupted'}:raise RuntimeError('Execution stopped before completion')
                    if session['status']=='idle' and len(session['messages'])>baseline:
                        response='\n\n'.join(m['text'] for m in session['messages'][baseline:] if m['role']=='assistant')
                        if args.output_format=='text':print(response)
                        else:
                            turn=next((t for t in session.get('execution',{}).get('turns',[]) if t['id']==receipt['commandId']),{})
                            result={'sessionId':identity,'response':response,'usage':turn.get('aggregateUsage')}
                            if args.output_format=='json-trace':result['execution']=session.get('execution',{});result['events']=session.get('runtimeEvents',[])
                            print(json.dumps(result,ensure_ascii=False))
                        return 0
                    await asyncio.sleep(.3)
        finally:
            if runner:await runner.cleanup()
