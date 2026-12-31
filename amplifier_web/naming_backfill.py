"""Name existing unnamed chats without starting a conversation worker.

Each eligible chat gets one provider call, made in the isolated provider probe
subprocess with the user's default provider (no session, tools or replay). The
prompt, context sampling and response parsing are hooks-session-naming's own.
Results are written through naming.commit_generated (via accept_generated), so a manual rename or
Auto=false made meanwhile always wins.
"""
import asyncio
import time

from .naming import automatic_metadata, commit_generated, directory_for, has_native_metadata, read
from .session_navigation import is_top_level

BUSY = {'starting', 'working', 'running', 'stopping'}
DEFAULT_LIMIT = 20
MAX_LIMIT = 200


def _hook():
    import amplifier_module_hooks_session_naming as module
    return module, module.SessionNamingHook(None, module.SessionNamingConfig())


def default_provider(setup, workspace):
    """The enabled provider Foundation would select first (lowest priority)."""
    from .host.config import disabled_providers
    config = setup.config(workspace)
    disabled = set(disabled_providers(config.settings))
    rows = []
    for row in config.providers:
        identity = row.get('id') or row.get('instance_id') or row['module'].removeprefix('provider-')
        if row.get('enabled', True) is False or identity in disabled:
            continue
        values = row.get('config') or {}
        priority = values.get('priority', 100)
        rows.append((priority if isinstance(priority, (int, float)) else 100, len(rows), identity, values))
    if not rows:
        raise ValueError('Configure a provider before generating chat names.')
    _, _, identity, values = min(rows)
    model = values.get('default_model') or values.get('model')
    return identity, model if isinstance(model, str) and model else None


def unavailable_choices(session):
    """Provider IDs already reported unavailable on a session's runtime report."""
    return {
        row['id']
        for row in (session.get('runtimeReport') or {}).get('provider_choices', ())
        if isinstance(row, dict) and row.get('available') is False and isinstance(row.get('id'), str)
    }


class NamingBackfill:
    def __init__(self, service, *, complete=None, concurrency=2, timeout=120):
        self.service = service
        self.complete = complete or self._probe_complete
        self.concurrency = concurrency
        self.timeout = timeout
        self.active = False  # Set at admission, before the task starts.

    async def _probe_complete(self, session, prompt):
        from .chat_helpers import complete_helper
        from .provider_catalog import ProviderCatalog
        from .setup import SetupManager
        catalog = getattr(getattr(self.service, 'management', None), 'provider_catalog', None)
        if catalog is None:
            catalog = ProviderCatalog(self.service.data_dir / 'cache' / 'provider-catalogs.json')
        setup = SetupManager(self.service.data_dir, global_only=True, allow_missing_workspace=True, catalog=catalog)
        workspace = session['workspace']
        result = await complete_helper(
            setup, workspace, prompt=prompt, max_output_tokens=1024, timeout=60,
            exclude_providers=unavailable_choices(session), skip_setup_failures=True,
        )
        return result['text']

    @property
    def running(self):
        return self.active

    def eligibility(self, session, *, own_pending=False):
        """None when eligible, else a user-readable reason to skip."""
        if not is_top_level(session):
            return 'Only top-level chats are named.'
        if session.get('status') in BUSY or session.get('configurationBusy'):
            return 'The chat is busy; try again when it is idle.'
        if not own_pending and session.get('naming', {}).get('status') == 'working':
            return 'A name is already being generated.'
        if session.get('autoName') is False:
            return 'Automatic naming is off for this chat.'
        if not has_native_metadata(session):
            return 'External agent chats are not eligible for automatic naming.'
        metadata = read(directory_for(self.service.data_dir, session))
        if not automatic_metadata(metadata):
            return 'Automatic naming is off for this chat.'
        if metadata.get('name_source') in {'generated', 'manual'}:
            return 'The chat already has a generated or chosen name.'
        if not session.get('workspace'):
            return 'The chat has no workspace folder.'
        return None

    def select(self, ids=None, limit=DEFAULT_LIMIT):
        directory = self.service.directory
        if ids is not None:
            wanted = list(dict.fromkeys(ids))
            resolved = [(identity, directory.resolve(identity)) for identity in wanted]
            unknown = [identity for identity, row in resolved if row is None]
            candidates = list({row['id']: row for _, row in resolved if row is not None}.values())
        else:
            unknown = []
            def pages():
                offset = 0
                while True:
                    rows = directory.select("session_kind='root'", limit=64, offset=offset,
                        order='COALESCE(recent,created,0) DESC,ordinal,id')
                    yield from rows
                    if len(rows) < 64:
                        return
                    offset += len(rows)
            candidates = pages()
        queued, skipped = [], [{'id': identity, 'reason': 'No chat has this ID.'} for identity in unknown]
        for session in candidates:
            reason = self.eligibility(session)
            if reason:
                # Browsing many chats must not produce an unbounded report.
                if ids is not None or len(skipped) < MAX_LIMIT:
                    skipped.append({'id': session['id'], 'reason': reason})
            elif len(queued) < limit:
                queued.append(session)
                if ids is None and len(queued) == limit:
                    break
        return queued, skipped

    def start(self, args, command_id=None):
        """Admit a run under the service lock; returns the receipt result."""
        if self.running:
            raise ValueError('Chat name backfill is already running. Wait for it to finish.')
        limit = max(1, min(int(args.get('limit') or DEFAULT_LIMIT), MAX_LIMIT))
        queued, skipped = self.select(args.get('ids'), limit)
        # Metadata selection never restores dormant bodies. Only this bounded
        # explicit work set needs mutable ownership for its naming status.
        queued = [self.service._session(row['id'], hydrate=False) for row in queued]
        self.active = bool(queued)
        for session in queued:
            session['naming'] = {'status': 'working'}
        self.service.state['namingBackfill'] = {
            'status': 'running' if queued else 'done', 'commandId': command_id, 'startedAt': time.time(),
            'queued': [session['id'] for session in queued], 'named': [], 'skipped': skipped, 'failed': []}
        if not queued:
            self.service.state['namingBackfill']['finishedAt'] = time.time()
        return {'queued': len(queued), 'skipped': len(skipped)}, [session['id'] for session in queued]

    async def run(self, identities, *, automatic=False):
        gate = asyncio.Semaphore(self.concurrency)
        retry = []

        async def one(identity):
            async with gate:
                if await self._name(identity, automatic=automatic):
                    retry.append(identity)

        try:
            await asyncio.gather(*(one(identity) for identity in identities))
        finally:
            async with self.service.lock:
                self.active = False
                report = self.service.state.get('namingBackfill', {})
                report.update(status='done', finishedAt=time.time())
                self.service._publish_changes(globals={'namingBackfill'})
        return retry

    async def _record(self, identity, bucket, status, reason=None):
        async with self.service.lock:
            report = self.service.state['namingBackfill']
            report[bucket].append(identity if bucket == 'named' else {'id': identity, 'reason': reason})
            session = next((row for row in self.service.state['sessions'] if row['id'] == identity), None)
            if session is None:
                self.service._publish_changes(globals={'namingBackfill'})
                return  # Deleted meanwhile; the report still records it.
            if status is None:
                session.pop('naming', None)
            else:
                session['naming'] = {'status': status, **({'error': reason} if status == 'error' else {})}
            self.service._publish_changes(sessions={identity}, globals={'namingBackfill'})

    async def _name(self, identity, *, automatic=False):
        try:
            async with self.service.lock:
                from .cold_display import detached
                session = detached(self.service._session(identity, hydrate=not automatic))
                reason = self.eligibility(session, own_pending=True)
            if reason:
                await self._record(identity, 'skipped', None, reason)
                return automatic and reason.startswith('The chat is busy;')
            directory = directory_for(self.service.data_dir, session)
            base = read(directory)
            module, hook = _hook()
            from .naming_context import saved_sample
            excerpt = await asyncio.to_thread(saved_sample, directory, {
                'project': session.get('nativeProject') or str(directory.parent.parent),
                'nativeId': session.get('runtimeSessionId') or session['id']})
            if not excerpt.text or not excerpt.has_user_intent:
                return await self._record(identity, 'skipped', None, 'The chat has no user message to name it from.')
            prompt = module.INITIAL_NAMING_PROMPT.format(context=excerpt.text)
            if automatic:
                from .automatic_naming import idle
                # Loading the excerpt yielded to other work: recheck admission
                # immediately before a provider call, including update pauses.
                async with self.service.lock:
                    reason = self.eligibility(self.service._session(identity, hydrate=False), own_pending=True)
                    can_run = idle(self.service)
                if reason or not can_run:
                    await self._record(identity, 'skipped', None, reason or 'Naming paused while other work is active.')
                    return not can_run or reason.startswith('The chat is busy;')
            try:
                text = await asyncio.wait_for(self.complete(session, prompt), self.timeout)
            except TimeoutError:
                return await self._record(identity, 'failed', 'error', 'Naming timed out; the current title was kept.')
            parsed = hook._parse_response(text or '') if text else None
            if not parsed:
                return await self._record(identity, 'failed', 'error', 'The naming model returned an unreadable reply.')
            if parsed.get('action') == 'defer' or not parsed.get('name'):
                return await self._record(identity, 'skipped', 'deferred', 'The naming model deferred; the current title was kept.')
            candidate = {'name': str(parsed['name'])[:hook.config.max_name_length],
                         'name_revision': base.get('name_revision', 0),
                         'name_policy_revision': base.get('name_policy_revision', 0)}
            if isinstance(parsed.get('description'), str):
                candidate['description'] = parsed['description'][:hook.config.max_description_length]
            async with self.service.lock:
                # Confirm the chat still exists before a metadata write can
                # recreate files removed while the provider call was pending.
                current = self.service._session(identity, hydrate=not automatic)
                accepted = commit_generated(self.service.data_dir, current, candidate, directory=directory)
            if accepted:
                await self._record(identity, 'named', 'ready')
            else:
                await self._record(identity, 'skipped', None, 'The name or Auto preference changed meanwhile; the newer choice was kept.')
        except Exception as exc:  # noqa: BLE001 - each chat reports its own failure.
            await self._record(identity, 'failed', 'error', str(exc) or type(exc).__name__)
