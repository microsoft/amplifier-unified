"""Managed Smart Tool installs and standards-based MCP connections.

Catalog metadata is inert. Only an explicit install or connect action executes
code. All MCP operations run in the task which owns their transport lifetime;
this is important because the SDK's AnyIO cancel scopes are task-local.
"""
from __future__ import annotations

import asyncio
import copy
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import sys
import time
from urllib.parse import urlsplit
import uuid

import yaml

CATALOG_REPOSITORY = "https://github.com/microsoft/amplifier-smart-tools-catalog.git"
PLATFORM_SMART_TOOLS = {
    "reality-check": {
        "repository": "https://github.com/microsoft/amplifier-smart-tool-reality-check",
        "ref": "main",
        "path": ".",
        "internalRole": "platform-verifier",
    },
    "smart-tool-creator": {
        "repository": "https://github.com/microsoft/amplifier-smart-tool-creator",
        "ref": "main",
        "path": ".",
        "internalRole": "platform-builder",
    },
}


def _venv_python(install_dir: Path, *, is_windows: bool | None = None) -> Path:
    win = (os.name == "nt") if is_windows is None else is_windows
    if win:
        return install_dir / "venv" / "Scripts" / "python.exe"
    return install_dir / "venv" / "bin" / "python"


def _venv_interpreter() -> str:
    """Return the host Python executable suitable for creating Smart Tool venvs."""
    exe = Path(sys.executable)
    if os.name == "nt" and exe.name.lower() == "pythonw.exe":
        console_exe = exe.with_name("python.exe")
        if console_exe.is_file():
            return str(console_exe)
    return sys.executable
APP_MIME = "text/html;profile=mcp-app"
MAX_RESULT_BYTES = 2_000_000
MAX_HTML_BYTES = 2_000_000
MAX_TOOLS = 500
ENV_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
EXTRA_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]*$")


def configuration_key(config):
    """Bind an open surface to the exact executable configuration it reviewed."""
    fields = ("id", "command", "args", "env", "cwd")
    if config.get("transport", "stdio") != "stdio":
        fields += ("transport", "url", "headers", "auth")
        # Existing registrations keep their exact credential-file identity.
        # Only an explicitly configured OAuth client adds a new binding.
        if config.get("oauth"):
            fields += ("oauth",)
    values = {key: config.get(key) for key in fields}
    return hashlib.sha256(json.dumps(values, sort_keys=True).encode()).hexdigest()


def _json(value):
    if hasattr(value, "model_dump"):
        return value.model_dump(mode="json", by_alias=True, exclude_unset=True)
    return value


def _bounded(value, limit=MAX_RESULT_BYTES):
    value = _json(value)
    if len(json.dumps(value, ensure_ascii=False).encode()) > limit:
        raise ValueError("The tool response is too large. Ask the tool for a smaller page or artifact reference.")
    return value


def _ui(tool):
    meta = tool.get("_meta") or {}
    ui = meta.get("ui", {})
    return ui if isinstance(ui, dict) else {}


def _visible(tool, origin):
    visibility = _ui(tool).get("visibility", ["model", "app"])
    return ("app" if origin == "app" else "model") in visibility


def _repository(value):
    if not isinstance(value, str) or len(value) > 2000 or any(c.isspace() for c in value):
        raise ValueError("Enter a credential-free HTTPS Git repository URL.")
    parsed = urlsplit(value)
    if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password or parsed.query or parsed.fragment:
        raise ValueError("Enter a credential-free HTTPS Git repository URL.")
    return value.rstrip("/")


def _canonical_repository(value):
    parsed = urlsplit(str(value or "").rstrip("/"))
    host = (parsed.hostname or "").casefold()
    port = f":{parsed.port}" if parsed.port else ""
    path = parsed.path.rstrip("/")
    if path.casefold().endswith(".git"):
        path = path[:-4]
    return f"{parsed.scheme.casefold()}://{host}{port}{path}"


def _relative(value):
    value = value or "."
    if not isinstance(value, str) or "\x00" in value or Path(value).is_absolute() or ".." in Path(value).parts:
        raise ValueError("The tool path must remain inside its repository.")
    return value


def _install_environment():
    from mcp.client.stdio import get_default_environment
    environment = get_default_environment()
    for name in ("TMPDIR", "TEMP", "TMP", "LANG", "LC_ALL", "SSL_CERT_FILE", "SSL_CERT_DIR"):
        if name in os.environ:
            environment[name] = os.environ[name]
    environment["GIT_TERMINAL_PROMPT"] = "0"
    # Discovery must not inherit checkout hooks or attribute filters configured
    # elsewhere on the machine. Authentication is supplied explicitly below.
    environment["GIT_CONFIG_GLOBAL"] = os.devnull
    environment["GIT_CONFIG_SYSTEM"] = os.devnull
    if os.environ.get("AMPLIFIER_GITHUB_ACCESS") == "anonymous":
        from .reset import repository_environment
        return repository_environment(environment, anonymous=True)
    if shutil.which("gh"):
        environment.update({"GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "credential.https://github.com.helper", "GIT_CONFIG_VALUE_0": "!gh auth git-credential"})
    return environment


def _inside(root, relative):
    candidate = (root / _relative(relative)).resolve()
    if not candidate.is_relative_to(root.resolve()):
        raise ValueError("A tool file points outside its repository.")
    return candidate


def _manifest(text):
    if len(text.encode()) > 256_000 or not text.startswith("---\n"):
        raise ValueError("SMART_TOOL.md needs bounded YAML front matter.")
    parts = text.split("\n---", 1)
    if len(parts) != 2:
        raise ValueError("SMART_TOOL.md has incomplete front matter.")
    data = yaml.safe_load(parts[0][4:])
    if not isinstance(data, dict) or data.get("smart_tool_format") != 1:
        raise ValueError("Only Smart Tool manifest format 1 is supported.")
    for key in ("name", "version", "description"):
        if not isinstance(data.get(key), str) or not data[key].strip():
            raise ValueError(f"The Smart Tool manifest needs {key}.")
    # Requirements and instructions are displayed, never evaluated as commands.
    return _bounded(data, 32_000)


from .mcp_connection import Connection as _Connection
from .smart_tool_lifecycle import Lifecycle


from .smart_tool_updates import ManagedUpdates


class SmartToolsManager(Lifecycle, ManagedUpdates):
    def clean_start_snapshot(self):
        """Only inactive registrations and their exact local OAuth copies."""
        from .clean_start_reset import private_snapshot, CleanStartUnchanged
        if (self.connections or self.install_lock.locked() or self.batch_lock.locked()
                or any(lock.locked() for lock in self.connection_locks.values())
                or any(row.get('task') and not row['task'].done() for row in self.oauth.sessions.values())
                or self.service.db.execute("SELECT 1 FROM smart_tool_operations WHERE json_extract(value,'$.status') IN ('running','queued') LIMIT 1").fetchone()):
            raise CleanStartUnchanged('Disconnect active tools and finish their operations before Start fresh.')
        rows = copy.deepcopy(self.state['servers'])
        if len(rows) > 100:
            raise ValueError('Review the tool connections before Start fresh.')
        credentials = {}
        for row in rows:
            if row.get('auth') == 'oauth':
                name = configuration_key(row) + '.json'
                credentials[name] = private_snapshot(self.root / 'credentials' / name, self.service.data_dir)
        return {'servers': rows, 'credentials': credentials}

    def clean_start(self, expected):
        from .clean_start_reset import forget_file
        if self.clean_start_snapshot() != expected:
            raise ValueError('Tool connections changed. Preview Start fresh again.')
        for name, snapshot in expected['credentials'].items():
            forget_file(self.root / 'credentials' / name, self.service.data_dir, snapshot)
        # Installed tools, retained results and history have separate owners.
        self.state['servers'] = []
        self.schemas.clear()
        self.oauth.sessions.clear()

    def __init__(self, service):
        self.service = service
        self.root = Path(service.data_dir) / "smart-tools"
        self.root.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.connections = {}
        self.schemas = {}
        from .mcp_oauth import Authorization
        self.oauth = Authorization(self)
        from .mcp_account import Accounts
        self.accounts = Accounts(self)
        self.connection_locks = {}
        self._ensure_locks = {}
        self.install_lock = asyncio.Lock()
        self.batch_lock = asyncio.Lock()
        self.closed = False
        from .mcp_interactions import Interactions
        self.interactions = Interactions(self)
        from .mcp_tasks import Tasks
        self.tasks = Tasks(self)
        service.db.execute("CREATE TABLE IF NOT EXISTS smart_tool_operations (id TEXT PRIMARY KEY, value TEXT NOT NULL)")
        service.db.execute("CREATE TABLE IF NOT EXISTS state_resources (id TEXT PRIMARY KEY, value TEXT NOT NULL)")
        from .storage_migration import index_operations
        index_operations(service.db)
        state = service.state.setdefault("smartTools", {})
        for field in ("servers", "operations", "catalog", "installations"):
            state.setdefault(field, [])
        from .mcp_events import Events
        self.events = Events(self)
        from .mcp_skills_bridge import SkillsBridge
        self.skills_bridge = SkillsBridge(self)
        state["servers"] = [server for server in state["servers"] if server.get("ephemeral") is not True]
        for server in state["servers"]:
            server.update(status="disconnected", connectionState="disconnected", tools=[], loadedSchemas={}, catalogState="stale", account={"status":"unconfirmed", "expected":copy.deepcopy(server["accountBinding"]), "revision":server.get("accountRevision", 0)} if server.get("accountBinding") else {"status":"unknown"}, login={"id":server["id"],"phase":"idle"})
        self._annotate_installations()
        for operation in state["operations"]:
            # The receipt may be newer than the last coalesced app snapshot.
            # Import legacy overview-only records, never overwrite a durable result.
            if not service.db.execute("SELECT 1 FROM smart_tool_operations WHERE id=?", (operation['id'],)).fetchone():
                self.persist_operation(operation)
        # Interrupted operations can outlive the bounded overview in app state.
        for identity, value in service.db.execute("SELECT id,value FROM smart_tool_operations WHERE json_extract(value,'$.status') IN ('running','queued')").fetchall():
            operation = json.loads(value)
            if operation.get("status") in {"running", "queued"}:
                operation.update(status="interrupted", error="The app restarted. Work was not replayed.", updatedAt=time.time())
                if operation.get("continuation"):
                    operation.update(continuation={"status": "interrupted"}, pendingInput=None, pendingInputs=[])
                for item in operation.get("items",[]):
                    if item.get("status") in {"running","queued"}:item.update(status="interrupted",error="The app restarted. Work was not replayed.")
                self.persist_operation(operation)
        state['operations'] = [json.loads(row[0]) for row in reversed(service.db.execute(
            "SELECT value FROM smart_tool_operations ORDER BY json_extract(value,'$.updatedAt') DESC, rowid DESC LIMIT 50"
        ).fetchall())]
        inspected = state.get('inspectedOperation', {})
        row = service.db.execute('SELECT value FROM smart_tool_operations WHERE id=?', (inspected.get('id'),)).fetchone()
        if row:
            state['inspectedOperation'] = json.loads(row[0])
        service.db.commit()

    def persist_operation(self, operation):
        """Write a receipt while holding service.lock; the caller publishes/commits."""
        overview = self._overview(operation)
        self.service.db.execute("INSERT OR REPLACE INTO smart_tool_operations VALUES (?, ?)", (operation["id"], json.dumps(overview)))
        operation.update(overview)
        if getattr(self.service, "operations", None):
            self.service.operations.notify()
        # In-flight records are excluded from result retention. Enforce the
        # completed-result budget once a result/outcome can actually change it.
        if operation.get('status') not in {'queued', 'running'}:
            from .storage_migration import trim_operations
            trim_operations(self.service.db, self.service.state)

    async def expire_results(self):
        """Enforce the existing body budget during the ordinary maintenance pass."""
        from .storage_migration import RESULT_EXPIRY_BATCH, refresh_operations, trim_operations
        async with self.service.lock:
            if self.closed or getattr(self.service, 'backup_in_progress', False):
                return 0
            try:
                result = trim_operations(self.service.db, self.service.state, expire_limit=RESULT_EXPIRY_BATCH)
                if result['changed']:
                    self.service._publish_changes(globals={'smartTools'})
                    if getattr(self.service, 'operations', None):
                        self.service.operations.notify()
                return result['expired']
            except BaseException:
                self.service.db.rollback()
                refresh_operations(self.service.db, self.service.state)
                raise

    def _overview(self, operation):
        overview = copy.deepcopy(operation)
        for field in ("result", "arguments"):
            if field not in overview:
                continue
            if isinstance(overview[field],dict) and '$resource' in overview[field]:
                continue
            text = json.dumps(overview[field], ensure_ascii=False)
            if len(text.encode()) > 16_000:
                from .resource_files import put
                overview[field] = {**put(self.service.db,overview[field]), "summary": "Stored tool data; read this state path for paginated details."}
        return overview

    def retention_accounting(self, before=None):
        """Page scalar receipt metadata; never hydrate resources or change retention."""
        if before is not None and (type(before) is not int or not 1 <= before <= 2**53 - 1):
            raise ValueError("Choose a valid storage evidence cursor.")
        # Legacy embedded bodies can be large. Do not parse oversized records
        # merely to count them; preserve their unknown payload accounting.
        fields = []
        for name in ('result', 'arguments'):
            fields.append(f"""CASE
                WHEN json_type(value,'$.{name}') IS NULL THEN 0
                WHEN json_type(value,'$.{name}.$resource') IS NOT NULL THEN
                    CASE WHEN json_type(value,'$.{name}.bytes')='integer'
                        AND json_extract(value,'$.{name}.bytes') BETWEEN 0 AND 9007199254740991
                        THEN json_extract(value,'$.{name}.bytes') END
                ELSE length(CAST(json_quote(json_extract(value,'$.{name}')) AS BLOB)) END""")
        rows = self.service.db.execute(f"""SELECT rowid,id,length(CAST(value AS BLOB)),
            CASE WHEN length(CAST(value AS BLOB))<=262144 THEN json_object(
                'status',substr(json_extract(value,'$.status'),1,100),
                'expired',json_extract(value,'$.resultExpired') IS 1,
                'receiptBytes',length(CAST(json_remove(value,'$.result','$.arguments') AS BLOB)),
                'resultBytes',{fields[0]},'argumentBytes',{fields[1]}) END
            FROM smart_tool_operations WHERE rowid<? ORDER BY rowid DESC LIMIT 33""",
            (before if before is not None else 2**63 - 1,)).fetchall()
        items = []
        for position, identity, record_bytes, projected in rows[:32]:
            item = {'id': identity, 'recordBytes': record_bytes, 'receiptBytes': None,
                    'resultBytes': None, 'argumentBytes': None, 'status': 'unaccounted'}
            if projected is not None:
                item.update(json.loads(projected))
            items.append(item)
        return {'owner': 'smartTools', 'items': items,
                'nextBefore': rows[31][0] if len(rows) > 32 else None,
                'recordBytes': sum(item['recordBytes'] for item in items),
                'receiptBytes': sum(item['receiptBytes'] or 0 for item in items),
                'payloadBytes': sum((item['resultBytes'] or 0) + (item['argumentBytes'] or 0) for item in items),
                'unaccountedCount': sum(any(item[key] is None for key in ('receiptBytes', 'resultBytes', 'argumentBytes')) for item in items),
                'note': 'Current logical receipt/body accounting for this page, not allocated disk or reclaimable bytes. Shared references may repeat bytes. Records over 256 KiB and incomplete body references remain unaccounted; no resources are opened.'}

    def operation(self, identity):
        row = self.service.db.execute("SELECT value FROM smart_tool_operations WHERE id=?", (identity,)).fetchone()
        if row:
            operation = json.loads(row[0])
            from .state_storage import resource
            for field in ('result','arguments'):
                value = operation.get(field)
                if isinstance(value,dict) and '$resource' in value:
                    operation[field] = resource(self.service.db,value['$resource'])
            return operation
        operation = next((item for item in self.state["operations"] if item["id"] == identity), None)
        return copy.deepcopy(operation)

    def read_operation(self, args):
        """Read a retained receipt without creating work or moving a shared cursor."""
        from .agent_state import _preview, read_state
        identity = args['operationId']
        operation = self.operation(identity)
        if operation is None:
            if identity in getattr(self.service, 'smart_tool_requests', {}):
                return {'operationId': identity, 'status': 'pending', 'operation': None}
            raise ValueError('This Smart Tool operation could not be found or is no longer retained.')
        # Paging must not silently mix a running receipt with its terminal result.
        revision = hashlib.sha256(json.dumps(operation, sort_keys=True).encode()).hexdigest()
        if args.get('operationRevision') not in (None, revision):
            raise ValueError('This operation changed. Read it again before continuing pages.')
        if args.get('format') == 'json' and args.get('path'):
            raise ValueError('JSON paging reads the whole operation; omit path.')
        if 'path' in args and args.get('format') != 'json':
            value = read_state(operation, {key: args[key] for key in ('path', 'offset', 'limit') if key in args}, reference_key='$operationPath')
            value.pop('revision', None)
        else:
            value = _preview(operation, '', 12000, reference_key='$operationPath')

        def long_reference(item):
            if isinstance(item, list):
                return any(long_reference(row) for row in item)
            if isinstance(item, dict):
                return any((key in {'$operationPath', 'path'} and isinstance(val, str) and len(val) > 4000)
                           or long_reference(val) for key, val in item.items())
            return False

        # Tool-owned keys can be arbitrarily long. Stream the original JSON if
        # their pointers/previews cannot fit the bounded structured interface.
        # This preserves every byte of string values without returning huge keys.
        text_page = 'path' in args and value.get('type') == 'string'
        oversized = not text_page and len(json.dumps(value, ensure_ascii=False)) > 26000
        json_mode = args.get('format') == 'json' or oversized or long_reference(value)
        if json_mode:
            serialized = json.dumps(operation, ensure_ascii=False)
            offset = args.get('offset', 0) if args.get('format') == 'json' else 0
            end = min(len(serialized), offset + min(args.get('limit', 12000), 12000))
            value = {'type': 'json', 'value': serialized[offset:end], 'offset': offset,
                     'total': len(serialized), 'nextOffset': end if end < len(serialized) else None}

        return {'operationId': identity, 'status': operation.get('status'),
                'operationRevision': revision, 'operation': value,
                'read': {'action': 'smartTools.readResult',
                         'args': {'operationId': identity, 'operationRevision': revision, **({'format': 'json'} if json_mode else {})},
                         'note': ('JSON pages contain the whole original operation. Continue with format=json and nextOffset; omit path.' if json_mode else
                                  'Paths are relative to this operation, not app state. Add path to read a preview in full; page with offset/limit and nextOffset. format=json pages the whole operation losslessly.')}}

    @property
    def state(self):
        return self.service.state["smartTools"]

    def _server(self, identity):
        row = next((row for row in self.state["servers"] if row["id"] == identity), None)
        if row is None:
            raise ValueError("This Smart Tool connection is no longer registered.")
        return row

    async def _change(self, callback, *, defer_publish=False):
        async with self.service.lock:
            result = callback(self.state)
            self._annotate_installations()
            if defer_publish:
                self.service._publish_smart_tool_update(defer_publish=True)
            else:
                self.service._publish_changes(globals={'smartTools'})
            return copy.deepcopy(result)

    def _redact(self, value):
        secrets = {
            os.environ[source] for server in self.state["servers"]
            for source in [*server.get("env", {}).values(), *server.get("headers", {}).values()]
            if source in os.environ and len(os.environ[source]) >= 4
        }
        secrets.update(self.oauth.secret_values())
        secrets.update(os.environ[name] for server in self.state["servers"]
                       if (name := server.get("oauth", {}).get("clientSecretEnv"))
                       and os.environ.get(name))
        def clean(item):
            if isinstance(item, str):
                for secret in secrets:
                    item = item.replace(secret, "[redacted]")
                return re.sub(r"(https?://)[^/\s:@]+:[^/\s@]+@", r"\1[redacted]@", item)
            if isinstance(item, dict):
                return {key: "[redacted]" if key.lower() in {"api_key", "apikey", "access_token", "refresh_token", "id_token", "authorization", "password", "client_secret"} else clean(val) for key, val in item.items()}
            if isinstance(item, list):
                return [clean(val) for val in item]
            return item
        return clean(value)

    async def command(self, action, args, command_id, origin="ui", *, defer_publish=False):
        args = copy.deepcopy(args)
        args["_commandId"] = command_id
        operation = {
            "id": command_id, "action": action, "origin": origin,
            "target": {key: args[key] for key in ("id", "name", "tool", "repository", "ref", "path", "sessionId", "uri", "names", "query") if key in args},
            "status": "running", "createdAt": time.time(), "updatedAt": time.time(),
        }
        event_control = action in {"smartTools.eventsCancel", "smartTools.eventsReconnect"}
        if event_control:
            operation["target"].update(subscriptionId=args["subscriptionId"],
                                       expectedRevision=args["expectedRevision"])
        if action in {"smartTools.call", "smartTools.resources", "smartTools.readResource"}:
            if action == "smartTools.call":
                operation["arguments"] = self._redact(copy.deepcopy(args.get("arguments", {})))
            server = next((row for row in self.state["servers"] if row["id"] == args.get("id")), None)
            if server is not None:
                operation["configuration"] = configuration_key(server)
                args.setdefault("_configuration", operation["configuration"])
        def add(state):
            # Do not lose an in-flight operation when trimming older results.
            previous = self.operation(command_id)
            if previous is not None and not (defer_publish and previous.get('action') == 'smartTools.appCall' and previous.get('status') == 'queued'):
                raise ValueError("This Smart Tool command already has a receipt.")
            state["operations"] = [row for row in state["operations"] if row['id'] != command_id and row.get("status") in {'running', 'queued'}] + [row for row in state["operations"] if row['id'] != command_id and row.get("status") not in {'running', 'queued'}][-49:]
            state["operations"].append(operation)
            self.persist_operation(operation)
        await self._change(add, defer_publish=defer_publish)
        def finish(**values):
            # Progress/continuation publication may have updated the same stored
            # operation while the one wire request was awaiting its result.
            current = self.operation(command_id)
            if current is not None:
                operation.update(current)
            operation.update(**values, updatedAt=time.time())
            if values.get("status") == "interrupted":
                # Apply to the current durable progress, AFTER the readback.
                # Otherwise its queued copy replaces cancellation's item edits.
                for item in operation.get("items", []):
                    if item.get("status") in {"running", "queued"}:
                        item.update(status="interrupted", error="The request was interrupted. Work was not replayed.")
            self.persist_operation(operation)
            for index, row in enumerate(self.state["operations"]):
                if row["id"] == command_id:
                    self.state["operations"][index] = operation
                    break
            owner=next((s for s in self.service.state.get('sessions',[]) if s['id']==args.get('sessionId')), {})
            if getattr(self.service,'diagnostics',None):
                self.service.diagnostics.record('smartTools',{'event':'smart-tool:operation','data':{'operationId':command_id,'action':action,'origin':origin,'status':operation['status'],'serverId':args.get('id'),'durationMs':round((time.time()-operation['createdAt'])*1000)}},session_id=owner.get('runtimeSessionId') or owner.get('id'),workspace=owner.get('workspace'))
        try:
            from .smart_tool_lifecycle import bounded_result
            result = await (self.install_batch(args, operation) if action == "smartTools.installBatch" else self.execute(action, args, origin=origin))
            from .mcp_interactions import Continuing
            if isinstance(result, Continuing):
                current = self.operation(result.operation_id)
                status = (current.get("continuation") or {}).get("status") or current["status"]
                return {"operationId": result.operation_id, "status": status}
            result = self._redact(bounded_result(result))
            is_error = isinstance(result, dict) and result.get("isError") is True
            error = " ".join(item.get("text", "") for item in result.get("content", []) if item.get("type") == "text")[:1500] if is_error else None
            failure_reason = {"failureReason": "tool_error"} if is_error and action == "smartTools.call" else {}
            await self._change(lambda _: finish(status="failed" if is_error else "completed", result=result, error=error, **failure_reason), defer_publish=defer_publish)
            return result
        except asyncio.CancelledError:
            await self._change(lambda _: finish(status="interrupted", error="The request was interrupted. Work was not replayed."), defer_publish=defer_publish)
            raise
        except Exception as exc:
            from .smart_tool_lifecycle import ConnectionUnavailable
            from .mcp_events import EventControlRejected
            if event_control and isinstance(exc, EventControlRejected):
                operation.update(failureReason=exc.code, requestState="not_sent")
            elif not event_control and isinstance(exc, ConnectionUnavailable):
                operation.update(failureReason='connection_unavailable', requestState='not_sent')
            error = self._redact(str(exc))[:1500]
            computers = getattr(self.service, 'computers', None)
            if action == 'smartTools.call' and computers and computers.recognized(args.get('id'), args.get('name')):
                result = self._redact(getattr(exc, 'receipt', None) or {
                    'isError': True, 'content': [{'type': 'text', 'text': error}],
                    'structuredContent': {'message': error, 'code': getattr(exc, 'code', None) or 'computer_request_failed',
                                          'operationId': command_id}})
                await self._change(lambda _: finish(status="failed", error=error, result=result), defer_publish=defer_publish)
                return result
            await self._change(lambda _: finish(status="failed", error=error), defer_publish=defer_publish)
            return None

    async def install_batch(self, args, operation):
        # Snapshot before waiting for the install lane, so even a queued batch
        # has durable per-item intent and can be inspected after restart.
        if self.closed:
            raise ValueError('Smart Tools are shutting down.')
        if args.get('retryOperationId'):
            previous=self.operation(args['retryOperationId'])
            if not previous or previous.get('action')!='smartTools.installBatch' or previous.get('status') in {'running','queued'}:
                raise ValueError('Choose a finished or interrupted installation batch.')
            items=[{**row,'status':'queued','error':None} for row in previous.get('items',[]) if row.get('status')!='completed']
            if not items:raise ValueError('This batch has no unfinished installations.')
        else:
            ids=args.get('ids',[])
            if not ids or len(ids)!=len(set(ids)):
                raise ValueError('Select one or more different catalog items.')
            catalog={row['id']:row for row in self.state['catalog']}
            if any(identity not in catalog for identity in ids):
                raise ValueError('The catalog changed. Refresh it before installing.')
            items=[{'id':identity,'name':catalog[identity]['name'],'source':{key:catalog[identity][key] for key in ('repository','ref','path') if key in catalog[identity]},'status':'queued'} for identity in ids]
            for item in items:
                if args.get('extrasById',{}).get(item['id']):item['source']['extras']=args['extrasById'][item['id']]
        def progress():
            operation.update(items=copy.deepcopy(items),updatedAt=time.time())
            self.persist_operation(operation)
        await self._change(lambda _:progress())
        async with self.batch_lock:
            for item in items:
                item['status']='running'
                await self._change(lambda _:progress())
                try:
                    result=await self.install(item['source'])
                    item.update(status='completed',installationId=result.get('id'))
                except asyncio.CancelledError:
                    for unfinished in items:
                        if unfinished['status'] in {'running','queued'}:unfinished.update(status='interrupted',error='Installation interrupted. Review before retrying.')
                    await self._change(lambda _:progress())
                    raise
                except Exception as exc:
                    item.update(status='failed',error=self._redact(str(exc))[:500])
                await self._change(lambda _:progress())
            failed=sum(row['status']!='completed' for row in items)
            return {'completed':len(items)-failed,'failed':failed,'isError':bool(failed),'content':[{'type':'text','text':f"{len(items)-failed} installed; {failed} need attention."}]}

    async def execute(self, action, args, origin="ui"):
        if self.closed:
            raise ValueError("Smart Tools are shutting down.")
        name = action.removeprefix("smartTools.")
        if name == "resume":
            return await self.interactions.resume(args)
        if name in {"taskGet", "taskResult", "taskCancel", "taskUpdate", "taskRecover"}:
            return await self.tasks.execute(name, args)
        if name == "taskSubscribe":
            return await self.tasks.subscribe(args)
        if name in {"skillsInspect", "skillsSource", "skillsDiscover", "skillsGrant"}:
            return await self.skills_bridge.ui(name, args, origin)
        if name == "eventsDiscover":
            return await self.events.discover(args)
        if name in {"eventsSubscribe", "subscribe"}:
            return await self.events.start({**args, **({"mode": "listen"} if name == "subscribe" else {})}, args["_commandId"])
        if name == "eventsCancel":
            return await self.events.cancel(args)
        if name == "eventsReconnect":
            return await self.events.reconnect(args, args["_commandId"])
        if name == "authStart":
            return await self.oauth.start(args["id"], args.get("redirectOrigin"))
        if name == "authStatus":
            return self.oauth.status(args["id"])
        if name == "authCancel":
            return await self.oauth.cancel(args["id"])
        if name == "authForget":
            return await self.oauth.forget(args["id"])
        if name == "accountAccept":
            return await self.accounts.accept(args, origin)
        if name == "configure":
            return await self.configure(args)
        if name == "remove":
            await self.oauth.forget(args["id"])
            async with self.connection_locks.setdefault(args["id"], asyncio.Lock()):
                await self._disconnect(args["id"])
                result = await self._change(lambda state: state.update(servers=[row for row in state["servers"] if row["id"] != args["id"]]))
                from .computer_resolution import invalidate_client_defaults
                invalidate_client_defaults(self.service, args["id"])
                return result
        if name in {"connect", "reconnect"}:
            return await self.connect(args["id"], reconnect=name == "reconnect")
        if name == "discover":
            return await self.discover(args, origin)
        if name == "schemas":
            return await self.load_schemas(args, origin)
        if name == "uninstall":
            return await self.uninstall(args["id"])
        if name == "disconnect":
            await self.disconnect(args["id"])
            return {"id": args["id"], "status": "disconnected"}
        if name == "call":
            from .computers import CALL, INTERRUPT, TOOLS
            catalog = {tool.get('name') for tool in self._server(args['id']).get('tools', [])}
            if {CALL, INTERRUPT}.issubset(catalog) and args['name'] in TOOLS:
                sid = args.get('sessionId')
                receipt = await self.service.computers._dispatch('computers.call', {
                    'sessionId': sid, 'deviceId': args['id'], 'name': args['name'],
                    'arguments': args.get('arguments', {})}, origin, sid, args.get('_commandId'))
                return receipt['result']
            return await self.call_tool(args["id"], args["name"], args.get("arguments", {}), origin=origin, timeout_seconds=args.get("timeoutSeconds", 60), allowed_tools=args.get("_allowedTools"), expected_configuration=args.get("_configuration"), expected_catalog=args.get("catalogRevision"), operation_id=args.get("_commandId"), task=args.get("task", False))
        if name in {"resources", "readResource"}:
            return await self.resource_request(args["id"], "read" if name == "readResource" else args.get("kind", "list"), uri=args.get("uri"), cursor=args.get("cursor"), expected_configuration=args.get("_configuration"),
                operation_id=args.get("_commandId") if name == "readResource" else None,
                dispatch_guard=args.get("_skillGuard"))
        if name == "catalog":
            return await self.catalog()
        if name == "inspect":
            return await self.inspect(args)
        if name == "install":
            return await self.install(args)
        if name == "ensure":
            return await self.ensure(args)
        raise ValueError("Unknown Smart Tool action.")

    async def resource_request(self, identity, kind, *, uri=None, cursor=None, expected_configuration=None, operation_id=None, dispatch_guard=None):
        """Forward bounded MCP resource requests, never resolve URIs in the host.

        The configured server owns resource authorization. A view gets only its
        saved server binding, with no authority to choose another connection.
        Large media must use tool-defined bounded resource chunks.
        """
        connection = await self._connection(identity)
        key = configuration_key(self._server(identity))
        if expected_configuration is not None and key != expected_configuration:
            raise ValueError("This tool's connection settings changed. Reopen its view before using it.")
        if "resources" not in self._server(identity).get("capabilities", {}):
            raise ValueError("This MCP server does not advertise resource access.")
        if kind == "read":
            if not isinstance(uri, str) or not uri or len(uri) > 4000 or any(ord(c) < 32 for c in uri):
                raise ValueError("Choose a resource URI supplied by this tool.")
            parsed = urlsplit(uri)
            if not parsed.scheme or parsed.username or parsed.password:
                raise ValueError("Resource URIs must be absolute and contain no credentials.")
            if operation_id is not None:
                result = await self.interactions.invoke(operation_id, connection, uri, None,
                    method="read_resource", timeout=30, dispatch_guard=dispatch_guard)
                from .mcp_interactions import Continuing
                if isinstance(result, Continuing):
                    return result
            else:
                result = await connection.request("read_resource", uri, timeout=30,
                    **({"dispatch_guard": dispatch_guard} if dispatch_guard else {}))
        elif kind in {"list", "templates"}:
            if cursor is not None and (not isinstance(cursor, str) or len(cursor) > 4000):
                raise ValueError("The resource cursor is invalid.")
            result = await connection.request("list_resources" if kind == "list" else "list_resource_templates", cursor=cursor, timeout=30)
        else:
            raise ValueError("Unknown resource operation.")
        if self.connections.get(identity) is not connection or configuration_key(self._server(identity)) != key:
            raise ValueError("The resource connection changed while reading. Reopen its view.")
        return self._redact(_bounded(result))

    async def read_app(self, identity, uri):
        connection = await self._connection(identity)
        tools = self._server(identity)["tools"]
        if not isinstance(uri, str) or not uri.startswith("ui://") or not any(_ui(tool).get("resourceUri") == uri for tool in tools):
            raise ValueError("This view was not advertised by this MCP connection.")
        result = _bounded(await connection.request("read_resource", uri, timeout=30), MAX_HTML_BYTES + 32_000)
        contents = result.get("contents", [])
        content = next((item for item in contents if str(item.get("uri")) == uri), None)
        if content is None or content.get("mimeType", "").replace(" ", "").lower() != APP_MIME:
            raise ValueError("This view is not an MCP App HTML resource.")
        html = content.get("text")
        if not isinstance(html, str) or len(html.encode()) > MAX_HTML_BYTES:
            raise ValueError("MCP App HTML must be text smaller than 2 MB.")
        meta = content.get("_meta", {})
        ui = meta.get("ui", {}) if isinstance(meta, dict) else {}
        if not isinstance(ui, dict):
            raise ValueError("The MCP App resource metadata is invalid.")
        # The host decides which requested permissions it actually grants.
        return {"uri": uri, "html": self._redact(html), "csp": ui.get("csp", {}), "permissions": ui.get("permissions", {}), "meta": _bounded(meta, 32_000), "tools": [tool["name"] for tool in tools if _visible(tool, "app")]}

    async def _run(self, argv, *, cwd=None, timeout=120, env=None):
        started = asyncio.get_running_loop().time()
        process = await asyncio.create_subprocess_exec(*argv, cwd=cwd, env=env, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
        try:
            out, err = await asyncio.wait_for(process.communicate(), timeout)
        except BaseException:
            if process.returncode is None:
                process.kill()
            await process.communicate()
            raise
        if process.returncode:
            from .reset import anonymous_retry_environment
            retry = anonymous_retry_environment(argv, env, out, err)
            remaining = timeout - (asyncio.get_running_loop().time() - started)
            if retry is not None and remaining > 0:
                return await self._run(argv, cwd=cwd, timeout=remaining, env=retry)
            detail = self._redact(err.decode(errors="replace"))[-1500:]
            raise ValueError(f"{Path(argv[0]).name} failed: {detail or 'The command did not complete.'}")
        if len(out) > 2_000_000:
            raise ValueError("The command returned too much metadata.")
        return out.decode(errors="replace").strip()

    async def _checkout(self, repository, ref=None):
        repository = _repository(repository)
        if ref is not None and (not isinstance(ref, str) or not ref or ref.startswith("-") or any(c.isspace() for c in ref) or len(ref) > 200):
            raise ValueError("Enter a Git branch, tag, or commit as the revision.")
        folder = self.root / "sources" / uuid.uuid4().hex
        folder.parent.mkdir(exist_ok=True, mode=0o700)
        env = _install_environment()
        try:
            await self._run(["git", "init", "--quiet", str(folder)], env=env)
            await self._run(["git", "remote", "add", "origin", repository], cwd=folder, env=env)
            await self._run(["git", "fetch", "--quiet", "--depth=1", repository, ref or "HEAD"], cwd=folder, env=env)
            commit = await self._run(["git", "rev-parse", "FETCH_HEAD"], cwd=folder, env=env)
            await self._run(["git", "-c", f"core.hooksPath={os.devnull}", "checkout", "--quiet", "--detach", commit], cwd=folder, env=env)
            return folder, commit
        except BaseException:
            shutil.rmtree(folder, ignore_errors=True)
            raise

    def _inspect_checkout(self, checkout, repository, commit, args):
        root = _inside(checkout, args.get("path"))
        descriptor_path = _inside(root, "smart-tool.json")
        if not descriptor_path.is_file() or descriptor_path.stat().st_size > 32_000:
            raise ValueError("This folder needs a smart-tool.json descriptor smaller than 32 KB.")
        descriptor = json.loads(descriptor_path.read_text())
        if not isinstance(descriptor, dict) or not isinstance(descriptor.get("manifest"), str):
            raise ValueError("smart-tool.json must identify a manifest file.")
        argv = descriptor.get("cli_argv")
        if not isinstance(argv, list) or not argv or any(not isinstance(item, str) for item in argv):
            raise ValueError("smart-tool.json must contain a nonempty cli_argv array.")
        manifest_path = _inside(root, descriptor["manifest"])
        if not manifest_path.is_file() or manifest_path.stat().st_size > 256_000:
            raise ValueError("The declared Smart Tool manifest is missing or too large.")
        manifest = _manifest(manifest_path.read_text())
        return {"repository": repository, "ref": args.get("ref") or "HEAD", "path": args.get("path") or ".", "commit": commit, "name": manifest["name"], "description": manifest["description"], "manifest": manifest, "descriptor": descriptor, "pythonSupported": (root / "pyproject.toml").is_file(), "status": "inspected"}

    async def inspect(self, args):
        repository = _repository(args["repository"])
        checkout, commit = await self._checkout(repository, args.get("ref"))
        try:
            return self._inspect_checkout(checkout, repository, commit, args)
        finally:
            shutil.rmtree(checkout, ignore_errors=True)

    async def catalog(self):
        checkout, commit = await self._checkout(CATALOG_REPOSITORY)
        try:
            rows = []
            for source_path in sorted((checkout / "tools").glob("*/source.json"))[:200]:
                if not source_path.resolve().is_relative_to(checkout.resolve()) or source_path.stat().st_size > 32_000:
                    continue
                try:
                    source = json.loads(source_path.read_text())
                    repository = _repository(source["repository"])
                    manifest_path = source_path.parent / "SMART_TOOL.md"
                    if not manifest_path.resolve().is_relative_to(checkout.resolve()):
                        continue
                    manifest = _manifest(manifest_path.read_text())
                    rows.append({"id": source_path.parent.name, "repository": repository, "ref": source.get("ref", "HEAD"), "path": _relative(source.get("path")), "name": manifest["name"], "description": manifest["description"], "version": manifest["version"], "manifest": manifest, "status": "listed"})
                except (KeyError, OSError, ValueError, yaml.YAMLError):
                    continue
            if not rows:
                raise ValueError("The catalog did not contain any valid Smart Tool entries.")
            await self._change(lambda state: state.update(catalog=rows, catalogCommit=commit, catalogCheckedAt=time.time()))
            return {"items": rows, "commit": commit}
        finally:
            shutil.rmtree(checkout, ignore_errors=True)

    async def install(self, args):
        repository = _repository(args["repository"])
        extras = args.get("extras", [])
        if not isinstance(extras, list) or len(extras) > 20 or any(not isinstance(extra, str) or not EXTRA_NAME.fullmatch(extra) for extra in extras):
            raise ValueError("Package extras must be simple names such as mcp.")
        async with self.install_lock:
            checkout, commit = await self._checkout(repository, args.get("ref"))
            install_dir = None
            try:
                info = self._inspect_checkout(checkout, repository, commit, args)
                if not info["pythonSupported"]:
                    raise ValueError("Automatic installation currently supports Python projects with pyproject.toml. Follow this tool's install instructions, then register its MCP server command.")
                canonical_repo = _canonical_repository(repository)
                identity_parts = [canonical_repo, commit, info["path"], sorted(extras)]
                if args.get('_runner_qualification') is True:
                    identity_parts.append('managed-runner-qualification-v1')
                identity = hashlib.sha256(json.dumps(identity_parts).encode()).hexdigest()[:24]
                install_dir = self.root / "installs" / identity
                python = _venv_python(install_dir)
                previous = next((row for row in self.state["installations"] if row["id"] == identity), None)
                if previous and python.exists():
                    return copy.deepcopy(previous)
                if install_dir.exists():
                    from .task_environments import remove_installation
                    await asyncio.to_thread(remove_installation, self.service.data_dir, identity, install_dir)
                install_dir.mkdir(parents=True, mode=0o700)
                source = install_dir / "source"
                shutil.move(str(checkout), source)
                from .host_dependencies import MissingHostDependency, require_uv

                try:
                    uv = require_uv()
                except MissingHostDependency as exc:
                    raise ValueError(str(exc)) from exc
                environment = _install_environment()
                if args.get('_runner_qualification') is True:
                    environment['UV_LINK_MODE'] = 'copy'
                venv_path = str(install_dir / "venv")
                if args.get('_runner_qualification') is True:
                    await self._run([uv, "venv", "--python", _venv_interpreter(), venv_path], timeout=120, env=environment)
                else:
                    version_spec = f"{sys.version_info.major}.{sys.version_info.minor}"
                    try:
                        await self._run([uv, "venv", "--python", version_spec, venv_path], timeout=120, env=environment)
                    except ValueError:
                        await self._run([uv, "venv", "--python", _venv_interpreter(), venv_path], timeout=120, env=environment)
                package = str(_inside(source, info["path"])) + ("[" + ",".join(extras) + "]" if extras else "")
                await self._run([uv, "pip", "install", "--python", str(python), package], timeout=600, env=environment)
                row = {**info, "id": identity, "status": "installed", "extras": extras, "installedAt": time.time(), "binDir": str(python.parent), "python": str(python), "sourceDir": str(_inside(source, info["path"])), "cliReady": bool(info.get("descriptor", {}).get("cli_argv")), "nextStep": "Register the tool's documented MCP executable from this bin folder. Installation does not start a server or configure model credentials."}
                if args.get('_runner_qualification') is True:
                    row['runnerCandidate'] = True
                    row['internalRole'] = 'test-runner'
                else:
                    role = self._platform_role(repository, info["path"])
                    if role:
                        row['internalRole'] = role
                if args.get('_update_from'): row['stagedFrom'] = args['_update_from']
                await self._change(lambda state: state.update(installations=[item for item in state["installations"] if item["id"] != identity] + [row]))
                if not args.get('_update_from') and args.get('_runner_qualification') is not True:
                    await self._prune_unreferenced_installations(
                        lambda item: (
                            item["id"] != identity
                            and not item.get("supersededBy")
                            and not item.get("stagedFrom")
                            and not item.get("runnerCandidate")
                            and _canonical_repository(item.get("repository")) == canonical_repo
                            and (item.get("path") or ".") == info["path"]
                        )
                    )
                return row
            except BaseException:
                if install_dir and not any(row["id"] == install_dir.name for row in self.state["installations"]):
                    from .task_environments import remove_installation
                    await asyncio.to_thread(remove_installation, self.service.data_dir, install_dir.name, install_dir, ignore_errors=True)
                raise
            finally:
                shutil.rmtree(checkout, ignore_errors=True)

    @staticmethod
    def _platform_role(repository, path="."):
        canonical = _canonical_repository(repository)
        rel_path = path or "."
        for spec in PLATFORM_SMART_TOOLS.values():
            if _canonical_repository(spec["repository"]) == canonical and (spec.get("path") or ".") == rel_path:
                return spec["internalRole"]
        return None

    @staticmethod
    def _cli_path(installation):
        bin_dir = installation.get("binDir")
        argv = (installation.get("descriptor") or {}).get("cli_argv")
        if not bin_dir or not isinstance(argv, list) or not argv or not isinstance(argv[0], str):
            return None
        candidate = Path(bin_dir) / argv[0]
        if candidate.is_file():
            return str(candidate)
        exe = candidate.with_suffix(".exe")
        if exe.is_file():
            return str(exe)
        return str(candidate)

    @staticmethod
    def _matches_ref(row, ref):
        if ref is None:
            return True
        wanted = str(ref).strip()
        if not wanted:
            return True
        if row.get("ref") == wanted:
            return True
        if re.fullmatch(r"[0-9a-fA-F]{7,40}", wanted):
            commit = str(row.get("commit") or "").lower()
            return bool(commit) and commit.startswith(wanted.lower())
        return False

    def find_active_installation(self, repository, *, path=".", extras=(), ref=None):
        canonical = _canonical_repository(repository)
        rel_path = _relative(path)
        wanted_extras = sorted(extras or ())
        for row in reversed(self.state["installations"]):
            if row.get("status") != "installed" or row.get("supersededBy") or row.get("stagedFrom"):
                continue
            if _canonical_repository(row.get("repository")) != canonical or (row.get("path") or ".") != rel_path:
                continue
            if sorted(row.get("extras") or ()) != wanted_extras:
                continue
            if not self._matches_ref(row, ref):
                continue
            python_path = row.get("python")
            if python_path and Path(python_path).is_file():
                return row
            install_dir = self.root / "installs" / str(row.get("id", ""))
            if (install_dir / "venv" / "bin" / "python").is_file() or (install_dir / "venv" / "Scripts" / "python.exe").is_file():
                return row
        return None

    async def ensure(self, args):
        """Return an active installation for a platform/catalog/git tool, installing once if absent."""
        tool_name = (args.get("tool") or "").strip()
        repository = (args.get("repository") or "").strip()
        explicit_ref = (args.get("ref") or "").strip() or None
        ref = explicit_ref
        path = args.get("path")
        extras = args.get("extras", [])
        if not isinstance(extras, list) or len(extras) > 20 or any(not isinstance(extra, str) or not EXTRA_NAME.fullmatch(extra) for extra in extras):
            raise ValueError("Package extras must be simple names such as mcp.")
        if tool_name and not repository:
            spec = PLATFORM_SMART_TOOLS.get(tool_name)
            if spec is not None:
                repository = spec["repository"]
                ref = ref or spec.get("ref")
                path = path or spec.get("path", ".")
            else:
                catalog = self.state.get("catalog") or []
                match = next((item for item in catalog if item.get("id") == tool_name or item.get("name") == tool_name), None)
                if match is None and not catalog:
                    await self.catalog()
                    match = next((item for item in self.state.get("catalog", []) if item.get("id") == tool_name or item.get("name") == tool_name), None)
                if match is None:
                    raise ValueError(f"Unknown Smart Tool '{tool_name}'. Supply a platform or catalog tool name, or a repository URL.")
                repository = match["repository"]
                ref = ref or match.get("ref")
                path = path or match.get("path", ".")
        if not repository:
            raise ValueError("Specify a Smart Tool name (tool) or repository URL.")
        repository = _repository(repository)
        rel_path = _relative(path)
        lock_key = (_canonical_repository(repository), rel_path, tuple(sorted(extras)))
        ensure_lock = self._ensure_locks.setdefault(lock_key, asyncio.Lock())
        async with ensure_lock:
            existing = self.find_active_installation(repository, path=rel_path, extras=extras, ref=explicit_ref)
            if existing is not None:
                return {
                    "installation": copy.deepcopy(existing),
                    "alreadyInstalled": True,
                    "binDir": existing.get("binDir"),
                    "cliPath": self._cli_path(existing),
                }
            install_args = {"repository": repository, "path": rel_path, "extras": extras}
            if ref:
                install_args["ref"] = ref
            installed = await self.install(install_args)
            return {
                "installation": copy.deepcopy(installed),
                "alreadyInstalled": False,
                "binDir": installed.get("binDir"),
                "cliPath": self._cli_path(installed),
            }

    def _runner_installation_ids(self):
        runner_ids = set()
        from .task_environments import local_configuration
        selected, _, _ = local_configuration(self.service)
        if selected and selected.get("installationId"):
            runner_ids.add(selected["installationId"])
        config_path = Path(self.service.data_dir) / "test-environments.json"
        if config_path.is_file():
            try:
                raw = json.loads(config_path.read_text())
                if isinstance(raw, dict) and raw.get("installationId"):
                    runner_ids.add(raw["installationId"])
            except (OSError, ValueError):
                pass
        return runner_ids

    def _annotate_installations(self):
        runner_ids = self._runner_installation_ids()
        for item in self.state["installations"]:
            descriptor = item.get("descriptor") or {}
            argv = descriptor.get("cli_argv")
            item["cliReady"] = isinstance(argv, list) and bool(argv)
            if item.get("runnerCandidate") or item.get("id") in runner_ids:
                item["internalRole"] = "test-runner"
            else:
                role = self._platform_role(item.get("repository"), item.get("path") or ".")
                if role:
                    item["internalRole"] = role
                elif item.get("internalRole") == "test-runner":
                    item.pop("internalRole", None)

    def _protected_installation_ids(self):
        protected = {server["installationId"] for server in self.state["servers"] if server.get("installationId")}
        protected.update(self._runner_installation_ids())
        return protected

    def _server_references_folder(self, resolved_folder):
        for server in self.state["servers"]:
            for path_value in (server.get("command"), server.get("cwd"), *server.get("args", [])):
                if isinstance(path_value, str) and path_value:
                    candidate = Path(path_value).expanduser()
                    if candidate.is_absolute() and candidate.resolve().is_relative_to(resolved_folder):
                        return True
        return False

    async def _prune_unreferenced_installations(self, predicate, *, acquire_lock=False):
        """Remove unreferenced duplicate or older superseded installs safely."""
        async def _run():
            candidates = [row for row in self.state["installations"] if predicate(row)]
            if not candidates:
                return []
            installs_root = (self.root / "installs").resolve()
            protected = self._protected_installation_ids()
            from .task_environments import remove_installation
            removed = set()
            for row in candidates:
                identity = row.get("id", "")
                if not identity or identity in protected or not re.fullmatch(r"[a-f0-9]{16,64}", identity):
                    continue
                folder = self.root / "installs" / identity
                if folder.is_symlink() or folder.parent.is_symlink():
                    continue
                resolved = folder.resolve()
                if not resolved.is_relative_to(installs_root) or self._server_references_folder(resolved):
                    continue
                try:
                    if folder.exists():
                        await asyncio.to_thread(remove_installation, self.service.data_dir, identity, folder)
                    removed.add(identity)
                except (ValueError, OSError):
                    continue
            if removed:
                await self._change(lambda state: state.update(
                    installations=[item for item in state["installations"] if item["id"] not in removed]
                ))
            return sorted(removed)

        if acquire_lock:
            async with self.install_lock:
                return await _run()
        return await _run()

    async def close(self):
        self.skills_bridge.close()
        await self.events.close()
        await self.tasks.close()
        await self.oauth.close()
        self.closed = True
        await asyncio.gather(*(connection.close() for connection in self.connections.values()), return_exceptions=True)
        self.interactions.active.clear()
        self.connections.clear()
        self.schemas.clear()
        if any(server.get("ephemeral") is True for server in self.state["servers"]):
            await self._change(lambda state: state.update(
                servers=[server for server in state["servers"] if server.get("ephemeral") is not True]
            ))
