"""Capture selected Git content and bind its Python packages to release wheels.

This is a release-build input reader, not an updater. All repositories must
already be materialized at exact commits; no Git fetch or package build occurs.
"""
from __future__ import annotations

import fnmatch
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import tarfile
import tempfile
import tomllib
from urllib.parse import unquote

from packaging.requirements import Requirement
from packaging.utils import canonicalize_name


LEGACY_SOURCE_ROOT_PREFIX = "runtime/sources/"
LEGACY_SOURCE_IDENTITY_LENGTH = 24
COMPACT_SOURCE_ROOT_PREFIX = "runtime/"
COMPACT_SOURCE_IDENTITY_LENGTH = 8
# Two-step fleet rollout for Windows MAX_PATH compatibility (#3230):
# Existing installed hosts validate candidate manifests during
# `bootstrap-artifact-compatibility` and startup using their permanent on-disk
# `bootstrap/python` launcher (which auto-update does NOT replace). Any
# pre-0.145.31 `bootstrap/python` validates source roots with
# `re.fullmatch(r"runtime/sources/[a-f0-9]{24}", root)` and rejects compact
# `runtime/<8 hex>` roots with `ValueError: Duplicate or invalid runtime source identity`,
# even when the running application generation is 0.145.31+.
# - Step 1 (active): keep the dual-format reader in consumer_runtime.py and
#   host/components.py (accepting both `runtime/sources/<24 hex>` and
#   `runtime/<8 hex>`) while keeping DEFAULT_COMPACT_ROOTS = False so existing
#   installations upgrade cleanly without reinstalling their native launcher.
#   Every release build still enforces the compact 259/247 budget on pruned
#   sources right now.
# - Step 2 (blocked on bootstrap/python launcher migration): flip
#   DEFAULT_COMPACT_ROOTS = True only after existing installations' on-disk
#   `bootstrap/python` launchers have been upgraded to 0.145.31+.
DEFAULT_COMPACT_ROOTS = False
SOURCE_ROOT_PREFIX = (
    COMPACT_SOURCE_ROOT_PREFIX if DEFAULT_COMPACT_ROOTS else LEGACY_SOURCE_ROOT_PREFIX
)
SOURCE_IDENTITY_LENGTH = (
    COMPACT_SOURCE_IDENTITY_LENGTH if DEFAULT_COMPACT_ROOTS else LEGACY_SOURCE_IDENTITY_LENGTH
)
WINDOWS_FILE_MAX_PATH = 259    # longest file path Windows accepts with LongPathsEnabled=0
WINDOWS_FOLDER_MAX_PATH = 247  # longest folder path Windows creates with LongPathsEnabled=0
WINDOWS_UPDATE_PAYLOAD_RELATIVE = f"app\\updates\\a\\{'f' * 32}\\payload"
_MAX_ROOT_RE = re.compile(r"internal const int MaxRootLength=(\d+);")
_LEGACY_MEMBER_RE = re.compile(r"^runtime/sources/([a-f0-9]{8})[a-f0-9]{16}/(.*)$")

_NON_RUNTIME_TOP_DIRS = frozenset({
    "tests",
    "test",
    "test-fixtures",
    "evals",
    "evaluations",
    "benchmarks",
    "amplifier-benchmark",
    "conformance",
    ".github",
})
_NON_RUNTIME_AMPLIFIER_SUBDIRS = frozenset({
    "evaluations",
    "evals",
    "digital-twin-universe",
    "tests",
    "test",
    "verification",
})
_NON_RUNTIME_MODULE_SUBDIRS = frozenset({
    "tests",
    "test",
    "evals",
    "evaluations",
    "benchmarks",
})
_NON_RUNTIME_DOC_SUBDIRS = frozenset({
    "lanes",
    "patches",
})


def _read_windows_max_root() -> int:
    bootstrap = Path(__file__).resolve().parent / "windows_bootstrap_native.cs"
    match = _MAX_ROOT_RE.search(bootstrap.read_text(encoding="utf-8"))
    if match is None:
        raise RuntimeError("Could not read MaxRootLength from scripts/windows_bootstrap_native.cs")
    return int(match.group(1))


WINDOWS_MAX_ROOT = _read_windows_max_root()
WINDOWS_PAYLOAD_ROOT_MAX_LEN = WINDOWS_MAX_ROOT + 1 + len(WINDOWS_UPDATE_PAYLOAD_RELATIVE)


def _windows_utf16_len(value: str) -> int:
    """Measure a path string in UTF-16 code units (Win32 MAX_PATH units)."""
    return len(value.encode("utf-16-le", errors="surrogatepass")) // 2


_MANIFEST_FILENAMES = frozenset({"bundle.md", "bundle.yaml", "bundle.yml", "pyproject.toml"})
_MANIFEST_TOP_DIRS = frozenset({"behaviors", "profiles", "agents", "modes", "context", "skills"})
_MANIFEST_AMPLIFIER_SUBDIRS = frozenset({"behaviors", "profiles", "agents", "modes", "context", "skills"})
_MANIFEST_EXTENSIONS = frozenset({".yaml", ".yml", ".md"})
_SKIP_YAML_KEYS = frozenset({
    "name", "version", "display_name", "description", "summary", "title",
    "author", "authors", "license", "namespace_root", "module", "type",
    "kind", "id", "model", "model_role", "provider", "default_action",
    "shortcut", "tags", "keywords", "status", "category", "visibility",
    "permission", "permissions", "policy",
})
_PROSE_YAML_KEYS = frozenset({
    "description", "display_name", "summary", "title", "instructions",
    "instruction", "system_prompt", "prompt", "body", "notes", "comment",
})
_YAML_KEY_RE = re.compile(r"^([A-Za-z0-9_.-]+)\s*:(?:\s+(.*))?$")
_BLOCK_SCALAR_RE = re.compile(r"^[|>][+-]?\d*$")
_NAMESPACE_REF_RE = re.compile(r"^([A-Za-z0-9][A-Za-z0-9_-]*):(.+)$")
_FENCED_CODE_RE = re.compile(r"(?:^|\n)```[^\n]*\n.*?(?:^|\n)```", re.DOTALL | re.MULTILINE)
_INLINE_CODE_RE = re.compile(r"(?<!`)`(?!`)[^`]+(?<!`)`(?!`)")
_MENTION_RE = re.compile(r"@(?![a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,})([a-zA-Z0-9_:./~-]+)")


def is_non_runtime_source_path(relative_path: str) -> bool:
    """Return True for non-runtime test/eval/conformance/CI paths pruned from packaged sources.

    Scoped to explicit non-runtime structural directories so live bundle, behavior,
    agent, skill, context, and Python module package files are never excluded.
    Callers that collect packaged sources must pair this with
    ``find_protected_runtime_paths`` so any runtime asset referenced by a live
    bundle, behavior, profile, agent, or ``pyproject.toml`` is never pruned.
    """
    parts = relative_path.split("/")
    if len(parts) < 2:
        return False
    low = [part.lower() for part in parts]
    if "__pycache__" in low[:-1]:
        return True
    if low[0] in _NON_RUNTIME_TOP_DIRS:
        return True
    if low[0] == ".amplifier" and len(low) >= 3 and low[1] in _NON_RUNTIME_AMPLIFIER_SUBDIRS:
        return True
    if low[0] == "modules" and len(low) >= 4 and low[2] in _NON_RUNTIME_MODULE_SUBDIRS:
        return True
    if low[0] == "docs" and len(low) >= 3 and low[1] in _NON_RUNTIME_DOC_SUBDIRS:
        return True
    return False


def is_pruned_source_path(relative_path: str, protected_paths: set[str] | frozenset[str] = frozenset()) -> bool:
    """Return True when a tracked file should be pruned from a packaged runtime source."""
    if relative_path in protected_paths:
        return False
    return is_non_runtime_source_path(relative_path)


def _is_pycache_path(relative_path: str) -> bool:
    parts = relative_path.split("/")
    return len(parts) >= 2 and "__pycache__" in (part.lower() for part in parts[:-1])


def _is_manifest_candidate(relative_path: str) -> bool:
    parts = relative_path.split("/")
    low_name = parts[-1].lower()
    if low_name in _MANIFEST_FILENAMES:
        return True
    if Path(low_name).suffix not in _MANIFEST_EXTENSIONS:
        return False
    low_top = parts[0].lower()
    if low_top in _MANIFEST_TOP_DIRS:
        return True
    if low_top == ".amplifier" and len(parts) >= 3 and parts[1].lower() in _MANIFEST_AMPLIFIER_SUBDIRS:
        return True
    return False


def _is_scannable_manifest(relative_path: str) -> bool:
    low_name = relative_path.rsplit("/", 1)[-1].lower()
    return low_name == "pyproject.toml" or Path(low_name).suffix in _MANIFEST_EXTENSIONS


def _split_markdown_frontmatter(text: str) -> tuple[str | None, str]:
    if text.startswith("\ufeff"):
        text = text[1:]
    lines = text.splitlines(keepends=True)
    if not lines or lines[0].strip() != "---":
        return None, text
    for idx in range(1, len(lines)):
        if lines[idx].strip() in {"---", "..."}:
            return "".join(lines[1:idx]), "".join(lines[idx + 1:])
    return None, text


def _extract_markdown_mentions(text: str) -> list[str]:
    cleaned = _FENCED_CODE_RE.sub("\n", text)
    cleaned = _INLINE_CODE_RE.sub("", cleaned)
    return [f"@{match}" for match in _MENTION_RE.findall(cleaned)]


def _consume_quoted_or_step(
    text: str,
    idx: int,
    *,
    in_single: bool,
    in_double: bool,
    at_token_start: bool,
) -> tuple[int, bool, bool, bool, bool]:
    """Advance past quoted YAML text; returns (next_idx, in_single, in_double, at_token_start, is_unquoted)."""
    ch = text[idx]
    if in_double:
        if ch == "\\" and idx + 1 < len(text):
            return idx + 2, False, True, False, False
        if ch == '"':
            return idx + 1, False, False, False, False
        return idx + 1, False, True, False, False
    if in_single:
        if ch == "'":
            if idx + 1 < len(text) and text[idx + 1] == "'":
                return idx + 2, True, False, False, False
            return idx + 1, False, False, False, False
        return idx + 1, True, False, False, False
    if at_token_start and ch == "'":
        return idx + 1, True, False, False, False
    if at_token_start and ch == '"':
        return idx + 1, False, True, False, False
    return idx + 1, False, False, at_token_start, True


def _strip_yaml_comment(line: str) -> str:
    in_single = False
    in_double = False
    at_token_start = True
    idx = 0
    while idx < len(line):
        next_idx, in_single, in_double, at_token_start, unquoted = _consume_quoted_or_step(
            line, idx, in_single=in_single, in_double=in_double, at_token_start=at_token_start
        )
        if unquoted:
            ch = line[idx]
            if ch == "#" and (idx == 0 or line[idx - 1].isspace()):
                return line[:idx]
            if ch in "[{,:" or (ch == "-" and at_token_start and (idx + 1 == len(line) or line[idx + 1].isspace())):
                at_token_start = True
            elif not ch.isspace():
                at_token_start = False
        idx = next_idx
    return line


def _unquote_yaml_scalar(token: str) -> str:
    token = token.strip()
    if len(token) >= 2 and token[0] == token[-1] and token[0] in {"'", '"'}:
        return token[1:-1]
    return token


def _split_flow_top_level(inner: str) -> list[str]:
    items: list[str] = []
    start = 0
    depth = 0
    in_single = False
    in_double = False
    at_token_start = True
    idx = 0
    while idx < len(inner):
        next_idx, in_single, in_double, at_token_start, unquoted = _consume_quoted_or_step(
            inner, idx, in_single=in_single, in_double=in_double, at_token_start=at_token_start
        )
        if unquoted:
            ch = inner[idx]
            if ch in "[{":
                depth += 1
                at_token_start = True
            elif ch in "]}":
                depth = max(0, depth - 1)
                at_token_start = False
            elif ch == "," and depth == 0:
                items.append(inner[start:idx].strip())
                start = idx + 1
                at_token_start = True
            elif ch in ",:":
                at_token_start = True
            elif not ch.isspace():
                at_token_start = False
        idx = next_idx
    tail = inner[start:].strip()
    if tail:
        items.append(tail)
    return items


def _split_flow_key_value(entry: str) -> tuple[str, str] | None:
    depth = 0
    in_single = False
    in_double = False
    at_token_start = True
    idx = 0
    while idx < len(entry):
        next_idx, in_single, in_double, at_token_start, unquoted = _consume_quoted_or_step(
            entry, idx, in_single=in_single, in_double=in_double, at_token_start=at_token_start
        )
        if unquoted:
            ch = entry[idx]
            if ch in "[{":
                depth += 1
                at_token_start = True
            elif ch in "]}":
                depth = max(0, depth - 1)
                at_token_start = False
            elif ch == ":" and depth == 0 and (idx + 1 == len(entry) or entry[idx + 1].isspace()):
                return _unquote_yaml_scalar(entry[:idx]).lower(), entry[idx + 1:].strip()
            elif ch in ",:":
                at_token_start = True
            elif not ch.isspace():
                at_token_start = False
        idx = next_idx
    return None


def _extract_yaml_value(
    value: str,
    *,
    key: str,
    parent_key: str,
    bundle_names: set[str],
    namespace_roots: list[str],
    refs: list[str],
    allow_unclosed: bool = False,
) -> None:
    value = value.strip()
    if not value:
        return
    if value.startswith("{") and (value.endswith("}") or allow_unclosed):
        inner = value[1:-1] if value.endswith("}") else value[1:]
        for item in _split_flow_top_level(inner):
            pair = _split_flow_key_value(item)
            if pair is None:
                continue
            child_key, child_val = pair
            _extract_yaml_value(
                child_val,
                key=child_key,
                parent_key=key,
                bundle_names=bundle_names,
                namespace_roots=namespace_roots,
                refs=refs,
                allow_unclosed=allow_unclosed,
            )
        return
    if value.startswith("[") and (value.endswith("]") or allow_unclosed):
        inner = value[1:-1] if value.endswith("]") else value[1:]
        for item in _split_flow_top_level(inner):
            _extract_yaml_value(
                item,
                key=key,
                parent_key=parent_key,
                bundle_names=bundle_names,
                namespace_roots=namespace_roots,
                refs=refs,
                allow_unclosed=allow_unclosed,
            )
        return
    scalar = _unquote_yaml_scalar(value)
    if not scalar:
        return
    if parent_key == "bundle" and key == "name":
        bundle_names.add(scalar)
        return
    if parent_key == "bundle" and key == "namespace_root":
        namespace_roots.append(scalar)
        return
    if key in _PROSE_YAML_KEYS:
        refs.extend(_extract_markdown_mentions(scalar))
        return
    if key in _SKIP_YAML_KEYS:
        return
    refs.append(scalar)


def _consume_flow_line(
    line: str,
    *,
    depth: int,
    in_single: bool,
    in_double: bool,
    at_token_start: bool = True,
) -> tuple[str, int, bool, bool, bool]:
    """Strip inline YAML comments outside quotes and update flow bracket depth."""
    end = len(line)
    idx = 0
    while idx < len(line):
        next_idx, in_single, in_double, at_token_start, unquoted = _consume_quoted_or_step(
            line, idx, in_single=in_single, in_double=in_double, at_token_start=at_token_start
        )
        if unquoted:
            ch = line[idx]
            if ch == "#" and (idx == 0 or line[idx - 1].isspace()):
                end = idx
                break
            if ch in "[{":
                depth += 1
                at_token_start = True
            elif ch in "]}":
                depth = max(0, depth - 1)
                at_token_start = False
            elif ch in ",:":
                at_token_start = True
            elif not ch.isspace():
                at_token_start = False
        idx = next_idx
    return line[:end].strip(), depth, in_single, in_double, at_token_start


def _scan_yaml_manifest(
    text: str,
    *,
    _allow_eof_rescan: bool = True,
) -> tuple[set[str], str | None, list[str]]:
    """Pure-stdlib YAML scanner extracting bundle namespaces and candidate asset references."""
    bundle_names: set[str] = set()
    namespace_roots: list[str] = []
    refs: list[str] = []
    key_stack: list[tuple[int, str]] = []
    block_indent: int | None = None
    flow_parts: list[str] = []
    flow_continuation_lines: list[str] = []
    flow_depth = 0
    flow_in_single = False
    flow_in_double = False
    flow_at_token_start = True
    flow_key = ""
    flow_parent_key = ""

    def _handle_value(value: str, *, key: str, parent_key: str) -> None:
        nonlocal flow_parts, flow_continuation_lines, flow_depth
        nonlocal flow_in_single, flow_in_double, flow_at_token_start
        nonlocal flow_key, flow_parent_key
        if value.startswith(("[", "{")):
            part, depth, in_single, in_double, at_token_start = _consume_flow_line(
                value, depth=0, in_single=False, in_double=False, at_token_start=True
            )
            if depth > 0:
                flow_parts = [part] if part else []
                flow_continuation_lines = []
                flow_depth = depth
                flow_in_single = in_single
                flow_in_double = in_double
                flow_at_token_start = at_token_start
                flow_key = key
                flow_parent_key = parent_key
                return
            value = part
        _extract_yaml_value(
            value,
            key=key,
            parent_key=parent_key,
            bundle_names=bundle_names,
            namespace_roots=namespace_roots,
            refs=refs,
        )

    for raw_line in text.splitlines():
        if flow_depth > 0:
            flow_continuation_lines.append(raw_line)
            part, flow_depth, flow_in_single, flow_in_double, flow_at_token_start = _consume_flow_line(
                raw_line,
                depth=flow_depth,
                in_single=flow_in_single,
                in_double=flow_in_double,
                at_token_start=flow_at_token_start,
            )
            if part:
                flow_parts.append(part)
            if flow_depth == 0:
                _extract_yaml_value(
                    " ".join(flow_parts),
                    key=flow_key,
                    parent_key=flow_parent_key,
                    bundle_names=bundle_names,
                    namespace_roots=namespace_roots,
                    refs=refs,
                )
                flow_parts = []
                flow_continuation_lines = []
                flow_at_token_start = True
                flow_key = ""
                flow_parent_key = ""
            continue

        if block_indent is not None:
            if not raw_line.strip():
                continue
            line_indent = len(raw_line) - len(raw_line.lstrip(" "))
            if line_indent > block_indent:
                refs.extend(_extract_markdown_mentions(raw_line))
                continue
            block_indent = None

        cleaned = _strip_yaml_comment(raw_line).rstrip()
        if not cleaned.strip():
            continue
        stripped = cleaned.lstrip(" ")
        if stripped in {"---", "..."}:
            continue
        indent = len(cleaned) - len(stripped)

        if stripped == "-" or stripped.startswith("- "):
            while key_stack and key_stack[-1][0] > indent:
                key_stack.pop()
            parent_key = key_stack[-1][1] if key_stack else ""
            item = stripped[1:].lstrip(" ")
            if not item:
                continue
            match = _YAML_KEY_RE.match(item)
            if match is not None and not item.startswith(("{", "[", '"', "'")):
                item_key = match.group(1).lower()
                item_val = (match.group(2) or "").strip()
                item_indent = indent + (len(stripped) - len(item))
                key_stack.append((item_indent, item_key))
                if item_val and _BLOCK_SCALAR_RE.match(item_val):
                    block_indent = item_indent
                elif item_val:
                    _handle_value(
                        item_val,
                        key=item_key,
                        parent_key=parent_key,
                    )
            else:
                _handle_value(
                    item,
                    key=parent_key,
                    parent_key=key_stack[-2][1] if len(key_stack) >= 2 else "",
                )
            continue

        if stripped.startswith(("[", "{")):
            while key_stack and key_stack[-1][0] > indent:
                key_stack.pop()
            _handle_value(
                stripped,
                key=key_stack[-1][1] if key_stack else "",
                parent_key=key_stack[-2][1] if len(key_stack) >= 2 else "",
            )
            continue

        while key_stack and key_stack[-1][0] >= indent:
            key_stack.pop()
        match = _YAML_KEY_RE.match(stripped)
        if match is None:
            refs.extend(_extract_markdown_mentions(stripped))
            continue
        key = match.group(1).lower()
        val = (match.group(2) or "").strip()
        parent_key = key_stack[-1][1] if key_stack else ""
        key_stack.append((indent, key))
        if not val:
            continue
        if _BLOCK_SCALAR_RE.match(val):
            block_indent = indent
            continue
        _handle_value(
            val,
            key=key,
            parent_key=parent_key,
        )

    if flow_depth > 0 and flow_parts:
        _extract_yaml_value(
            " ".join(flow_parts),
            key=flow_key,
            parent_key=flow_parent_key,
            bundle_names=bundle_names,
            namespace_roots=namespace_roots,
            refs=refs,
            allow_unclosed=True,
        )
        if _allow_eof_rescan and flow_continuation_lines:
            tail_names, tail_ns_root, tail_refs = _scan_yaml_manifest(
                "\n".join(flow_continuation_lines),
                _allow_eof_rescan=False,
            )
            bundle_names.update(tail_names)
            if tail_ns_root is not None:
                namespace_roots.append(tail_ns_root)
            refs.extend(tail_refs)

    return bundle_names, (namespace_roots[0] if namespace_roots else None), refs


def _scan_pyproject_toml(text: str) -> list[str]:
    """Extract declared package/data relative paths from pyproject.toml."""
    try:
        data = tomllib.loads(text)
    except tomllib.TOMLDecodeError:
        return []
    refs: list[str] = []
    tool = data.get("tool")
    if not isinstance(tool, dict):
        return refs

    hatch_build = tool.get("hatch", {}).get("build", {}) if isinstance(tool.get("hatch"), dict) else {}
    if isinstance(hatch_build, dict):
        sections = [hatch_build]
        targets = hatch_build.get("targets")
        if isinstance(targets, dict):
            for target_name in ("wheel", "sdist"):
                if isinstance(targets.get(target_name), dict):
                    sections.append(targets[target_name])
        for section in sections:
            for list_key in ("packages", "only-include", "include", "artifacts"):
                entries = section.get(list_key)
                if isinstance(entries, list):
                    refs.extend(e.lstrip("/") for e in entries if isinstance(e, str) and e.strip())
            for map_key in ("force-include", "shared-data"):
                mapping = section.get(map_key)
                if isinstance(mapping, dict):
                    refs.extend(k.lstrip("/") for k in mapping if isinstance(k, str) and k.strip())

    setuptools_cfg = tool.get("setuptools")
    if isinstance(setuptools_cfg, dict):
        packages = setuptools_cfg.get("packages")
        if isinstance(packages, list):
            refs.extend(p.replace(".", "/") for p in packages if isinstance(p, str) and p.strip())
        elif isinstance(packages, dict):
            find_cfg = packages.get("find")
            if isinstance(find_cfg, dict) and isinstance(find_cfg.get("where"), list):
                refs.extend(w for w in find_cfg["where"] if isinstance(w, str) and w.strip() not in {"", "."})
        pkg_dir = setuptools_cfg.get("package-dir")
        if isinstance(pkg_dir, dict):
            refs.extend(v for v in pkg_dir.values() if isinstance(v, str) and v.strip() not in {"", "."})
        py_modules = setuptools_cfg.get("py-modules")
        if isinstance(py_modules, list):
            refs.extend(f"{m}.py" for m in py_modules if isinstance(m, str) and m.strip())

    flit_mod = tool.get("flit", {}).get("module") if isinstance(tool.get("flit"), dict) else None
    if isinstance(flit_mod, dict) and isinstance(flit_mod.get("name"), str) and flit_mod["name"].strip():
        refs.append(flit_mod["name"].strip().replace(".", "/"))

    uv_ws = tool.get("uv", {}).get("workspace") if isinstance(tool.get("uv"), dict) else None
    if isinstance(uv_ws, dict) and isinstance(uv_ws.get("members"), list):
        refs.extend(m for m in uv_ws["members"] if isinstance(m, str) and m.strip())

    return refs


def _normalize_repo_rel(base_dir: str, rel_path: str) -> str | None:
    rel_path = rel_path.strip().replace("\\", "/")
    if not rel_path or rel_path.startswith(("/", "~")) or re.match(r"^[A-Za-z]:", rel_path):
        return None
    combined = f"{base_dir}/{rel_path}" if base_dir else rel_path
    parts: list[str] = []
    for seg in combined.split("/"):
        if seg in {"", "."}:
            continue
        if seg == "..":
            if not parts:
                return None
            parts.pop()
        else:
            parts.append(seg)
    return "/".join(parts) if parts else None


def _build_tracked_dirs(tracked_files: set[str]) -> set[str]:
    dirs: set[str] = set()
    for rel in tracked_files:
        parts = rel.split("/")
        for idx in range(1, len(parts)):
            dirs.add("/".join(parts[:idx]))
    return dirs


def _expand_protected_target(
    normalized: str,
    tracked_files: set[str],
    tracked_dirs: set[str],
    protected: set[str],
) -> bool:
    if normalized in tracked_files:
        if not _is_pycache_path(normalized):
            protected.add(normalized)
        return True
    if normalized in tracked_dirs:
        prefix = normalized + "/"
        for path in tracked_files:
            if path.startswith(prefix) and not _is_pycache_path(path):
                protected.add(path)
        return True
    for ext in (".md", ".yaml", ".yml"):
        candidate = normalized + ext
        if candidate in tracked_files:
            if not _is_pycache_path(candidate):
                protected.add(candidate)
            return True
    if any(ch in normalized for ch in "*?["):
        first_seg = normalized.split("/", 1)[0]
        if not any(ch in first_seg for ch in "*?["):
            matched = False
            for path in tracked_files:
                if fnmatch.fnmatchcase(path, normalized) and not _is_pycache_path(path):
                    protected.add(path)
                    matched = True
            return matched
    return False


def _resolve_candidate_ref(
    raw_ref: str,
    *,
    manifest_dir: str,
    namespace_root_dir: str,
    own_namespaces: set[str],
    repo_url_norm: str,
    tracked_files: set[str],
    tracked_dirs: set[str],
    protected: set[str],
) -> None:
    ref = raw_ref.strip()
    if not ref:
        return
    if ref.startswith("git+https://"):
        base_part, _, fragment = ref.partition("#")
        if not fragment.startswith("subdirectory=") or "&" in fragment:
            return
        ref_repo = base_part[4:].rsplit("@", 1)[0].removesuffix(".git")
        if repo_url_norm and ref_repo == repo_url_norm:
            sub = unquote(fragment[len("subdirectory="):])
            norm = _normalize_repo_rel("", sub)
            if norm is not None:
                _expand_protected_target(norm, tracked_files, tracked_dirs, protected)
        return
    if "://" in ref:
        return

    body = ref[1:] if ref.startswith("@") else ref
    ns_match = _NAMESPACE_REF_RE.fullmatch(body)
    candidates: list[str] = []
    if ns_match is not None:
        ns, rest = ns_match.group(1), ns_match.group(2)
        if ns not in own_namespaces:
            return
        for base_dir in (namespace_root_dir, manifest_dir, ""):
            norm = _normalize_repo_rel(base_dir, rest)
            if norm is not None and norm not in candidates:
                candidates.append(norm)
    else:
        for base_dir in (manifest_dir, namespace_root_dir, ""):
            norm = _normalize_repo_rel(base_dir, body)
            if norm is not None and norm not in candidates:
                candidates.append(norm)

    for norm in candidates:
        if _expand_protected_target(norm, tracked_files, tracked_dirs, protected):
            return


def find_protected_runtime_paths(
    tracked_files: set[str],
    read_blobs,
    *,
    declared_package_paths: set[str] | frozenset[str] = frozenset(),
    repository_url: str = "",
) -> set[str]:
    """Identify tracked files referenced by live manifests or package roots so they are never pruned.

    Scans live ``bundle.md`` / ``bundle.yaml`` / ``behaviors/*`` / ``profiles/*`` /
    ``agents/*`` / ``modes/*`` / ``context/*`` / ``skills/*`` / ``pyproject.toml``
    files and declared ``package_paths`` (following transitive references into
    otherwise-excluded directories) and returns the exact set of tracked file paths
    that must be preserved.
    """
    tracked_dirs = _build_tracked_dirs(tracked_files)
    repo_url_norm = repository_url.removesuffix(".git")
    protected: set[str] = set()

    # Protect any explicitly selected package root that lives inside an
    # otherwise-excluded directory (e.g., `evals/my-pkg`), while still allowing
    # nested unreferenced test directories directly beneath that package root to
    # be pruned unless referenced by its own pyproject.toml or a bundle manifest.
    for pkg_path in declared_package_paths:
        if pkg_path == ".":
            continue
        pkg_pyproject = f"{pkg_path}/pyproject.toml"
        if pkg_pyproject in tracked_files:
            protected.add(pkg_pyproject)
        if is_non_runtime_source_path(pkg_pyproject):
            prefix = pkg_path + "/"
            for rel in tracked_files:
                if not rel.startswith(prefix) or _is_pycache_path(rel):
                    continue
                sub_parts = rel[len(prefix):].split("/")
                if len(sub_parts) >= 2 and sub_parts[0].lower() in _NON_RUNTIME_MODULE_SUBDIRS:
                    continue
                protected.add(rel)

    pending: set[str] = {
        rel for rel in tracked_files
        if _is_manifest_candidate(rel) and not is_pruned_source_path(rel, protected)
    }
    for pkg_path in declared_package_paths:
        pkg_pyproject = "pyproject.toml" if pkg_path == "." else f"{pkg_path}/pyproject.toml"
        if pkg_pyproject in tracked_files:
            pending.add(pkg_pyproject)

    scanned: set[str] = set()
    own_namespaces: set[str] = set()
    parsed_manifests: list[tuple[str, str, list[str]]] = []

    while pending:
        batch = sorted(pending - scanned)
        if not batch:
            break
        scanned.update(batch)
        pending.clear()
        blobs = read_blobs(batch)
        for rel in batch:
            raw = blobs.get(rel)
            if raw is None:
                continue
            try:
                text = raw.decode("utf-8")
            except UnicodeDecodeError:
                continue
            manifest_dir = rel.rsplit("/", 1)[0] if "/" in rel else ""
            low_name = rel.rsplit("/", 1)[-1].lower()
            if low_name == "pyproject.toml":
                refs = _scan_pyproject_toml(text)
                parsed_manifests.append((manifest_dir, manifest_dir, refs))
                continue
            ext = Path(low_name).suffix
            if ext in {".yaml", ".yml"}:
                names, ns_root_raw, refs = _scan_yaml_manifest(text)
            elif ext == ".md":
                frontmatter, body = _split_markdown_frontmatter(text)
                if frontmatter is not None:
                    names, ns_root_raw, refs = _scan_yaml_manifest(frontmatter)
                else:
                    names, ns_root_raw, refs = set(), None, []
                refs.extend(_extract_markdown_mentions(body))
            else:
                continue
            own_namespaces.update(names)
            ns_root_dir = ""
            if ns_root_raw is not None:
                resolved_ns_root = _normalize_repo_rel(manifest_dir, ns_root_raw)
                ns_root_dir = resolved_ns_root if resolved_ns_root is not None else ""
            parsed_manifests.append((manifest_dir, ns_root_dir, refs))

        before_protected = set(protected)
        for manifest_dir, ns_root_dir, refs in parsed_manifests:
            for raw_ref in refs:
                _resolve_candidate_ref(
                    raw_ref,
                    manifest_dir=manifest_dir,
                    namespace_root_dir=ns_root_dir,
                    own_namespaces=own_namespaces,
                    repo_url_norm=repo_url_norm,
                    tracked_files=tracked_files,
                    tracked_dirs=tracked_dirs,
                    protected=protected,
                )
        newly_protected = protected - before_protected
        for rel in newly_protected:
            if rel not in scanned and _is_scannable_manifest(rel):
                pending.add(rel)

    return protected


def _read_git_blobs(command: list[str], env: dict[str, str], path_to_oid: dict[str, str]) -> dict[str, bytes]:
    """Read committed git blob contents for selected paths via one git cat-file --batch call."""
    if not path_to_oid:
        return {}
    unique_oids = list(dict.fromkeys(path_to_oid.values()))
    stdin_payload = ("\n".join(unique_oids) + "\n").encode("ascii")
    raw = subprocess.check_output(
        [*command, "cat-file", "--batch"],
        input=stdin_payload,
        env=env,
        stderr=subprocess.DEVNULL,
        timeout=60,
    )
    by_oid: dict[str, bytes] = {}
    cursor = 0
    total = len(raw)
    for expected_oid in unique_oids:
        nl = raw.find(b"\n", cursor)
        if nl < 0:
            raise ValueError("Unexpected EOF reading git cat-file --batch header")
        header = raw[cursor:nl].decode("ascii")
        parts = header.split()
        if len(parts) != 3 or parts[1] != "blob":
            raise ValueError(f"Unable to read committed git blob {expected_oid}: {header}")
        size = int(parts[2])
        start = nl + 1
        end = start + size
        if end > total:
            raise ValueError("Unexpected EOF reading git cat-file --batch body")
        by_oid[expected_oid] = raw[start:end]
        cursor = end + 1
    return {path: by_oid[oid] for path, oid in path_to_oid.items()}


def windows_packaged_path_lengths(member_relative: str) -> tuple[int, int]:
    """Return (file_len, parent_folder_len) under the worst-case Windows update payload root."""
    parent_relative = member_relative.rsplit("/", 1)[0] if "/" in member_relative else ""
    file_len = WINDOWS_PAYLOAD_ROOT_MAX_LEN + 1 + _windows_utf16_len(member_relative)
    folder_len = (
        WINDOWS_PAYLOAD_ROOT_MAX_LEN + 1 + _windows_utf16_len(parent_relative)
        if parent_relative
        else WINDOWS_PAYLOAD_ROOT_MAX_LEN
    )
    return file_len, folder_len


def _source_identity_hash(base: str, revision: str, *, length: int = COMPACT_SOURCE_IDENTITY_LENGTH) -> str:
    return hashlib.sha256((base + "\n" + revision).encode()).hexdigest()[:length]


def _source_root_relative(base: str, revision: str, *, compact: bool) -> str:
    if compact:
        return COMPACT_SOURCE_ROOT_PREFIX + _source_identity_hash(
            base, revision, length=COMPACT_SOURCE_IDENTITY_LENGTH
        )
    return LEGACY_SOURCE_ROOT_PREFIX + _source_identity_hash(
        base, revision, length=LEGACY_SOURCE_IDENTITY_LENGTH
    )


def _to_compact_member(member_relative: str) -> str:
    match = _LEGACY_MEMBER_RE.match(member_relative)
    if match is None:
        return member_relative
    return f"{COMPACT_SOURCE_ROOT_PREFIX}{match.group(1)}/{match.group(2)}"


def find_windows_path_budget_violations(member_relatives: list[str]) -> list[tuple[int, int, int, str]]:
    """Return sorted (excess, file_len, folder_len, member_relative) for paths over Windows MAX_PATH."""
    violations: list[tuple[int, int, int, str]] = []
    for member_relative in member_relatives:
        file_len, folder_len = windows_packaged_path_lengths(member_relative)
        if file_len > WINDOWS_FILE_MAX_PATH or folder_len > WINDOWS_FOLDER_MAX_PATH:
            violations.append((
                max(file_len - WINDOWS_FILE_MAX_PATH, folder_len - WINDOWS_FOLDER_MAX_PATH),
                file_len,
                folder_len,
                member_relative,
            ))
    violations.sort(reverse=True)
    return violations


def _format_budget_violations(violations: list[tuple[int, int, int, str]]) -> list[str]:
    return [
        f"{rel} (file={file_len}/{WINDOWS_FILE_MAX_PATH}, folder={folder_len}/{WINDOWS_FOLDER_MAX_PATH})"
        for _, file_len, folder_len, rel in violations
    ]


def check_windows_path_budget(
    member_relatives: list[str],
    *,
    compact_roots: bool = True,
) -> list[str]:
    """Verify packaged runtime paths against the Windows MAX_PATH budget.

    - ``compact_roots=True`` (strict): fails loudly if any packaged file exceeds
      259 chars or its parent folder exceeds 247 chars at worst-case ``MaxRootLength``.
    - ``compact_roots=False`` (Step-1 fleet-upgrade compatibility mode emitting
      ``runtime/sources/<24 hex>``): still fails loudly if any pruned file would
      exceed 259/247 under the compact ``runtime/<8 hex>`` layout, and returns a
      formatted list of any paths exceeding 259/247 solely due to the temporary
      +24-char legacy prefix.
    """
    if compact_roots:
        violations = find_windows_path_budget_violations(member_relatives)
        if violations:
            formatted = _format_budget_violations(violations[:5])
            suffix = f" (+{len(violations) - 5} more)" if len(violations) > 5 else ""
            raise ValueError(
                f"Packaged runtime source exceeds Windows MAX_PATH budget "
                f"(worst-case payload root={WINDOWS_PAYLOAD_ROOT_MAX_LEN} at MaxRootLength={WINDOWS_MAX_ROOT}): "
                f"{'; '.join(formatted)}{suffix}"
            )
        return []

    compact_members = [_to_compact_member(rel) for rel in member_relatives]
    compact_violations = find_windows_path_budget_violations(compact_members)
    if compact_violations:
        formatted = _format_budget_violations(compact_violations[:5])
        suffix = f" (+{len(compact_violations) - 5} more)" if len(compact_violations) > 5 else ""
        raise ValueError(
            f"Packaged runtime source exceeds compact Windows MAX_PATH budget "
            f"(worst-case payload root={WINDOWS_PAYLOAD_ROOT_MAX_LEN} at MaxRootLength={WINDOWS_MAX_ROOT}): "
            f"{'; '.join(formatted)}{suffix}"
        )
    return _format_budget_violations(find_windows_path_budget_violations(member_relatives))


def capture_sources(
    selection: Path,
    payload: Path,
    wheels: dict,
    bindings: dict,
    *,
    compact_roots: bool = DEFAULT_COMPACT_ROOTS,
) -> tuple[dict, list[Requirement]]:
    from amplifier_web.consumer_runtime import source_identity
    from amplifier_web.consumer_bundles import _object, _path

    selection = selection.absolute()
    document = json.loads(selection.read_bytes(), object_pairs_hook=_object)
    if (not isinstance(document, dict) or set(document) != {"schema_version", "profiles", "sources"}
            or document["schema_version"] != 1 or not isinstance(document["profiles"], list)
            or not document["profiles"] or len(set(document["profiles"])) != len(document["profiles"])
            or any(not isinstance(p, str) or not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,127}", p)
                   for p in document["profiles"])
            or not isinstance(document["sources"], list) or not document["sources"]
            or len(document["sources"]) > 1024):
        raise ValueError("Invalid runtime source build selection")
    records, requirements, identities, used_roots, used_compact_roots = [], [], set(), set(), set()
    for row in document["sources"]:
        if not isinstance(row, dict) or set(row) != {"uri", "revision", "checkout", "packages"}:
            raise ValueError("Runtime source selection needs exact checkout and package inputs")
        if not isinstance(row["packages"], list):
            raise ValueError("Explicit source package selections are required")
        declared_package_paths: set[str] = set()
        for package in row["packages"]:
            if not isinstance(package, dict) or set(package) != {"path", "extras"}:
                raise ValueError("Source packages need a relative path and explicit extras")
            pkg_path = package["path"]
            if pkg_path != ".":
                _path(pkg_path)
            if pkg_path in declared_package_paths or not isinstance(package["extras"], list):
                raise ValueError("Duplicate or invalid source package selection")
            declared_package_paths.add(pkg_path)
        base, suffix = source_identity(row["uri"])
        revision = row["revision"]
        if (suffix or base in identities or not isinstance(revision, str)
                or not re.fullmatch(r"[a-f0-9]{40}", revision)):
            raise ValueError("Runtime source selection needs unique repository/ref identities")
        authored = base.rsplit("@", 1)[1] if "@" in base else ""
        if re.fullmatch(r"[a-f0-9]{40}", authored) and authored != revision:
            raise ValueError("Runtime source changes the authored commit")
        identities.add(base)
        checkout = Path(row["checkout"])
        if not checkout.is_absolute():
            checkout = selection.parent / checkout
        if checkout.is_symlink() or not checkout.is_dir():
            raise ValueError("Runtime source requires an existing ordinary checkout")
        checkout = checkout.resolve()
        # Keep external Git configuration from rewriting repository identity.
        env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull,
                   GIT_TERMINAL_PROMPT="0", GIT_OPTIONAL_LOCKS="0")
        command = ["git", "--no-optional-locks", "-C", str(checkout)]
        def git(*args):
            return subprocess.check_output([*command, *args], env=env, stderr=subprocess.DEVNULL, timeout=60)
        status = git("status", "--porcelain", "-z", "--untracked-files=all")
        # Foundation's ordinary acquired-source cache adds one untracked
        # provenance record. Verify it, then export committed bytes only.
        if status == b"?? .amplifier_cache_meta.json\0":
            metadata_path = checkout / ".amplifier_cache_meta.json"
            if metadata_path.is_symlink():
                raise ValueError("Runtime source cache metadata is a link")
            metadata = json.loads(metadata_path.read_bytes(), object_pairs_hook=_object)
            expected_repository = base[4:].rsplit("@", 1)[0].removesuffix(".git")
            if (metadata.get("commit") != revision
                    or metadata.get("git_url", "").removesuffix(".git") != expected_repository):
                raise ValueError("Runtime source cache metadata does not match selection")
            status = b""
        if (git("rev-parse", "HEAD").decode().strip() != revision
                or Path(git("rev-parse", "--show-toplevel").decode().strip()).resolve() != checkout
                or status):
            raise ValueError("Runtime source must be the clean selected checkout revision")
        origin = git("config", "--local", "--no-includes", "--get", "remote.origin.url").decode().strip()
        repository = base[4:].rsplit("@", 1)[0]
        if origin.removesuffix(".git") != repository.removesuffix(".git"):
            raise ValueError("Runtime source checkout belongs to a different repository")
        compact_root_relative = _source_root_relative(base, revision, compact=True)
        root_relative = (
            compact_root_relative
            if compact_roots
            else _source_root_relative(base, revision, compact=False)
        )
        if root_relative in used_roots or compact_root_relative in used_compact_roots:
            raise ValueError(f"Runtime source identity collision: {root_relative}")
        used_roots.add(root_relative)
        used_compact_roots.add(compact_root_relative)
        # Git archive exports committed content only. Reject links, submodules
        # and export-ignore omission rather than claiming a complete snapshot.
        tracked = {}
        for entry in git("ls-tree", "-rz", "--full-tree", revision).split(b"\0"):
            if not entry:
                continue
            header, raw_name = entry.split(b"\t", 1)
            mode, kind, _oid = header.split()
            name = raw_name.decode("utf-8")
            _path(name)
            if kind != b"blob" or mode not in {b"100644", b"100755"}:
                raise ValueError("Runtime source contains a link or unresolved submodule")
            tracked[name] = (0o755 if mode == b"100755" else 0o644, _oid.decode("ascii"))
        protected_paths = find_protected_runtime_paths(
            set(tracked),
            lambda paths: _read_git_blobs(command, env, {p: tracked[p][1] for p in paths}),
            declared_package_paths=declared_package_paths,
            repository_url=repository,
        )
        packaged_members = [
            f"{root_relative}/{name}" for name in tracked if not is_pruned_source_path(name, protected_paths)
        ]
        check_windows_path_budget(packaged_members, compact_roots=compact_roots)
        destination = payload / root_relative
        destination.mkdir(parents=True)
        with tempfile.TemporaryFile() as archive:
            subprocess.run([*command, "archive", "--format=tar", revision], env=env,
                           stdout=archive, stderr=subprocess.DEVNULL, timeout=60, check=True)
            archive.seek(0)
            seen = set()
            with tarfile.open(fileobj=archive, mode="r:") as content:
                for member in content:
                    if member.isdir():
                        continue
                    name = str(_path(member.name))
                    if not member.isfile() or name not in tracked or name in seen:
                        raise ValueError("Runtime source archive has unexpected content")
                    if is_pruned_source_path(name, protected_paths):
                        seen.add(name)
                        continue
                    output = destination / name
                    output.parent.mkdir(parents=True, exist_ok=True)
                    blob = hashlib.sha1(b"blob " + str(member.size).encode() + b"\0", usedforsecurity=False)
                    with content.extractfile(member) as source, output.open("xb") as target:
                        while chunk := source.read(1024 * 1024):
                            blob.update(chunk)
                            target.write(chunk)
                    if blob.hexdigest() != tracked[name][1]:
                        raise ValueError("Runtime source archive changed committed content")
                    output.chmod(tracked[name][0])
                    seen.add(name)
            if seen != set(tracked):
                raise ValueError("Runtime source archive omitted tracked content")
        packages = []
        for package in row["packages"]:
            path = package["path"]
            project = tomllib.loads((destination / path / "pyproject.toml").read_text())["project"]
            if any(field in project.get("dynamic", []) for field in ("dependencies", "optional-dependencies")):
                raise ValueError("Dynamic dependency metadata needs a separately materialized source contract")
            name = canonicalize_name(project["name"])
            wheel = wheels.get(name)
            if wheel is None:
                raise ValueError(f"Source package has no prebuilt wheel: {name}")
            if project.get("version") and str(wheel.version) != project["version"]:
                raise ValueError(f"Source package version differs from selected wheel: {name}")
            reference = base + ("#subdirectory=" + path if path != "." else "")
            binding = bindings.get(reference)
            if binding != {"wheel_sha256": wheel.sha256, "resolved_commit": revision}:
                raise ValueError(f"Source package needs an exact source-to-wheel binding: {name}")
            requirements.extend(Requirement(value) for value in project.get("dependencies", []))
            extras = package["extras"]
            if any(not isinstance(extra, str) or extra not in project.get("optional-dependencies", {}) for extra in extras):
                raise ValueError(f"Unknown source package extra: {name}")
            for extra in extras:
                requirements.extend(Requirement(value) for value in project["optional-dependencies"][extra])
            requirements.append(Requirement(name + ("[" + ",".join(extras) + "]" if extras else "") + "==" + str(wheel.version)))
            packages.append({"path": path, "name": name, "version": str(wheel.version), "wheel_sha256": wheel.sha256})
        records.append({"uri": base, "revision": revision, "root": root_relative, "packages": packages})
    (payload / "runtime/sources.json").write_text(json.dumps({"schema_version": 1, "sources": records}, indent=2) + "\n")
    return {"schema_version": 1, "sources": "runtime/sources.json", "profiles": document["profiles"]}, requirements
