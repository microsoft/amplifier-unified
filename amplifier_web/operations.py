"""Host ownership/actions for portable durable operation evidence."""

from __future__ import annotations

import asyncio
import copy
import hashlib
import json
import time
from contextlib import ExitStack

from amplifier_operations import OperationJournal
from amplifier_operations.journal import ACTIVE, SETTLED

from .errors import AppError


RUNTIME_ENDED = "The owning runtime ended; outcome was not observed and work was not replayed."


def definitions():
    from .action_schema import schema, string

    common = {"sessionId": string(200), "id": string(200)}
    read = {
        **common,
        "cursor": {"type": "integer", "minimum": 0},
        "maxBytes": {"type": "integer", "minimum": 4096, "maximum": 100000},
    }
    return {
        "operations.submit": (
            "Start an owned command through the existing shell approval path. Keep requestId stable when retrying; unknown requests never replay. questionIds binds only work depending on those exact answers.",
            schema({"sessionId": string(200), "requestId": string(200), "command": string(65536),
                    "timeout": {"type": "integer", "minimum": 1, "maximum": 3600},
                    "pty": {"type": "boolean"},
                    "questionIds": {"type": "array", "maxItems": 32, "uniqueItems": True,
                                    "items": {"type": "string", "minLength": 1, "maxLength": 200}}},
                   ["sessionId", "requestId", "command"]),
        ),
        "operations.write": (
            "Write input to the exact owned process through existing shell approvals. Raw input also requires the trusted mount policy. Keep requestId stable; uncertain input is never automatically retried.",
            schema({**common, "requestId": string(200), "stdin": string(65536), "closeStdin": {"type": "boolean"}},
                   ["sessionId", "id", "requestId"]),
        ),
        "operations.request": (
            "Read the saved admission or input receipt without replaying it.",
            schema({"sessionId": string(200), "requestId": string(200)}, ["sessionId", "requestId"]),
        ),
        "operations.list": (
            "Read observed operations for a conversation without selecting or running it. Existing Smart Tool receipts and workers share this view.",
            schema(
                {
                    "sessionId": string(200),
                    "limit": {"type": "integer", "minimum": 1, "maximum": 100},
                },
                ["sessionId"],
            ),
        ),
        "operations.status": (
            "Read durable operation status and actual completion evidence; unknown outcomes are never inferred as success.",
            schema(common, ["sessionId", "id"]),
        ),
        "operations.read": (
            "Read bounded durable output by cursor. A gap explicitly identifies missing or expired evidence.",
            schema(read, ["sessionId", "id"]),
        ),
        "operations.wait": (
            "Wait for an actual change to the observed operation. Does not start, resume, cancel or replay work.",
            schema(
                {
                    **read,
                    "afterRevision": string(200),
                    "waitMs": {"type": "integer", "minimum": 0, "maximum": 60000},
                },
                ["sessionId", "id"],
            ),
        ),
        "operations.cancel": (
            "Request cancellation of an owned live process through existing shell hooks/approvals. A request is not proof of cancellation; read the observed final state.",
            schema(common, ["sessionId", "id"]),
        ),
    }


class Operations:
    def __init__(self, service):
        self.service = service
        self.journal = OperationJournal(service.data_dir / "operations.sqlite3")
        self.journal.recover()
        from .operation_requests import OperationRequests
        self.requests = OperationRequests(self.journal)
        self.changed = asyncio.Event()
        self.closed = False
        self.pending = {}
        # History supplies native identity hints, never present activity. Only
        # this host's observations and actual ownership checks can delay updates.
        self._activity = {}
        # One exact observation owns both its uncertainty and native hint.
        # A later terminal result must release both, even with a warm worker.
        self._unobserved = {}
        self._native_blockers = set()
        self._restore_native_hints()
        self.adapters = {}

    def active_session_ids(self):
        """Only current observations, equally for app and component updates."""
        return ({row['sessionId'] for row in self._activity.values()
                 if row['current'] and not self._released(row)}
                | {row['sessionId'] for row in self.pending.values() if row['current']}
                | {key[0] for key, current in self._unobserved.items() if current})

    def _current_dependency(self, sid):
        runtime = getattr(self.service, 'runtime', None)
        workers = getattr(runtime, 'workers', None)
        preparations = getattr(runtime, '_preparations', None)
        return (not isinstance(workers, dict) or not isinstance(preparations, dict)
                or not callable(getattr(runtime, 'stopped_boundary', None))
                or sid in workers or sid in preparations
                or any(row['current'] and row['sessionId'] == sid for row in self.pending.values())
                or any(key[0] == sid and current for key, current in self._unobserved.items()))

    def native_dependency_holds(self):
        """Exact old native IDs to check, not a claim that work is still running."""
        result = {}
        for (sid, _), row in self._activity.items():
            if not self._released(row) and (not row['current'] or
                    row['state'] == 'outcome_unknown' and row.get('controlAvailable') is False):
                result.setdefault(sid, set()).add(row['runtimeSessionId'])
        for key in self._unobserved:
            result.setdefault(key[0], set()).add(key[3])
        current = self.active_session_ids()
        for sid in tuple(result):
            if sid in current or self._current_dependency(sid):
                continue
            try:
                self.service._session(sid, hydrate=False)
            except AppError as error:
                if error.status == 404:
                    # A retained command does not resurrect a removed chat.
                    # Current observers and runtime owners still block above.
                    result.pop(sid)
        return {sid: sorted(natives) for sid, natives in result.items()}

    def native_blocked_session_ids(self):
        """The last actual ownership refusals, without journal reads in display."""
        # A withdrawn app replacement no longer depends on this sample. A new
        # stage samples again, and actual activation always takes the locks.
        return self._native_blockers.copy() if self.service.state.get('updates', {}).get('pendingApp') else set()

    def reconcile_app_dependencies(self):
        """Observe current native writers, never settle historical command effects.

        Called under the service lock before staging or app replacement. The
        retained outcome does not decide whether a writer is still present.
        Current observers and original/current native ownership do; that ownership
        is reacquired at final activation across asynchronous candidate checks.
        """
        candidates = self.native_dependency_holds()
        current_unknown = {}
        for row in self._activity.values():
            if (row['current'] and row['state'] == 'outcome_unknown'
                    and row.get('controlAvailable') is False):
                current_unknown.setdefault(row['sessionId'], []).append(row)
        self._native_blockers.intersection_update(candidates)
        # Only an observed current refusal is a blocker. Final admission checks
        # every retained identity again while it holds the mutation lock.
        for sid, natives in list(candidates.items())[:128]:
            if self._current_dependency(sid):
                self._native_blockers.add(sid)
                continue
            try:
                session = self.service._session(sid, hydrate=False)
                if session['id'] != sid:
                    continue
                # Child runtime identities come from the authenticated bridge,
                # not tool metadata. Observe both those and today's native ID.
                native_ids = set(natives)
                native_ids.add(session.get('runtimeSessionId') or session.get('nativeIdentity') or sid)
                if len(native_ids) > 128:
                    raise ValueError('Native ownership check exceeds its bound')
                from .session_files import validate_id
                for native_id in native_ids:
                    validate_id(native_id)
                with ExitStack() as holds:
                    for native_id in sorted(native_ids):
                        holds.enter_context(self.service.runtime.stopped_boundary(
                            {**session, 'runtimeSessionId': native_id}, retained_workspace=True))
                    # A lost observer can remain in this host's projection
                    # after its process ended. Actual absence ends only that
                    # current dependency, never its historical outcome.
                    for row in current_unknown.get(sid, ()):
                        row['current'] = False
                self._native_blockers.discard(sid)
            except (AppError, OSError, ValueError, KeyError, TypeError, RuntimeError):
                self._native_blockers.add(sid)

    @staticmethod
    def _released(value):
        return value['state'] in SETTLED or (
            isinstance(value.get('hostRuntimeOwnerId'), str)
            and bool(value['hostRuntimeOwnerId'])
            and value.get('hostLifecycleRelease') == {
                'runtimeOwnerId': value['hostRuntimeOwnerId'], 'kind': 'windows-job-settled'})

    @staticmethod
    def _activity_row(value, *, current=True):
        return {'current': current, **{name: value.get(name) for name in (
            'sessionId', 'id', 'runtimeSessionId', 'revision', 'state', 'hostRuntimeOwnerId', 'hostLifecycleRelease',
            'controlAvailable', 'ownerId', 'producer', 'kind')}}

    @staticmethod
    def _observation_key(value):
        return tuple(value.get(name) if isinstance(value.get(name), str) else None for name in (
            'sessionId', 'id', 'hostRuntimeOwnerId', 'runtimeSessionId', 'ownerId', 'producer', 'kind'))

    def _restore_native_hints(self, session_id=None, runtime_owner_id=None):
        """Keep original child IDs without resurrecting historical activity."""
        with self.journal.lock:
            previous = self._activity
            if session_id is not None:
                self._activity = {key: row for key, row in self._activity.items() if key[0] != session_id}
            rows = self.journal.db.execute(
                "SELECT id, session_id, json_extract(value,'$.revision'), json_extract(value,'$.state'), "
                "json_extract(value,'$.hostRuntimeOwnerId'), json_extract(value,'$.hostLifecycleRelease'), "
                "json_extract(value,'$.controlAvailable'), "
                "json_extract(value,'$.runtimeSessionId') "
                "FROM operations WHERE json_extract(value,'$.state') NOT IN ('completed','failed','cancelled')"
                + (' AND session_id=?' if session_id is not None else ''),
                (session_id,) if session_id is not None else ())
            while page := rows.fetchmany(128):
                for identity, sid, revision, state, owner, release, controls, native in page:
                    value = {'sessionId': sid, 'runtimeSessionId': native, 'revision': revision, 'state': state,
                             'hostRuntimeOwnerId': owner,
                             'hostLifecycleRelease': json.loads(release) if release else None,
                             'controlAvailable': bool(controls) if controls is not None else None,
                             'current': bool(runtime_owner_id and owner != runtime_owner_id
                                             and previous.get((sid, identity), {}).get('current'))}
                    if not self._released(value):
                        self._activity[(sid, identity)] = value
            if session_id is not None:
                # Earlier callbacks may still hold an old running revision.
                # Keep the actual terminal revision until those callbacks end.
                for observation in self.pending.values():
                    if observation['current'] and observation['sessionId'] == session_id:
                        found = self.journal.db.execute(
                            "SELECT value FROM operations WHERE session_id=? AND id=?",
                            (session_id, observation['id'])).fetchone()
                        if found:
                            value = json.loads(found[0])
                            self._activity[(session_id, value['id'])] = self._activity_row(
                                value, current=not observation['ended'])

    def _wake_update(self):
        manager = getattr(self.service, 'update_manager', None)
        if manager is not None and self.service.state.get('updates', {}).get('pendingApp'):
            manager.wakeup.set()

    def notify(self):
        previous = self.changed
        self.changed = asyncio.Event()
        previous.set()

    async def observe(self, session_id, runtime_session_id, event, *, runtime_owner_id=None):
        # session_id comes from the authenticated worker bridge, never the tool.
        self.service._session(session_id, hydrate=False)
        if (event.get("source"), event.get("kind")) not in {
            ("tool-bash", "process"),
            ("computation", "kernel"),
            ("computation", "kernel-cell"),
        }:
            raise ValueError(
                "No host adapter is registered for this operation producer"
            )
        if self.closed:
            raise ValueError("Operation journal is closing")
        if (
            event.get("source") == "computation"
            and event.get("kind") == "kernel-cell"
            and event.get("phase") == "started"
        ):
            for question_id in event.get("metadata", {}).get("questionIds", []):
                if not hasattr(self.service, "questions"):
                    raise ValueError("Required question answers are unavailable")
                self.service.questions.answer_for_dependency(session_id, question_id)
        retention = {}
        if event.get("phase") == "started":
            # Capture once at admission, not on every output chunk. Missing
            # start evidence stays unclassified rather than becoming eligible.
            from .storage_cleanup import policy
            settings = policy(self.service)
            if settings["enabled"] and settings.get("operationOutputKeepDays") is not None:
                retention["output_keep_days"] = settings["operationOutputKeepDays"]
        identity = event.get('operationId')
        observation = {'sessionId': session_id, 'id': identity if isinstance(identity, str) else None,
                       'runtimeOwnerId': runtime_owner_id, 'current': True, 'ended': False}
        binding = self._observation_key({**observation, 'hostRuntimeOwnerId': runtime_owner_id,
            'runtimeSessionId': runtime_session_id, 'ownerId': event.get('ownerId'),
            'producer': event.get('source'), 'kind': event.get('kind')})
        def ingest():
            # Only proved containment release invalidates a queued observer.
            # Root exit alone must retain an unknown receipt even if its first
            # observer was still waiting for the journal lock.
            with self.journal.lock:
                if not observation['current']:
                    raise ValueError('The operation runtime ended before observation')
                prior = self.journal.db.execute(
                    "SELECT json_extract(value,'$.hostRuntimeOwnerId'), json_extract(value,'$.state'), "
                    "session_id, id, json_extract(value,'$.runtimeSessionId'), json_extract(value,'$.ownerId'), "
                    "json_extract(value,'$.producer'), json_extract(value,'$.kind') FROM operations WHERE id=?",
                    (event.get('operationId'),)).fetchone()
                # A rejected delayed/duplicate event cannot resurrect the same
                # finished operation. Read only this record's fixed metadata,
                # in the journal's existing lock, never output or event history.
                observation['released'] = bool(prior and prior[1] in SETTLED
                    and (prior[2], prior[3], prior[0], *prior[4:]) == binding)
                if prior and prior[0] and prior[0] != runtime_owner_id:
                    raise ValueError('Operation observation runtime owner changed')
                value, changed = self.journal.ingest(session_id, runtime_session_id, event, **retention)
                bind = not prior and runtime_owner_id
                ended = observation['ended'] and value['state'] in ACTIVE
                if bind or ended:
                    with self.journal.db:
                        # Host bridge identity, never event/metadata supplied by
                        # the tool. Older unbound evidence stays unbound.
                        if bind:
                            value['hostRuntimeOwnerId'] = runtime_owner_id
                        if ended:
                            value.update(state='outcome_unknown', revision=value['revision'] + 1,
                                         interruptionReason='The owning runtime ended; work was not replayed.',
                                         updatedAt=time.time(), outputComplete=False, controlAvailable=False)
                            if runtime_owner_id:
                                value['hostLifecycleRelease'] = {
                                    'runtimeOwnerId': runtime_owner_id, 'kind': 'runtime-observer-ended'}
                        self.journal._save(value)
                return value, changed
        task = asyncio.create_task(asyncio.to_thread(ingest))
        self.pending[task] = observation
        if event.get('phase') != 'output':
            self._wake_update()

        def settled(done):
            self.pending.pop(done, None)
            # A timed-out producer may have stopped awaiting this shielded write.
            # Retrieve its exception without logging command output or secrets.
            failed = done.cancelled() or done.exception() is not None
            key = (session_id, observation['id'])
            if observation['current']:
                if failed:
                    # Keep genuinely missing observations. A newer terminal
                    # result releases an older failure, in either callback order.
                    previous = self._activity.get(key)
                    completed = (previous is not None and self._released(previous)
                                 and self._observation_key(previous) == binding)
                    if not observation.get('released') and not completed:
                        self._unobserved[binding] = not observation['ended']
                else:
                    value, _ = done.result()
                    key = (session_id, value['id'])
                    previous = self._activity.get(key)
                    if previous is None or previous['revision'] < value['revision']:
                        self._activity[key] = self._activity_row(value, current=not observation['ended'])
                    if self._released(self._activity[key]):
                        self._unobserved.pop(self._observation_key(self._activity[key]), None)
                # Keep a terminal revision only while an earlier observer
                # can still return. A late failed callback also ends this hold.
                if (key in self._activity and self._released(self._activity[key]) and not any(
                        row['current'] and (row['sessionId'], row['id']) == key
                        for row in self.pending.values())):
                    self._activity.pop(key)
            if failed or event.get('phase') != 'output':
                self._wake_update()
            self.notify()

        task.add_done_callback(settled)
        value, changed = await asyncio.shield(task)
        return {
            "id": value["id"],
            "revision": value["revision"],
            "duplicate": not changed,
        }

    async def expire_outputs(self, settings, *, after=None, authority=None):
        """One bounded Storage-maintenance page; task authority stays native."""
        from . import storage_cleanup
        from .errors import AppError
        from .task_continuity import _load_control

        result = {"status": "disabled", "expired": 0, "protected": 0, "alreadyExpired": 0,
                  "removedOutputBytes": 0, "items": [], "nextCursor": after}
        async with self.service.lock:
            storage_cleanup.check(self.service, authority)
            if storage_cleanup.policy(self.service) != settings:
                return {**result, "status": "deferred"}
            if not settings["enabled"] or settings.get("operationOutputKeepDays") is None or self.closed:
                return result
            now = time.time()
            page = self.journal.output_expiry_candidates(now, after=after)
        result["status"] = "completed"
        try:
            for item in page["items"]:
                # Each transaction stays atomic with its authority check; the
                # rest of the app can run between candidates in this page.
                await asyncio.sleep(0)
                async with self.service.lock:
                    storage_cleanup.check(self.service, authority)
                    if self.closed or storage_cleanup.policy(self.service) != settings:
                        result["status"] = "deferred"
                        break
                    sid, identity = item["sessionId"], item["id"]
                    runtime = self.service.runtime
                    reason = None
                    if sid in getattr(runtime, "workers", {}) or sid in getattr(runtime, "_preparations", {}):
                        reason = "The owning runtime is live or preparing"
                    else:
                        try:
                            source = self.service._session_read_sources([sid], ("id", "runtimeSessionId", "nativeIdentity"))[0]
                            saved = _load_control(self.service, source, current_only=True, max_bytes=256 * 1024)
                            task = saved["task"]
                            if task and task["status"] != "completed" and identity in task["operationIds"]:
                                reason = "Unfinished Work retains this operation"
                        except (AppError, ValueError, RuntimeError):
                            reason = "Current task authority is unavailable"
                    if reason:
                        outcome = {"status": "protected", "reason": reason, "removedOutputBytes": 0}
                    else:
                        # No await between these checks and the transaction.
                        outcome = self.journal.expire_output(sid, identity, item["revision"], now,
                                                            keep_days=settings["operationOutputKeepDays"])
                    result["items"].append({**item, **outcome})
                    counter = {"expired": "expired", "already-expired": "alreadyExpired", "protected": "protected"}[outcome["status"]]
                    result[counter] += 1
                    result["removedOutputBytes"] += outcome["removedOutputBytes"]
                    result["nextCursor"] = [item["expiresAt"], identity]
            else:
                result["nextCursor"] = page["nextCursor"]
        finally:
            if result["expired"]:
                self.notify()
        return result

    def register_source(self, name, list_records, read_record):
        """Register host-owned read adapters; never an agent execution callback.

        Callbacks return the common operation shape with fully prefixed IDs,
        bound sessionId, state, revision and evidence. The original source stays
        authoritative and calls notify() only when that source changes.
        """
        if not name or ":" in name or name in {"process", "smart-tool", "worker"}:
            raise ValueError("Invalid operation adapter name")
        if name in self.adapters:
            raise ValueError("Operation adapter already registered")
        self.adapters[name] = (list_records, read_record)

    @staticmethod
    def adapted(name, session_id, value):
        if value is None:
            raise ValueError("Operation not found in this conversation")
        if value.get("sessionId") != session_id or not value.get("id", "").startswith(
            name + ":"
        ):
            raise ValueError("Operation adapter returned a different owner or identity")
        return copy.deepcopy(value)

    @staticmethod
    def projection(source, session_id, value):
        state = value.get("status", "outcome_unknown")
        state = {
            "interrupted": "outcome_unknown",
            "stopped": "cancelled",
            "error": "failed",
            "starting": "queued",
            "working": "running",
            "idle": "waiting_input",
            "done": "completed",
        }.get(state, state)
        if state not in ACTIVE | {
            "completed",
            "failed",
            "cancelled",
            "outcome_unknown",
            "waiting_input",
        }:
            state = "outcome_unknown"
        result = {
            "id": source + ":" + value["id"],
            "sessionId": session_id,
            "source": source,
            "sourceId": value["id"],
            "kind": source,
            "state": state,
            "createdAt": value.get("createdAt", value.get("startedAt", 0)),
            "updatedAt": value.get("updatedAt", value.get("endedAt", 0)),
            "outputComplete": None,
            "captureComplete": None,
            "controlAvailable": False,
            "returncode": None,
            "evidence": {
                key: copy.deepcopy(value[key])
                for key in ("result", "error", "report", "action", "name")
                if key in value
            },
        }
        result["revision"] = hashlib.sha256(
            json.dumps(result, sort_keys=True, default=str).encode()
        ).hexdigest()
        return result

    def sources(self, session_id):
        service = self.service
        session = service._session(session_id)
        values = []
        if service.smart_tools:
            for (data,) in service.db.execute(
                "SELECT value FROM smart_tool_operations WHERE json_extract(value,'$.target.sessionId')=? ORDER BY rowid DESC LIMIT 100",
                (session_id,),
            ):
                row = json.loads(data)
                values.append(self.projection("smart-tool", session_id, row))
        values.extend(
            self.projection("worker", session_id, row)
            for row in session.get("workers", [])
        )
        for name, (listing, _) in self.adapters.items():
            values.extend(
                self.adapted(name, session_id, row) for row in listing(session_id)
            )
        return values

    def status(self, session_id, identity):
        self.service._session(session_id, hydrate=False)
        prefix = identity.partition(":")[0]
        if prefix in self.adapters:
            _, reading = self.adapters[prefix]
            value = self.adapted(prefix, session_id, reading(session_id, identity))
            if value["id"] != identity:
                raise ValueError("Operation adapter returned a different identity")
            return value
        if identity.startswith("smart-tool:"):
            if not self.service.smart_tools:
                raise ValueError("Operation not found in this conversation")
            row = self.service.db.execute(
                "SELECT value FROM smart_tool_operations WHERE id=?",
                (identity.removeprefix("smart-tool:"),),
            ).fetchone()
            value = json.loads(row[0]) if row else None
            if value is None or value.get("target", {}).get("sessionId") != session_id:
                raise ValueError("Operation not found in this conversation")
            return self.projection("smart-tool", session_id, value)
        if identity.startswith("worker:"):
            value = next(
                (row for row in self.sources(session_id) if row["id"] == identity), None
            )
            if value is None:
                raise ValueError("Operation not found in this conversation")
            return value
        value = self.journal.status(session_id, identity)
        value["revision"] = str(value["revision"])
        if value["source"] == "kernel":
            value["controlAvailable"] = False
        return value

    def read(self, args):
        value = self.status(args["sessionId"], args["id"])
        if value["source"] not in {"process", "kernel", "kernel-cell"}:
            # Existing receipts stay authoritative; inspect their evidence rather
            # than synthesizing a second streaming-output log.
            return {
                **value,
                "chunks": [],
                "nextCursor": 0,
                "hasMore": False,
                "cursorGap": False,
            }
        result = self.journal.read(
            args["sessionId"],
            args["id"],
            args.get("cursor", 0),
            args.get("maxBytes", 16384),
        )
        result["revision"] = str(result["revision"])
        if result["source"] == "kernel":
            result["controlAvailable"] = False
        return result

    async def dispatch(self, action, args, origin, command_id=None):
        from .errors import AppError

        sid = args["sessionId"]
        self.service._session(sid)
        try:
            if action == "operations.list":
                values = self.journal.list(sid, args.get("limit", 50)) + self.sources(
                    sid
                )
                values.sort(key=lambda row: row.get("createdAt") or 0, reverse=True)
                result = {
                    "operations": values[: args.get("limit", 50)],
                    "requests": self.requests.list(sid),
                    "capabilities": {
                        "durableProcessOutput": True,
                        "pty": None,
                        "ptyRequiresHostOptIn": True,
                        "nativeWindows": False,
                    },
                }
            elif action in {"operations.submit", "operations.write"}:
                result = await self.mutate(action, args, origin)
            elif action == "operations.request":
                result = self.requests.read(sid, args["requestId"])
            elif action == "operations.cancel":
                result = await self.cancel(sid, args["id"], origin)
            elif action == "operations.wait":
                # Capture the event before reading the revision to avoid a
                # change slipping between snapshot and subscription.
                deadline = (
                    asyncio.get_running_loop().time() + args.get("waitMs", 1000) / 1000
                )
                while True:
                    changed = self.changed
                    result = self.read(args)
                    if (
                        str(result["revision"]) != args.get("afterRevision")
                        or self.closed
                    ):
                        break
                    remaining = deadline - asyncio.get_running_loop().time()
                    if remaining <= 0:
                        break
                    try:
                        await asyncio.wait_for(changed.wait(), remaining)
                    except TimeoutError:
                        break
            elif action == "operations.status":
                result = self.status(sid, args["id"])
            else:
                result = self.read(args)
            return {"accepted": True, "result": result, "effects": []}
        except (TypeError, ValueError, RuntimeError) as exc:
            raise AppError(str(exc), 409) from exc

    async def mutate(self, action, args, origin, *, integration_id=None):
        sid = args["sessionId"]
        session = self.service._session(sid)
        existing = self.requests.existing(sid, action, args, origin)
        if existing is not None:
            return existing
        if session.get("ownership", {}).get("status") in {"blocked", "yielding", "yielded", "taking-over"}:
            raise ValueError("This conversation is read-only on this host")
        if not args["requestId"].strip():
            raise ValueError("A stable requestId is required")
        runtime = self.service.runtime
        if runtime is None:
            raise ValueError("A conversation runtime is required")
        if action == "operations.submit":
            for question_id in args.get("questionIds", []):
                self.service.questions.answer_for_dependency(sid, question_id)
            payload = {"command": args["command"], "questionIds": args.get("questionIds", []),
                       **{key: args[key] for key in ("timeout", "pty") if key in args}}
            if integration_id is not None:
                payload['integrationId'] = integration_id
        else:
            value = self.status(sid, args["id"])
            if value["source"] != "process" or not value.get("controlAvailable") or value["state"] not in ACTIVE:
                raise ValueError("The original process is unavailable; input was not sent")
            payload = {"processId": value["sourceId"], "runtimeSessionId": value["runtimeSessionId"],
                       "ownerId": value["ownerId"], "operationId": args["id"],
                       "stdin": args.get("stdin", ""), "closeStdin": args.get("closeStdin", False)}
        receipt, fresh = self.requests.begin(sid, action, args, origin)
        if not fresh:
            return receipt
        self.notify()
        try:
            if action == "operations.submit" and self.service.management is not None:
                await self.service.management.ensure_runtime(session)
            if integration_id is not None:
                supports = getattr(runtime, 'integration_validation_supported', None)
                if not callable(supports) or await supports(sid) is not True:
                    return self.requests.finish(receipt, 'rejected', error={
                        'message': 'This runtime cannot enforce integration admission. No validation command was submitted.'})
            response = await runtime.control(sid, action, {**payload, "actor": origin})
            result = response.get("result", response)
            if result.get("success") is False:
                return self.requests.finish(receipt, "rejected", error=result.get("error", {}))
            output = result.get("output", {})
            if result.get("success") is not True or not isinstance(output, dict) or not output.get("process_id"):
                raise ValueError("The runtime did not return confirmed process admission evidence")
            identity = output.get("process_id") or args.get("id")
            return self.requests.finish(receipt, "accepted", operationId=identity,
                callId=response.get("callId"),
                admission={key: output[key] for key in ("process_id", "owner_id", "state", "returncode", "pty", "stdin_closed", "eof_semantics") if key in output})
        except BaseException:
            self.requests.finish(receipt, "outcome_unknown", message="The host did not confirm this request. It was not replayed; inspect saved operation evidence before deciding what to do next.")
            raise
        finally:
            self.notify()

    async def cancel(self, session_id, identity, origin):
        value = self.status(session_id, identity)
        if value["state"] not in ACTIVE:
            return value
        if value["source"] == "kernel-cell":
            from .computation import dispatch

            metadata = value["metadata"]
            return await dispatch(
                self.service,
                "kernels.interrupt",
                {
                    "sessionId": session_id,
                    "kernelId": metadata["kernelId"],
                    "generation": metadata["generation"],
                    "cellId": identity,
                },
                origin,
            )
        if value["source"] != "process":
            raise ValueError(
                "Cancellation is unavailable for this receipt adapter; use the existing worker or Smart Tool controls"
            )
        if value["state"] not in ACTIVE:
            return value
        session = self.service._session(session_id)
        if session.get("ownership", {}).get("status") in {
            "blocked",
            "yielding",
            "yielded",
            "taking-over",
        }:
            raise ValueError("This conversation is read-only on this host")
        runtime = self.service.runtime
        if runtime is None:
            raise ValueError(
                "The owning runtime is unavailable; cancellation was not attempted"
            )
        # Never mount/resume a missing runtime just to cancel historical work.
        response = await runtime.control(
            session_id,
            "operations.cancel",
            {
                "processId": value["sourceId"],
                "runtimeSessionId": value["runtimeSessionId"],
                "ownerId": value["ownerId"],
                "operationId": identity,
                "actor": origin,
            },
        )
        result = response.get("result", response) if isinstance(response, dict) else {}
        if result.get("success") is False:
            raise ValueError(
                result.get("error", {}).get("message", "Cancellation denied")
            )
        return {**self.status(session_id, identity), "request": response}

    def interrupted(self, session_id, *, runtime_owner_id=None, owned_operations_released=False):
        released = bool(runtime_owner_id) and owned_operations_released is True
        with self.journal.lock:
            for observation in self.pending.values():
                if (observation['sessionId'] == session_id and
                        (runtime_owner_id is None or observation['runtimeOwnerId'] == runtime_owner_id)):
                    observation['ended'] = True
                    if released:
                        observation['current'] = False
            self.journal.recover(
                session_id,
                RUNTIME_ENDED,
            )
            if runtime_owner_id:
                # Root exit ends its observer/control dependency, not detached
                # effects. Only containment proves all owned work settled.
                # Neither fact invents a final event or belongs to another run.
                with self.journal.db:
                    after = ''
                    while page := self.journal.db.execute(
                            "SELECT id,value FROM operations WHERE session_id=? AND id>? "
                            "AND json_extract(value,'$.hostRuntimeOwnerId')=? "
                            "AND json_extract(value,'$.state') NOT IN ('completed','failed','cancelled') "
                            "ORDER BY id LIMIT 128", (session_id, after, runtime_owner_id)).fetchall():
                        for identity, encoded in page:
                            value = json.loads(encoded)
                            evidence = {'runtimeOwnerId': runtime_owner_id,
                                        'kind': 'windows-job-settled' if released else 'runtime-observer-ended'}
                            if not self._released(value) and value.get('hostLifecycleRelease') != evidence:
                                value['hostLifecycleRelease'] = evidence
                                value['revision'] += 1
                                self.journal._save(value)
                            after = identity
            # The old observer no longer keeps this host busy. Its uncertain
            # effects stay in history; native ownership is checked separately.
            for key in self._unobserved:
                if key[0] == session_id and (runtime_owner_id is None or key[2] == runtime_owner_id):
                    self._unobserved[key] = False
            self._restore_native_hints(session_id, runtime_owner_id)
        self._wake_update()
        self.notify()

    async def close(self):
        self.closed = True
        self.notify()
        await asyncio.gather(*self.pending, return_exceptions=True)
        self.journal.close()
