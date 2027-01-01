"""A bounded, declarative agent canvas.

The canvas supports a snapshot subset of A2UI v0.8 adjacency-list components;
see docs/canvas.md. Rich HTML is served separately inside an opaque-origin sandbox.
"""
from __future__ import annotations

import base64
import copy
import json
import math
import os
import stat
from pathlib import Path
import time
import uuid
from urllib.parse import urlsplit

from .errors import _error
from .workspace_selection import initialize

MAX_TEXT = 1_000_000
MAX_IMAGE = 5_000_000
MAX_PDF = 20_000_000
MAX_HTML = 20_000_000
MAX_SURFACE = 100_000
MAX_APP_DATA = 256_000


class ReferencedFileChanged(ValueError):
    """The bytes read for a preview are not the exact referenced version."""

KINDS = ['auto', 'text', 'markdown', 'code', 'html', 'mermaid', 'dot', 'json', 'jsonl', 'image', 'pdf', 'a2ui', 'browser', 'babylon', 'mcp-app', 'settings', 'context-inspector', 'side-chat']
EXTENSIONS = {'.pdf':'pdf', '.md':'markdown', '.markdown':'markdown', '.html':'html', '.htm':'html',
    '.mmd':'mermaid', '.mermaid':'mermaid', '.dot':'dot', '.gv':'dot', '.json':'json',
    '.jsonl':'jsonl', '.ndjson':'jsonl', **{x:'image' for x in ['.png','.jpg','.jpeg','.webp','.gif']},
    **{x:'code' for x in ['.py','.js','.jsx','.ts','.tsx','.css','.yaml','.yml','.toml','.sh','.sql','.xml','.svg']}}


def preview_workspace_file(state, workspace, path):
    """Read a bounded registered-workspace file without selecting or creating a chat."""
    root = Path(workspace).expanduser().resolve(strict=True)
    if not any(row.get('available') is True and row.get('path')
               and Path(row['path']).expanduser().resolve() == root for row in state.get('workspaces', [])):
        _error('Choose an available registered workspace.')
    candidate = Path(path).expanduser()
    candidate = candidate if candidate.is_absolute() else root / candidate
    resolved = candidate.resolve(strict=True)
    if resolved == root or not resolved.is_relative_to(root):
        _error('Preview files must be inside the workspace.')
    # Walk from an open root on POSIX, refusing links at every component. This
    # closes the resolve/open symlink-swap race as well as ordinary escapes.
    descriptor = None
    try:
        if os.open in os.supports_dir_fd and hasattr(os, 'O_NOFOLLOW'):
            descriptor = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            parts = resolved.relative_to(root).parts
            for index, part in enumerate(parts):
                flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
                if index < len(parts) - 1:
                    flags |= os.O_DIRECTORY
                next_descriptor = os.open(part, flags, dir_fd=descriptor)
                os.close(descriptor)
                descriptor = next_descriptor
        else:
            descriptor = os.open(resolved, os.O_RDONLY | getattr(os, 'O_NONBLOCK', 0))
        info = os.fstat(descriptor)
        if not stat.S_ISREG(info.st_mode):
            _error('Choose a regular file to preview.')
        with os.fdopen(descriptor, 'rb') as stream:
            descriptor = None
            data = stream.read(512 * 1024 + 1)
    finally:
        if descriptor is not None:
            os.close(descriptor)
    truncated = len(data) > 512 * 1024
    data = data[:512 * 1024]
    kind = EXTENSIONS.get(resolved.suffix.lower(), 'text')
    binary = b'\0' in data or kind in {'image', 'pdf'}
    content = ''
    if not binary:
        try:
            # A truncated UTF-8 character is not a binary file.
            import codecs
            content = codecs.getincrementaldecoder('utf-8')().decode(data, final=not truncated)
        except UnicodeDecodeError:
            binary = True
    return {'path': str(resolved), 'name': resolved.name, 'kind': kind,
            'content': content, 'truncated': truncated, 'size': info.st_size,
            'language': resolved.suffix.lstrip('.').lower() if kind == 'code' else None,
            'binary': binary}


def _pdf(data):
    # Snapshot the original bytes. The isolated client parser reports malformed
    # or encrypted documents; even those can still be downloaded unchanged.
    if len(data) > MAX_PDF:
        _error('PDF files must be 20 MB or smaller.')
    return 'data:application/pdf;base64,' + base64.b64encode(data).decode('ascii')


def _image(data):
    if len(data) > MAX_IMAGE:
        _error("Canvas images must be 5 MB or smaller.")
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        mime = "image/png"
    elif data.startswith(b"\xff\xd8\xff"):
        mime = "image/jpeg"
    elif len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        mime = "image/webp"
    elif data.startswith((b"GIF87a", b"GIF89a")):
        mime = "image/gif"
    else:
        _error("Preview a PNG, JPEG, WebP, or GIF image. SVG and HTML are not supported.")
    return "data:" + mime + ";base64," + base64.b64encode(data).decode("ascii")


def validate_surface(surface):
    if not isinstance(surface, dict) or set(surface) - {"surfaceId", "root", "components"}:
        _error("A canvas surface needs surfaceId, root, and components.")
    if len(json.dumps(surface)) > MAX_SURFACE:
        _error("The canvas surface is too large.")
    if not isinstance(surface.get("surfaceId"), str) or not 0 < len(surface["surfaceId"]) <= 100:
        _error("Enter a surfaceId of up to 100 characters.")
    components = surface.get("components")
    if not isinstance(components, list) or not 1 <= len(components) <= 100:
        _error("A canvas surface supports 1–100 components.")
    rows, edges = {}, {}
    for item in components:
        if not isinstance(item, dict) or set(item) != {"id", "component"}:
            _error("Each component needs only id and component.")
        identity, component = item["id"], item["component"]
        if not isinstance(identity, str) or not 0 < len(identity) <= 100 or identity in rows:
            _error("Canvas component IDs must be unique nonempty strings.")
        if not isinstance(component, dict) or len(component) != 1:
            _error("Each canvas component needs exactly one supported type.")
        kind, props = next(iter(component.items()))
        allowed = {"Text": {"text", "usageHint"}, "Column": {"children"}, "Row": {"children"}, "Card": {"child"}, "Button": {"child", "action"}, "Divider": set()}
        if kind not in allowed or not isinstance(props, dict) or set(props) - allowed[kind]:
            _error("Unsupported canvas component or property: " + str(kind))
        children = []
        if kind == "Text":
            text = props.get("text")
            if not isinstance(text, dict) or set(text) != {"literalString"} or not isinstance(text["literalString"], str):
                _error("Canvas text supports literalString only.")
            if props.get("usageHint", "body") not in {"h1", "h2", "h3", "h4", "h5", "body", "caption"}:
                _error("Unsupported canvas text style.")
        elif kind in {"Row", "Column"}:
            child_prop = props.get("children")
            if not isinstance(child_prop, dict) or set(child_prop) != {"explicitList"} or not isinstance(child_prop["explicitList"], list):
                _error("Canvas rows and columns require explicitList children.")
            children = child_prop["explicitList"]
        elif kind in {"Card", "Button"}:
            children = [props.get("child")]
            if kind == "Button":
                action = props.get("action")
                if not isinstance(action, dict) or set(action) != {"name"} or not isinstance(action["name"], str) or not 0 < len(action["name"]) <= 200:
                    _error("Canvas buttons require an action name only.")
        if len(children) > 100 or any(not isinstance(child, str) for child in children):
            _error("Canvas child references must be component IDs.")
        rows[identity], edges[identity] = item, children
    if not isinstance(surface.get("root"), str) or surface["root"] not in rows:
        _error("The canvas root must reference a component.")
    referenced = [child for children in edges.values() for child in children]
    if len(referenced) != len(set(referenced)):
        _error("Each canvas component can have only one parent.")
    visiting, depths = set(), {}
    def walk(identity):
        if identity not in rows:
            _error("A canvas child references a missing component.")
        if identity in visiting:
            _error("Canvas components must not form cycles or exceed 20 levels.")
        if identity in depths:
            return depths[identity]
        visiting.add(identity)
        depth = 1 + max((walk(child) for child in edges[identity]), default=0)
        if depth > 20:
            _error("Canvas components must not form cycles or exceed 20 levels.")
        visiting.remove(identity)
        depths[identity] = depth
        return depth
    for identity in rows:
        walk(identity)
    return copy.deepcopy(surface)


def validate_canvas_view_patch(patch):
    """Fail closed on non-finite numeric view controls and out-of-range zoom."""
    for key in ('reload', 'zoom', 'panX', 'panY'):
        if key in patch:
            value = patch[key]
            if type(value) not in {int, float} or not math.isfinite(value):
                _error(f'Canvas {key} must be a finite number.')
    if 'zoom' in patch and not 0.2 <= patch['zoom'] <= 64:
        _error('Canvas zoom must be between 0.2 and 64.')


def canvas_command(state, action, args, origin, *, file_root=None):
    initialize(state)
    if action == "canvas.close":
        state["canvas"]["open"] = False
        state.setdefault("view", {})["canvasFocused"] = False
        return
    if action in {"canvas.view", "canvas.report", "canvas.snapshot", "canvas.interact"}:
        canvas = state['canvas']
        if args['id'] != canvas.get('id'):
            if action in {'canvas.report', 'canvas.snapshot'}:
                return  # A replaced preview may finish while its report is in flight.
            _error('This canvas has been replaced. Read the current canvas first.')
        if action == 'canvas.view':
            canvas.setdefault('view', {}).update(copy.deepcopy(args['patch']))
            if 'source' in args['patch'] and canvas.get('kind') in {'html','babylon'}:
                canvas.pop('document', None)
                canvas.pop('interaction', None)
            if 'engine' in args['patch']:
                canvas.setdefault('renderReports', {})['preview'] = {'status':'pending','message':'Updating graph layout'}
        elif action == 'canvas.snapshot':
            if canvas.get('kind') not in {'html','babylon'}:
                _error('Only HTML previews report document controls.')
            canvas['document'] = copy.deepcopy(args['document'])
        elif action == 'canvas.interact':
            control = next((c for c in canvas.get('document', {}).get('controls', []) if c['id'] == args['controlId']), None)
            if not canvas.get('open') or not control or control.get('disabled'):
                _error('Read the current canvas document and choose an enabled control.')
            canvas['interaction'] = {**copy.deepcopy(args), 'requestId':uuid.uuid4().hex}
        else:
            reports = canvas.setdefault('renderReports', {})
            if len(reports) >= 100 and args['part'] not in reports:
                _error('Too many canvas render reports.')
            from .worker_diagnostics import redact_diagnostic
            reports[args['part']] = {
                'status': args['status'], 'message': redact_diagnostic(args.get('message', ''))[:2000],
                'at': time.time(),
                **{key: copy.deepcopy(args[key]) for key in ('parts', 'partsComplete', 'sourceLine') if key in args},
            }
        return
    if action == "canvas.event":
        canvas = state["canvas"]
        surface = canvas.get("surface", {})
        if not canvas.get("open") or args["surfaceId"] != surface.get("surfaceId"):
            _error("This canvas surface is no longer active.")
        item = next((row for row in surface.get("components", []) if row["id"] == args["componentId"]), {})
        expected = item.get("component", {}).get("Button", {}).get("action", {}).get("name")
        if expected != args["name"]:
            _error("The action does not belong to this canvas button.")
        if len(json.dumps(args.get("value"))) > 10000:
            _error("The canvas interaction is too large.")
        canvas.setdefault("events", []).append({**copy.deepcopy(args), "id": str(uuid.uuid4()), "origin": origin, "at": time.time()})
        canvas["events"] = canvas["events"][-100:]
        return
    kind = args["kind"]
    if kind not in KINDS:
        _error('Unsupported canvas format.')
    if kind == 'auto':
        if not args.get('path'):
            _error('Automatic format detection needs a workspace file path.')
        kind = EXTENSIONS.get(Path(args['path']).suffix.lower(), 'text')
    canvas = {"id": uuid.uuid4().hex, "view": {}, "renderReports": {},"open": True, "kind": kind, "title": args.get("title") or "Canvas", "events": [], "workspaceId": state["selectedWorkspaceId"], "sessionId":state.get("selectedSessionId")}
    if kind in {'settings', 'context-inspector', 'side-chat'}:
        label = {'settings': 'Settings', 'side-chat': 'Side chat'}.get(kind, 'Context inspector')
        if any(key in args for key in ('content', 'path', 'url', 'surface')):
            _error(f'{label} is a live app view; do not supply content or credentials.')
        if not state.get('selectedSessionId'):
            _error(f'Create or select a chat before opening {label} in Canvas.')
        canvas['title'] = label
    elif kind == "browser":
        url = args.get('url','').strip()
        try:
            parsed=urlsplit(url)
            if parsed.scheme not in {'http','https'} or not parsed.hostname or parsed.username or parsed.password or any(ord(c)<33 for c in url):
                raise ValueError()
            parsed.port
        except ValueError:
            _error('Enter an http:// or https:// address without embedded credentials.')
        canvas['url']=url
        canvas['title']=args.get('title') or parsed.hostname
    elif kind == "a2ui":
        if args.get("path") or args.get("content"):
            _error("Supply a surface for an A2UI canvas.")
        canvas["surface"] = validate_surface(args.get("surface"))
    elif args.get("path"):
        owner = next((s for s in state['sessions'] if s['id'] == state.get('selectedSessionId')), {})
        from .managed_chats import is_managed
        root = file_root or (owner.get('workspace') if is_managed(owner) else next((w["path"] for w in state["workspaces"] if w["id"] == state["selectedWorkspaceId"]), None))
        if not root:
            _error("Choose a workspace first.")
        root = Path(root).resolve()
        path = Path(args["path"]).expanduser()
        path = (path if path.is_absolute() else root / path).resolve()
        if not path.is_relative_to(root):
            _error("Canvas files must be inside the selected workspace.")
        if not path.is_file():
            _error("Choose an existing file to preview.")
        limit = MAX_PDF if kind == "pdf" else MAX_IMAGE if kind == "image" else MAX_HTML if kind in {"html","babylon","mcp-app"} else MAX_TEXT
        with path.open("rb") as file:
            data = file.read(limit + 1)
        if args.get('expectedSha256'):
            import hashlib
            if hashlib.sha256(data).hexdigest() != args['expectedSha256']:
                raise ReferencedFileChanged('The referenced file changed. This is not the reported artifact version.')
        if len(data) > limit:
            if kind == 'image' and path.suffix.lower() == '.gif':
                _error("For GIFs above the 5 MB image snapshot limit, use outputs.attachMedia "
                       "with a saved assistant messageId, workspace path and expectedSha256, then "
                       "canvas.openGif with the returned media identity. This preserves the original "
                       "GIF up to 64 MiB with playback controls and download.")
            _error(f"This file is too large to preview in the canvas ({limit // 1_000_000} MB limit for {kind}). For larger interactive pages, serve the file from a local web server and use its HTTPS address, or download/open it in your browser.")
        try:
            canvas["content"] = _pdf(data) if kind == "pdf" else _image(data) if kind == "image" else data.decode("utf-8")
        except UnicodeDecodeError:
            _error("This file is not UTF-8 text. Choose an image preview for images.")
        canvas["path"] = str(path)
        canvas["workspacePath"] = str(root)
        canvas["title"] = args.get("title") or path.name
    elif kind == "pdf":
        _error("Open a PDF from a workspace file path.")
    elif kind == "image":
        content = args.get("content", "")
        try:
            if not content.startswith("data:image/") or ";base64," not in content:
                raise ValueError()
            data = base64.b64decode(content.split(";base64,", 1)[1], validate=True)
        except (ValueError, TypeError):
            _error("Canvas images must be embedded image data or workspace files.")
        canvas["content"] = _image(data)
    else:
        content = args.get("content", "")
        if len(content.encode("utf-8")) > MAX_TEXT:
            _error("Canvas text must be 1 MB or smaller.")
        canvas["content"] = content
    if kind in {'mermaid', 'dot'} and len(canvas.get('content', '')) > 50_000:
        _error('Diagrams must be 50,000 characters or smaller.')
    if kind == 'mcp-app':
        if not canvas.get('content', '').strip():
            _error('Supply HTML content or a workspace HTML file path for an MCP App canvas.')
        data = args.get('data')
        if data is not None:
            if not isinstance(data, dict) or len(json.dumps(data).encode('utf-8')) > MAX_APP_DATA:
                _error('MCP App initial data must be a JSON object of 256 KB or smaller.')
        canvas['mcp'] = {
            'author': 'agent',
            'allowedTools': [],
            'toolArguments': copy.deepcopy(data or {}),
            'context': {},
        }
        canvas['_versionWrite'] = True
    from .canvas_versions import match_file
    match_file(state, canvas)
    canvas['_versionWrite'] = True
    state["canvas"] = canvas
