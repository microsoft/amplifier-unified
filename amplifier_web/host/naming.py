"""Adapt Foundation's naming hook to foreground and ongoing work lifecycles.

The community hook owns initial generation, parsing, timeouts and deferral.
This adapter supplies bounded context, title refresh and app-owned scheduling.
"""
import asyncio
import importlib
import logging
import math
from pathlib import Path

from ..naming import read, automatic_metadata, accept_generated, claim_refinement
from ..naming_context import sample, saved_sample, substantive, clip, TITLE_UPDATE_PROMPT
from amplifier_foundation.session.metadata import has_generated_or_manual_name

log=logging.getLogger(__name__)
HOOK_MODULE='amplifier_module_hooks_session_naming'


class _LastWarning(logging.Handler):
    """Keep the naming hook's latest warning, redacted and bounded."""
    def __init__(self):
        super().__init__(logging.WARNING)
        self.message=None

    def emit(self,record):
        try:
            from ..worker_diagnostics import redact_diagnostic
            self.message=' '.join(redact_diagnostic(record.getMessage()).split())[:500]
        except Exception:  # noqa: BLE001 - a diagnostic must never break naming.
            self.handleError(record)


def claim_root_lifecycle(coordinator):
    """Take scheduling before root execute; never mutate an imported module.

    New hooks expose a session-local handoff. Known older pinned hooks use
    public registry operations for one recognized scheduler. Older registries
    cannot reliably remove duplicate handler names, so those require the public
    handoff. Cleanup drains stay registered.
    """
    control = getattr(coordinator, 'get_capability', lambda _: None)('session.naming.lifecycle')
    if control is not None:
        if getattr(control, 'version', None) != 1:
            raise ValueError('The naming module has an unsupported lifecycle handoff.')
        control.use_external()
        if control.mode != 'external':
            raise ValueError('The naming module did not transfer its automatic lifecycle.')
        return
    expected = sum(row.get('module') == 'hooks-session-naming' and row.get('enabled', True)
                   for row in coordinator.config.get('hooks', []))
    registry = coordinator.hooks
    handlers = registry.list_handlers()
    if (expected != 1 or handlers.get('prompt:complete', []).count('session-naming') != expected
            or handlers.get('session:end', []).count('session-naming-drain') != expected
            or any('session-naming' in names for event, names in handlers.items() if event != 'prompt:complete')):
        raise ValueError('This pinned naming module does not expose a recognized lifecycle. Update it before using app naming.')
    registry.unregister('session-naming')
    if any('session-naming' in names for names in registry.list_handlers().values()):
        raise ValueError('The naming module did not release its automatic lifecycle. App naming remains unavailable.')


class LiveSessionNaming:
    def __init__(self,coordinator,home,publish,completed_inputs=()):
        self.coordinator=coordinator
        self.home=Path(home)
        from .storage import SessionStore
        workspace=getattr(coordinator, "get_capability", lambda _: None)("web.history_workspace") or coordinator.config.get("project_dir") or coordinator.config.get("working_dir") or Path.cwd()
        self.workspace=str(workspace)
        self.store=SessionStore.for_app(home, workspace)
        self.directory=self.store.directory(coordinator.session_id)
        self.publish=publish
        self.completed=set(read(self.directory).get('naming_completed_inputs',completed_inputs))
        self.delivered=set()
        self.pending=None
        self.turn_id=None
        self.hook=None
        self.last_attempt=len(self.completed)
        self.active=False
        self.closed=False
        self.timer=None
        self.last_context=None
        self.refresh_seconds=300
        rows=coordinator.config.get('hooks',[])
        row=next((r for r in rows if r.get('module')=='hooks-session-naming' and r.get('enabled',True)),None)
        # Naming belongs to the app, including for saved plans and bundles
        # without a naming hook. Do not insert modules into the saved plan.
        # If a bundle did mount its own scheduler, transfer lifecycle ownership
        # before execution so it cannot bypass Auto=false or double-charge.
        if row:
            claim_root_lifecycle(coordinator)
        self.unavailable='The configured automatic naming module could not be initialized. Check its configuration and installation.'
        try:
            module=importlib.import_module(HOOK_MODULE)
            # The app default uses the conversation's selected provider. An
            # explicitly configured naming module may opt into a model role.
            config=dict(row.get('config') or {}) if row else {'model_role': None}
            # Unified owns the lifecycle for every bundle: name after the
            # first completed user turn so one-turn chats are named too. A
            # configured bundle keeps its other settings but cannot delay the
            # first name past turn 1.
            config['initial_trigger_turn']=min(config.get('initial_trigger_turn',1),1)
            self.refresh_seconds=float(config.get('update_interval_seconds', 300))
            if not math.isfinite(self.refresh_seconds) or self.refresh_seconds < 1:raise ValueError('Invalid naming refresh interval')
            keys=('initial_trigger_turn','update_interval_turns','max_name_length','max_description_length','max_retries','model_role')
            settings=module.SessionNamingConfig(**{k:config[k] for k in keys if k in config})
            if settings.initial_trigger_turn<1 or settings.update_interval_turns<1:raise ValueError('Invalid naming intervals')
            adapter=self
            class AppNamingHook(module.SessionNamingHook):
                def _select_session_provider(self, providers):
                    from ..provider_isolation import UnavailableProvider
                    # Unified's live pin is an orchestrator selection, not the
                    # Foundation CLI's conversation.provider_pin capability.
                    loop = coordinator.get('orchestrator')
                    selected = getattr(loop, 'root_provider', None)
                    if selected is not None:
                        from .session import SelectedProvider
                        original = selected.original if isinstance(selected, SelectedProvider) else selected
                        for name, provider in providers.items():
                            if provider is original:
                                if isinstance(provider, UnavailableProvider):
                                    return None, None
                                return name, provider
                        raise ValueError('The selected naming provider is no longer mounted. Choose a provider before naming.')
                    available = {name: provider for name, provider in providers.items()
                                 if not isinstance(provider, UnavailableProvider)}
                    return super()._select_session_provider(available)
                async def _call_provider(self, prompt, *args, **kwargs):
                    if getattr(self, 'refresh_title', False):
                        prompt = TITLE_UPDATE_PROMPT.format(
                            name=clip(self.base_metadata.get('name', ''), 800),
                            description=clip(self.base_metadata.get('description', ''), 1000),
                            reason='early clarification' if self.early_refinement else 'periodic review',
                            context=self.naming_sample.text)
                    from .naming_provider import complete
                    return await complete(self, prompt)
                def _get_session_dir(self,session_id):return adapter.directory
                def _load_metadata(self,session_dir):
                    return read(session_dir)
                def _save_metadata(self,session_dir,metadata):
                    if metadata.get('name'):
                        refinement = None
                        if not getattr(self,'refresh_title',False) and getattr(self, 'initial_count', 0) >= 1:
                            refinement = {'status': 'pending', 'completed': self.initial_count,
                                          'user_digest': self.naming_sample.user_digest}
                        accepted, changed = accept_generated(session_dir, metadata, refinement=refinement)
                        adapter.accepted_change = changed
                        return accepted
                    return read(session_dir)
            self.hook=AppNamingHook(coordinator,settings)
            self.accepted_change=False
            async def result(event,data):
                from amplifier_core import HookResult
                if data.get('session_id')==coordinator.session_id and self.accepted_change:
                    self.accepted_change=False
                    accepted=read(adapter.directory)
                    self.publish({'type':'session.naming','name':accepted.get('name'),'description':accepted.get('description'),'nameRevision':accepted.get('name_revision')})
                return HookResult()
            coordinator.hooks.register('session-naming:set',result,name='unified-session-naming')
            coordinator.register_cleanup(self.close)
        except (ImportError,AttributeError,TypeError,ValueError):
            log.warning('Configured session naming is unavailable; the conversation can continue.',exc_info=True)

    def _helper_settings(self):
        from ..chat_helpers import read_settings
        return read_settings(self.home, self.workspace)

    def observe(self,event):
        if not self.hook or self.closed:return
        kind=event.get('type')
        continuous=self._helper_settings()['continuous_renaming']
        if kind in {'generation.started', 'input.delivered'}:
            self.active=True
            if continuous and self.timer is None:
                self.timer=asyncio.create_task(self._periodic())
        elif kind in {'generation.failed', 'generation.detached', 'session.idle', 'session.closed'}:
            self.active=False
        if kind=='input.delivered' and event.get('source','user')=='user':
            if event.get('input_id'):self.delivered.add(event['input_id'])
        if kind=='generation.finished':
            self.active=bool(event.get('active_job_ids'))
        if (not self.active or not continuous) and self.timer:
            self.timer.cancel()
            self.timer=None
        if kind!='generation.finished':return
        fresh=set(event.get('input_ids') or ()) & self.delivered - self.completed
        if not fresh:return
        self.turn_id=next((i for i in reversed(event.get('input_ids') or []) if i in fresh),None)
        self.completed.update(fresh)
        self.publish({'type':'session.naming.progress','completedInputs':sorted(self.completed)})
        self.schedule()

    async def _periodic(self):
        """Check ongoing work only when continuous renaming is enabled."""
        while not self.closed:
            await asyncio.sleep(self.refresh_seconds)
            if not self._helper_settings()['continuous_renaming']:
                self.timer=None
                return
            if self.active:
                self.schedule(periodic=True)

    def schedule(self, *, periodic=False):
        if self.closed or (self.pending and not self.pending.done()):return
        count=len(self.completed)
        if not periodic and count<=self.last_attempt:return
        helpers=self._helper_settings()
        if not helpers['auto_name']:
            self.last_attempt=count
            return
        continuous=helpers['continuous_renaming']
        if periodic and not continuous:return
        metadata=self.hook._load_metadata(self.directory)
        if not automatic_metadata(metadata):
            self.last_attempt=count
            return
        named=has_generated_or_manual_name(metadata)
        config=self.hook.config
        initial=not named and count>=config.initial_trigger_turn and self.hook._defer_counts.get(self.coordinator.session_id,0)<config.max_retries
        update=(continuous and named and count>=config.initial_trigger_turn
                and (periodic or (count>=config.update_interval_turns
                                  and count//config.update_interval_turns>self.last_attempt//config.update_interval_turns)))
        marker=metadata.get('naming_refinement') or {}
        early=(not periodic and named and marker.get('status')=='pending'
               and count>marker.get('completed',count))
        if not (initial or update or early):
            if not periodic and named and not continuous:
                self.last_attempt=count
            return
        self.last_attempt=count
        async def generate():
            try:
                if self.closed or (periodic and not self.active):return
                hook=await self._snapshot_hook(metadata, skip_unchanged=True)
                if self.closed or (periodic and not self.active):return
                if hook is not None:
                    hook.initial_count=count
                    hook.early_refinement=False
                    if early:
                        excerpt=hook.naming_sample
                        if not substantive(excerpt.latest_user) or excerpt.user_digest==marker.get('user_digest'):
                            if not update:return
                        elif claim_refinement(self.directory,metadata,excerpt.user_digest):
                            hook.early_refinement=True
                        else:
                            return
                    await self._generate(hook)
            except Exception:
                log.warning('Session naming failed; keeping the existing title.',exc_info=True)
        self.pending=asyncio.create_task(generate())
        def finished(task):
            self.schedule()
            if not self.closed and not task.cancelled():
                # Provider completion can precede naming persistence. This
                # advisory is emitted only after the owning future settles.
                self.publish({'type':'session.naming.finished'})
        self.pending.add_done_callback(finished)

    async def _snapshot_hook(self, metadata, *, skip_unchanged=False):
        """Freeze sampled text and the selected connection without editing context."""
        hook=type(self.hook)(self.coordinator,self.hook.config)
        hook._defer_counts=getattr(self.hook, '_defer_counts', {})
        if hasattr(self.hook, '_stamped_providers'):
            hook._stamped_providers=self.hook._stamped_providers
        hook.refresh_title=has_generated_or_manual_name(metadata)
        hook.explicit_role=any(
            row.get('module')=='hooks-session-naming' and (row.get('config') or {}).get('model_role')
            for row in self.coordinator.config.get('hooks',[]))
        hook.base_metadata=dict(metadata)
        hook.early_refinement=False
        hook.naming_home=self.home
        hook.naming_workspace=self.workspace
        context_manager=self.coordinator.get('context') if callable(getattr(self.coordinator,'get',None)) else None
        if context_manager is None:
            context_manager=getattr(self.coordinator,'mount_points',{}).get('context')
        if context_manager is not None:
            excerpt=sample(await context_manager.get_messages())
        else:
            excerpt=await asyncio.to_thread(saved_sample,self.directory,{
                'project':str(self.directory.parent.parent),'nativeId':self.coordinator.session_id})
        if not excerpt.text or not excerpt.has_user_intent:return None
        if skip_unchanged and excerpt.digest==self.last_context:return None
        self.last_context=excerpt.digest
        hook.naming_sample=excerpt
        async def snapshot(*args):return excerpt.text
        hook._get_conversation_context=snapshot
        hook._load_metadata=lambda _:dict(metadata)
        get=getattr(self.coordinator,'get',None)
        if callable(get) and (providers:=get('providers')):
            selected=hook._select_session_provider(providers)
            hook._select_session_provider=lambda _:selected
            loop=get('orchestrator')
            from .session import SelectedProvider
            pinned=getattr(loop,'root_provider',None)
            hook.selected_model=pinned.selection.get('model') if isinstance(pinned,SelectedProvider) else None
        return hook

    async def _generate(self, hook):
        from ..execution_events import CALL_PURPOSE
        token=CALL_PURPOSE.set({'label':'Session naming','turnId':self.turn_id,'lifecycle':'background'})
        try:
            # Upstream's update mode changes descriptions only. Auto in the
            # app refreshes both title and description, with a stability hint.
            await hook._generate_name(self.coordinator.session_id,self.directory,is_update=False)
        finally:
            CALL_PURPOSE.reset(token)

    async def suggest(self):
        """One explicit naming call, with no transcript input or metadata write."""
        if not self.hook or self.closed:
            raise ValueError(self.unavailable)
        if self.pending and not self.pending.done():
            raise ValueError('A chat name is already being generated. Try again when it finishes.')
        before=self.hook._load_metadata(self.directory)
        candidate={}
        async def generate():
            hook=await self._snapshot_hook(before)
            if hook is None:return
            def capture(directory, metadata):
                candidate.update(metadata)
                return metadata
            hook._save_metadata=capture
            await self._generate(hook)
        # Surface the naming hook's own reason when it returns nothing.
        warnings=_LastWarning()
        hook_log=logging.getLogger(HOOK_MODULE)
        hook_log.addHandler(warnings)
        try:
            self.pending=asyncio.create_task(generate())
            await asyncio.shield(self.pending)
        finally:
            hook_log.removeHandler(warnings)
        if not candidate.get('name'):
            detail=f' Naming reported: {warnings.message}' if warnings.message else ''
            raise ValueError('No new name was returned. Keep the current name and try again later.'+detail)
        return {key:candidate[key] for key in ('name','description') if key in candidate} | {
            'name_revision':before.get('name_revision',0),'name_policy_revision':before.get('name_policy_revision',0)}

    async def close(self):
        self.closed=True
        if self.timer:
            self.timer.cancel()
            await asyncio.gather(self.timer,return_exceptions=True)
        if self.pending and not self.pending.done():
            try:await asyncio.wait_for(self.pending,15)
            except (asyncio.TimeoutError,asyncio.CancelledError):pass
