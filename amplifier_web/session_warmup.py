"""Explicit optional preparation, independent of navigation, rendering and input."""
from __future__ import annotations

import asyncio
import copy
from pathlib import Path

from .performance_diagnostics import measure


def preparation_source(session):
    """Detach runtime startup inputs without traversing retained display history.

    Normal workers restore canonical history themselves. Only a fork explicitly
    needs the supplied message context; activity projections never start work.
    Keep these inputs aligned with RuntimeManager._start_locked's configuration.
    """
    fields = ('id', 'workspace', 'workingDirectory', 'executionRevision', 'bundle',
              'selection', 'inheritedSelection', 'runtimeSessionId', 'nativeIdentity', 'forkContext',
              'replaceSavedSelection', 'bundleReplacement')
    source = {key: session[key] for key in fields if key in session}
    if session.get('forkContext'):
        source['messages'] = session.get('messages', [])
    return copy.deepcopy(source)


class SessionWarmup:
    def __init__(self, service):
        self.service = service
        self.pending = {}

    async def schedule(self, identity):
        if self.service.closed or identity in self.pending or not callable(getattr(self.service.runtime, "prewarm", None)):
            return
        task = self.service._task(self.run(identity))
        self.pending[identity] = task
        task.add_done_callback(lambda done: self.pending.pop(identity, None))

    def allowed(self, session):
        from .updates import new_work_paused
        return (not self.service.closed and not new_work_paused(self.service.state)
                and not session.get("configurationBusy")
                and not session.get("configurationPending")
                and session.get("workspaceAvailable") is not False
                and not session.get("historyReadOnlyReason")
                and session.get("status") not in {"starting", "working", "running", "stopping"}
                and session.get("ownership", {}).get("status") not in {
                    "blocked", "yielding", "yielded", "yield-failed", "taking-over"}
                and bool(session.get("workspace")) and Path(session["workspace"]).is_dir())

    async def run(self, identity):
        try:
            session = self.service._session(identity, hydrate=False)
            if not self.allowed(session):
                return
            await self.service.history.ensure_loaded(identity, hydrate=False)
            async with self.service.lock:
                session = self.service._session(identity, hydrate=False)
                if not self.allowed(session):
                    return
                with measure(self.service, 'warmup.snapshot', synchronous=True, session_id=identity):
                    from .new_chat import establish_inherited
                    establish_inherited(self.service.data_dir, session)
                    source = preparation_source(session)

            preparing = True

            async def emit(kind, payload):
                if (kind == "runtime.status" and payload.get("status") == "ready"
                        and (preparing or "report" in payload)):
                    # Visiting a saved chat can prepare a fresh worker. Its
                    # mount report can arrive after prewarm returns. It cannot erase
                    # the last turn's failure or change its settled status.
                    async with self.service.lock:
                        current = self.service._session(identity, hydrate=False)
                        current["preparation"] = {"status": "ready"}
                        if payload.get("report"):
                            from .conversation_models import accept_report
                            accept_report(self.service, current, payload)
                        if payload.get("runtimeSessionId"):
                            current["runtimeSessionId"] = payload["runtimeSessionId"]
                        self.service._publish_progress(session_ids={identity}, record_only=True)
                    return
                if not preparing:
                    return await self.service.on_runtime_event(kind, payload)
                # Preparation failures are local readiness information, not a
                # failed user turn or a repeated attention notification.
                if kind == "runtime.error" or (kind == "runtime.status" and payload.get("status") in {"starting", "stopped"}):
                    async with self.service.lock:
                        current = self.service._session(identity, hydrate=False)
                        current["preparation"] = {"status": "unavailable" if kind == "runtime.error" else "preparing" if payload.get("status") == "starting" else "cold",
                                                  "detail": payload.get("error") or payload.get("detail", "")}
                        # A send can be waiting on this already-started warmup.
                        # Show its progress without starting another worker or
                        # treating passive preparation as a new conversation turn.
                        if (kind == 'runtime.status' and payload.get('status') == 'starting'
                                and current.get('status') in {'working', 'starting'}):
                            latest = next((m for m in reversed(current.get('messages', []))
                                           if m.get('role') == 'user'), {})
                            if (latest.get('delivery', {}).get('status') == 'sending'
                                    and not latest.get('steering')):
                                detail = payload.get('detail') or 'Preparing this chat…'
                                current['status'] = 'starting'
                                self.service._activity(current, 'runtime-setup', detail)
                                current['progress'] = {'phase': 'runtime-setup', 'detail': detail,
                                    **({'elapsedSeconds': payload['elapsedSeconds']} if 'elapsedSeconds' in payload else {})}
                        self.service._publish_progress(session_ids={identity}, record_only=True)
                    return
                await self.service.on_runtime_event(kind, payload)

            try:
                await self.service.runtime.prewarm(source, emit)
            finally:
                preparing = False
        except asyncio.CancelledError:
            if not asyncio.current_task().cancelling():
                async with self.service.lock:
                    try:
                        current = self.service._session(identity, hydrate=False)
                    except Exception:
                        return
                    current['preparation'] = {'status': 'cold'}
                    self.service._publish_progress(session_ids={identity}, record_only=True)
                return
            raise
        except Exception as exc:
            # A later explicit interaction reports its actual startup error.
            # Merely visiting a saved chat must leave its history readable.
            from .session_health import exception_details
            from .worker_diagnostics import diagnostic_reference
            from .runtime import RuntimeHostClosingError, RuntimePreparationStopped
            detail = exception_details(exc)
            async with self.service.lock:
                current = self.service._session(identity, hydrate=False)
                current['preparation'] = {'status': 'cold'} if isinstance(exc, (RuntimeHostClosingError, RuntimePreparationStopped)) else {'status': 'unavailable',
                    'detail': detail['summary'] + ' ' + detail['guidance'],
                    **diagnostic_reference(exc)}
                self.service._publish_progress(session_ids={identity}, record_only=True)
            return

    async def close(self):
        tasks = list(self.pending.values())
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
