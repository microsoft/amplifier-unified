"""Resolve draft choices in an isolated probe, without a conversation or inference."""
from __future__ import annotations
import asyncio
import json
import os
from pathlib import Path
from .probe_process import spawn, stop

async def resolve_defaults(home, workspace, bundle=None, app_bundle=None, *, global_only=False, session_id=None, catalog=False, refresh=False, replacement=None, desired_bundle=False, catalog_cache=None, cache_only=False, instance=None, selected_only=False, runtime_session=None):
    if catalog:
        from .setup import SetupManager
        manager = SetupManager(home, catalog=catalog_cache, global_only=global_only, allow_missing_workspace=True)
        return await manager.discover_catalog(workspace, refresh=refresh, instance=instance, selected_only=selected_only, cache_only=cache_only)
    from .bundle_selection import defaults
    from .runtime import probe_command
    chosen=bundle or defaults(home,workspace,app_bundle,global_only=global_only)['effective']
    from .host.config import worker_environment
    process = None
    try:
        command = await asyncio.to_thread(probe_command, Path(__file__).with_name('draft_defaults_probe.py'), home=home, release=None)
        cwd = Path(workspace).expanduser().resolve()
        while not cwd.is_dir() and cwd.parent != cwd:
            cwd = cwd.parent
        environment = {**worker_environment(), 'AMPLIFIER_WEB_HOME': str(home), 'AMPLIFIER_UNIFIED_RELEASE': ''}
        process = await spawn(*command, owned_git=True, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL, cwd=cwd, env=environment)
        output, _ = await asyncio.wait_for(process.communicate(json.dumps({'home': str(home), 'workspace': workspace, 'bundle': chosen, 'globalOnly': global_only, 'sessionId': session_id, 'catalog': catalog, 'refresh': refresh, 'replacement': replacement, 'desiredBundle': desired_bundle}).encode()), 150 if catalog or replacement is not None else 45)
        result = json.loads(output)
        if process.returncode or result.get('error'):
            raise ValueError('Draft default resolution failed')
        return {**result, 'bundle': chosen, 'globalOnly': global_only}
    finally:
        if process is not None:
            await stop(process)
