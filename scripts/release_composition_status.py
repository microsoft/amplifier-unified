#!/usr/bin/env python3
"""Composition-aware release status across channels.json, shells.json, and web-client.source.json.

Standard-library-only library and CLI helper that reports:
- Active Unified version, tag, revision, and pinned web-client revision per channel
  (experimental, preview, recommended).
- Active native shell version, tag, release repository, and source revision per channel
  for macOS, Windows, and Linux from release-channels/shells.json.
- Current components/web-client.source.json pin and optional drift vs amplifier-client-web HEAD.
- Whether a given repository + commit SHA is contained in each channel, accounting for
  composed sub-repositories (amplifier-client-web via web-client.source.json; macOS,
  Windows, and Linux shells via shells.json) rather than assuming every sub-repository
  publishes its own GitHub Releases.
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import json
from pathlib import Path
import re
import subprocess
import sys
from typing import Callable
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from amplifier_web import consumer_composition as composition  # noqa: E402
from amplifier_web import release_channels as channels  # noqa: E402

DEFAULT_REPO = "microsoft/amplifier-unified"
DEFAULT_CHANNELS_REF = "release-channels"
DEFAULT_SOURCE_REF = "main"
WEB_CLIENT_SOURCE_PATH = "components/web-client.source.json"
CHANNEL_ORDER = ("experimental", "preview", "recommended")

SHA40_RE = re.compile(r"^[a-f0-9]{40}$")
SHA64_RE = re.compile(r"^[a-f0-9]{64}$")
RECIPE_FILENAME_RE = re.compile(
    r"^amplifier-release-(\d+\.\d+\.\d+)-((?:darwin|linux|windows)-(?:aarch64|x86_64))(?:-([1-9][0-9]*))?\.json$"
)
REPO_SLUG_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")

TARGET_PLATFORM_TO_SHELL = {
    "darwin": "macos",
    "windows": "windows",
    "linux": "linux",
}
SHELL_TO_PRODUCT = {
    "macos": "amplifier-client-macos",
    "windows": "amplifier-client-windows",
    "linux": "amplifier-client-linux",
}
COMPONENT_BY_REPO_NAME = {
    "amplifier-unified": ("unified", "microsoft/amplifier-unified"),
    "amplifier-client-web": ("web-client", "microsoft/amplifier-client-web"),
    "amplifier-client-macos": ("shell:macos", "microsoft/amplifier-client-macos"),
    "amplifier-client-windows": ("shell:windows", "bkrabach/amplifier-client-windows"),
    "amplifier-client-linux": ("shell:linux", "bkrabach/amplifier-client-linux"),
}
GH_API_TIMEOUT_SECONDS = 30
GH_HTTP_STATUS_RE = re.compile(r"\(HTTP ([1-5][0-9]{2})\)")
GH_JSON_STATUS_RE = re.compile(r'"status"\s*:\s*"?([1-5][0-9]{2})"?')


class GitHubAPIError(RuntimeError):
    """Structured error from `gh api` carrying the parsed HTTP status code from stderr."""

    def __init__(self, endpoint: str, stderr: str, *, status_code: int | None = None):
        self.endpoint = endpoint
        self.stderr = stderr
        self.status_code = status_code
        super().__init__(f"GitHub API request failed ({endpoint}): {stderr}")


def _parse_gh_http_status(stderr: str) -> int | None:
    text = stderr or ""
    matches = GH_HTTP_STATUS_RE.findall(text)
    if matches:
        return int(matches[-1])
    json_match = GH_JSON_STATUS_RE.search(text)
    if json_match:
        return int(json_match.group(1))
    return None


def _is_http_404(exc: Exception) -> bool:
    if isinstance(exc, GitHubAPIError):
        return exc.status_code == 404
    return _parse_gh_http_status(str(exc)) == 404


def _normalize_sha40(value: str, label: str) -> str:
    if not isinstance(value, str):
        raise ValueError(f"{label} must be a 40-character hex commit SHA.")
    normalized = value.strip().lower()
    if not SHA40_RE.fullmatch(normalized):
        raise ValueError(f"{label} must be a 40-character hex commit SHA, got {value!r}.")
    return normalized


def _gh_api_json(endpoint: str, *, timeout: float = GH_API_TIMEOUT_SECONDS) -> dict:
    completed = subprocess.run(
        ["gh", "api", endpoint],
        capture_output=True,
        text=True,
        timeout=timeout,
    )
    if completed.returncode != 0:
        stderr = (completed.stderr or "").strip()
        raise GitHubAPIError(endpoint, stderr, status_code=_parse_gh_http_status(stderr))
    return json.loads(completed.stdout)


def _read_github_json(
    repo: str,
    path: str,
    ref: str,
    *,
    api: Callable[[str], dict] = _gh_api_json,
    allow_missing: bool = False,
) -> dict | None:
    endpoint = f"repos/{repo}/contents/{path}?ref={ref}"
    try:
        payload = api(endpoint)
    except RuntimeError as exc:
        if allow_missing and _is_http_404(exc):
            return None
        raise
    if not isinstance(payload, dict) or not isinstance(payload.get("content"), str):
        raise ValueError(f"Unexpected GitHub contents payload for {repo}:{path}@{ref}.")
    raw = base64.b64decode(payload["content"], validate=False)
    return json.loads(raw.decode("utf-8"))


def parse_recipe_url(url: str, *, expected_target: str | None = None) -> dict:
    """Extract and validate tag, version, target, and optional sequence from a canonical recipe URL."""
    if not isinstance(url, str) or not url.startswith(composition.RELEASE_URL):
        raise ValueError(f"Recipe URL is outside the canonical release namespace: {url!r}")
    parts = url[len(composition.RELEASE_URL) :].split("/")
    if len(parts) != 2:
        raise ValueError(f"Invalid canonical recipe URL: {url!r}")
    tag, filename = parts
    match = RECIPE_FILENAME_RE.fullmatch(filename)
    if match is None:
        raise ValueError(f"Noncanonical recipe filename in URL: {url!r}")
    version = match.group(1)
    target = match.group(2)
    if tag != f"v{version}":
        raise ValueError(f"Recipe URL tag {tag!r} disagrees with filename version {version!r}: {url!r}")
    if expected_target is not None and target != expected_target:
        raise ValueError(f"Recipe URL target {target!r} disagrees with catalog target {expected_target!r}: {url!r}")
    return {
        "tag": tag,
        "version": version,
        "target": target,
        "sequence": int(match.group(3)) if match.group(3) is not None else None,
    }


def parse_shell_installer_url(url: str) -> dict:
    """Extract release repository, tag, and filename from an allowlisted shell installer URL."""
    parsed = urlsplit(url)
    segments = parsed.path.lstrip("/").split("/")
    if len(segments) != 6 or segments[2] != "releases" or segments[3] != "download":
        raise ValueError(f"Invalid shell installer URL: {url!r}")
    return {
        "releaseRepository": f"{segments[0]}/{segments[1]}",
        "tag": segments[4],
        "filename": segments[5],
    }


def validate_web_client_source(value: dict) -> dict:
    """Validate components/web-client.source.json and extract normalized fields."""
    if not isinstance(value, dict):
        raise ValueError("Invalid web-client source record.")
    source = value.get("source")
    if (
        value.get("schema") != 1
        or value.get("kind") != "amplifier-web-client-source"
        or not isinstance(source, dict)
        or not isinstance(source.get("repository"), str)
        or not SHA40_RE.fullmatch(str(source.get("revision", "")).lower())
        or not SHA64_RE.fullmatch(str(value.get("inputsSha256", "")).lower())
    ):
        raise ValueError("Invalid canonical components/web-client.source.json record.")
    repo_url = source["repository"].rstrip("/")
    parsed = urlsplit(repo_url)
    repo_slug = parsed.path.lstrip("/")
    if repo_slug.endswith(".git"):
        repo_slug = repo_slug[:-4]
    if not REPO_SLUG_RE.fullmatch(repo_slug):
        raise ValueError(f"Invalid web-client repository URL: {repo_url!r}")
    return {
        "repository": repo_slug,
        "repositoryUrl": repo_url,
        "pinnedRevision": source["revision"].lower(),
        "inputsSha256": value["inputsSha256"].lower(),
    }


def classify_component(repo: str) -> tuple[str, str]:
    """Map an owner/repo or repo name to (component_kind, repo_for_git_queries)."""
    if not isinstance(repo, str) or not repo.strip():
        raise ValueError("Repository name must be non-empty.")
    cleaned = repo.strip().rstrip("/")
    if cleaned.startswith(("https://", "http://")):
        cleaned = urlsplit(cleaned).path.lstrip("/")
    if cleaned.endswith(".git"):
        cleaned = cleaned[:-4]
    short_name = cleaned.rsplit("/", 1)[-1].lower()
    mapping = COMPONENT_BY_REPO_NAME.get(short_name)
    if mapping is None:
        supported = ", ".join(sorted(COMPONENT_BY_REPO_NAME))
        raise ValueError(f"Unsupported composed repository {repo!r}; expected one of: {supported}.")
    component, default_slug = mapping
    query_repo = cleaned if REPO_SLUG_RE.fullmatch(cleaned) else default_slug
    return component, query_repo


def fetch_verified_recipe(
    artifact: dict,
    *,
    read_public: Callable[[str], bytes] = channels.read_public,
) -> dict:
    """Download, hash-verify, and schema-validate one public release recipe."""
    item = composition.validate_artifact(artifact)
    raw = read_public(item["url"])
    if len(raw) != item["size"] or hashlib.sha256(raw).hexdigest() != item["sha256"]:
        raise ValueError(f"Public recipe bytes differ from catalog artifact: {item['url']}")
    return composition.validate_recipe(channels.decode(raw))


def github_compare_commits(
    repo: str,
    base: str,
    head: str,
    *,
    api: Callable[[str], dict] = _gh_api_json,
) -> str | None:
    """Return GitHub compare status ('identical', 'ahead', 'behind', 'diverged') or None on HTTP 404."""
    base_sha = _normalize_sha40(base, "base commit")
    head_sha = _normalize_sha40(head, "head commit")
    if base_sha == head_sha:
        return "identical"
    try:
        payload = api(f"repos/{repo}/compare/{base_sha}...{head_sha}")
    except RuntimeError as exc:
        if _is_http_404(exc):
            return None
        raise
    status = payload.get("status")
    return status if status in {"identical", "ahead", "behind", "diverged"} else None


def github_is_ancestor(
    repo: str,
    ancestor: str,
    descendant: str,
    *,
    compare: Callable[[str, str, str], str | None] = github_compare_commits,
) -> bool | None:
    """Return True if ancestor is contained in descendant, False if not, None if unknown."""
    ancestor_sha = _normalize_sha40(ancestor, "ancestor commit")
    descendant_sha = _normalize_sha40(descendant, "descendant commit")
    if ancestor_sha == descendant_sha:
        return True
    status = compare(repo, ancestor_sha, descendant_sha)
    if status in {"identical", "ahead"}:
        return True
    if status in {"behind", "diverged"}:
        return False
    return None


def _try_validate_web_client_source(raw_source: dict | None) -> dict | None:
    if raw_source is None:
        return None
    try:
        return validate_web_client_source(raw_source)
    except ValueError:
        return None


def _resolve_target_recipe(
    target_name: str,
    artifact: dict,
    parsed: dict,
    *,
    recipe_cache: dict[tuple[str, str, int], dict | None],
    read_recipe: Callable[[dict], dict | None] | None,
) -> dict | None:
    if read_recipe is None:
        return None
    cache_key = (artifact["url"], artifact["sha256"], artifact["size"])
    if cache_key not in recipe_cache:
        recipe_cache[cache_key] = read_recipe(artifact)
    loaded = recipe_cache[cache_key]
    if loaded is None:
        return None
    recipe = composition.validate_recipe(loaded, target=target_name)
    if recipe["version"] != parsed["version"]:
        raise ValueError(
            f"Recipe body version {recipe['version']!r} disagrees with URL version {parsed['version']!r}."
        )
    return recipe


def _summarize_unified_channel(
    entries: dict,
    *,
    recipe_cache: dict[tuple[str, str, int], dict | None],
    read_recipe: Callable[[dict], dict | None] | None,
    web_source_cache: dict[str, dict | None],
    read_web_client_source_at: Callable[[str], dict | None] | None,
) -> dict:
    targets_summary: dict[str, dict] = {}
    versions: set[str] = set()
    tags: set[str] = set()
    revisions: set[str] = set()

    for target_name in sorted(entries):
        artifact = entries[target_name]
        parsed = parse_recipe_url(artifact["url"], expected_target=target_name)
        recipe = _resolve_target_recipe(
            target_name, artifact, parsed, recipe_cache=recipe_cache, read_recipe=read_recipe
        )
        version = recipe["version"] if recipe is not None else parsed["version"]
        tag = f"v{version}" if version else parsed["tag"]
        revision = recipe["revision"] if recipe is not None else None
        sequence = recipe["sequence"] if recipe is not None else parsed["sequence"]
        versions.add(version)
        tags.add(tag)
        if revision:
            revisions.add(revision)
        targets_summary[target_name] = {
            "version": version,
            "tag": tag,
            "sequence": sequence,
            "revision": revision,
            "recipeUrl": artifact["url"],
            "recipeSha256": artifact["sha256"],
        }

    sorted_versions = sorted(versions)
    sorted_tags = sorted(tags)
    sorted_revisions = sorted(revisions)
    verified_revisions = bool(targets_summary) and all(row["revision"] is not None for row in targets_summary.values())
    provisional = bool(targets_summary) and not verified_revisions

    web_client_revision = None
    if read_web_client_source_at is not None and verified_revisions and len(sorted_revisions) == 1:
        lookup_ref = sorted_revisions[0]
        if lookup_ref not in web_source_cache:
            web_source_cache[lookup_ref] = _try_validate_web_client_source(read_web_client_source_at(lookup_ref))
        resolved_web = web_source_cache[lookup_ref]
        if resolved_web is not None:
            web_client_revision = resolved_web["pinnedRevision"]

    return {
        "versions": sorted_versions,
        "tags": sorted_tags,
        "revisions": sorted_revisions,
        "targetCount": len(targets_summary),
        "consistent": bool(targets_summary) and len(sorted_versions) == 1 and len(sorted_revisions) <= 1,
        "provisional": provisional,
        "evidenceSource": "verified-recipe" if verified_revisions else ("provisional-url-tag" if targets_summary else "empty"),
        "webClientRevision": web_client_revision,
        "targets": targets_summary,
    }


def _summarize_shells_channel(entries: dict) -> dict:
    grouped: dict[str, dict[str, dict]] = {}
    for target_name in sorted(entries):
        entry = entries[target_name]
        platform_prefix = target_name.split("-", 1)[0]
        shell_key = TARGET_PLATFORM_TO_SHELL.get(platform_prefix)
        if shell_key is None:
            continue
        url_meta = parse_shell_installer_url(entry["installer"]["url"])
        grouped.setdefault(shell_key, {})[target_name] = {
            "version": entry["version"],
            "tag": url_meta["tag"],
            "releaseRepository": url_meta["releaseRepository"],
            "revision": entry["source"],
            "sequence": entry["sequence"],
            "packageKind": entry["packageKind"],
            "installerUrl": entry["installer"]["url"],
            "installerSha256": entry["installer"]["sha256"],
            **({"preview": entry["preview"]} if "preview" in entry else {}),
        }

    shells_summary: dict[str, dict] = {}
    for shell_key in sorted(grouped):
        target_rows = grouped[shell_key]
        versions = sorted({row["version"] for row in target_rows.values()})
        tags = sorted({row["tag"] for row in target_rows.values()})
        revisions = sorted({row["revision"] for row in target_rows.values()})
        shells_summary[shell_key] = {
            "product": SHELL_TO_PRODUCT[shell_key],
            "versions": versions,
            "tags": tags,
            "revisions": revisions,
            "targetCount": len(target_rows),
            "consistent": bool(target_rows) and len(versions) == 1 and len(revisions) == 1,
            "targets": target_rows,
        }
    return shells_summary


def _summarize_web_client(
    web_client_source: dict | None,
    *,
    client_web_head: str | None,
    compare_commits: Callable[[str, str, str], str | None] | None,
) -> dict | None:
    if web_client_source is None:
        return None
    normalized = _try_validate_web_client_source(web_client_source)
    if normalized is None:
        return None
    head_sha = _normalize_sha40(client_web_head, "client-web HEAD") if client_web_head else None
    if head_sha is None:
        in_sync = None
        drift = "unchecked"
    elif head_sha == normalized["pinnedRevision"]:
        in_sync = True
        drift = "in-sync"
    else:
        in_sync = False
        status = (
            compare_commits(normalized["repository"], normalized["pinnedRevision"], head_sha)
            if compare_commits is not None
            else None
        )
        drift = {
            "identical": "in-sync",
            "ahead": "behind",
            "behind": "ahead",
            "diverged": "diverged",
        }.get(status, "out-of-sync")
        if drift == "in-sync":
            in_sync = True
    return {
        **normalized,
        "headRevision": head_sha,
        "inSync": in_sync,
        "drift": drift,
    }


def _check_revision_contains(
    repo: str,
    commit: str,
    revision: str | None,
    *,
    is_ancestor: Callable[[str, str, str], bool | None] | None,
) -> bool | None:
    if revision is None:
        return None
    if revision.lower() == commit:
        return True
    if is_ancestor is None:
        return None
    return is_ancestor(repo, commit, revision.lower())


def _aggregate_target_checks(
    target_results: dict[str, dict],
    *,
    query_repo: str | None = None,
    not_found: bool = False,
) -> tuple[bool | None, str]:
    if not target_results:
        return False, "no-targets-in-channel"
    values = [row["contained"] for row in target_results.values()]
    if all(v is True for v in values):
        return True, "contained-in-all-targets"
    if any(v is False for v in values):
        if any(v is True for v in values):
            return False, "contained-in-partial-targets"
        return False, "not-contained"
    if not_found and query_repo:
        return None, f"commit-not-found-in-{query_repo}"
    return None, "unresolved-revision-or-ancestry"


def _check_targets_group(
    targets: dict[str, dict],
    *,
    query_repo: str,
    commit: str,
    is_ancestor: Callable[[str, str, str], bool | None] | None,
    include_release_repo: bool = False,
) -> dict:
    target_results = {}
    not_found = False
    for target_name, row in sorted(targets.items()):
        contained = _check_revision_contains(query_repo, commit, row["revision"], is_ancestor=is_ancestor)
        if contained is None and row["revision"] is not None and is_ancestor is not None:
            not_found = True
        entry = {
            "contained": contained,
            "revision": row["revision"],
            "version": row["version"],
            "tag": row["tag"],
        }
        if include_release_repo:
            entry["releaseRepository"] = row["releaseRepository"]
        target_results[target_name] = entry
    overall, reason = _aggregate_target_checks(target_results, query_repo=query_repo, not_found=not_found)
    return {"contained": overall, "reason": reason, "targets": target_results}


def _check_channel_commit(
    ch: dict,
    *,
    component: str,
    query_repo: str,
    commit: str,
    is_ancestor: Callable[[str, str, str], bool | None] | None,
) -> dict:
    if component == "unified":
        res = _check_targets_group(
            ch["unified"]["targets"], query_repo=query_repo, commit=commit, is_ancestor=is_ancestor
        )
        if ch["unified"].get("provisional"):
            res["provisional"] = True
        return res
    if component == "web-client":
        if ch["unified"].get("provisional"):
            return {
                "contained": None,
                "provisional": True,
                "reason": "recipes-not-resolved-provisional-tags-only",
                "webClientRevision": None,
                "unifiedTags": ch["unified"]["tags"],
            }
        web_rev = ch["unified"]["webClientRevision"]
        contained = _check_revision_contains(query_repo, commit, web_rev, is_ancestor=is_ancestor)
        reason = (
            "web-client-revision-unresolved" if web_rev is None
            else "contained-in-pinned-web-client" if contained is True
            else "not-contained-in-pinned-web-client" if contained is False
            else f"commit-not-found-in-{query_repo}" if is_ancestor is not None
            else "ancestry-unresolved"
        )
        return {
            "contained": contained,
            "provisional": False,
            "reason": reason,
            "webClientRevision": web_rev,
            "unifiedTags": ch["unified"]["tags"],
        }
    shell_key = component.split(":", 1)[1]
    shell = ch["shells"].get(shell_key)
    if shell is None:
        return {"contained": False, "reason": "shell-absent-in-channel", "targets": {}}
    return _check_targets_group(
        shell["targets"],
        query_repo=query_repo,
        commit=commit,
        is_ancestor=is_ancestor,
        include_release_repo=True,
    )


def _evaluate_commit_check(
    *,
    check_repo: str,
    check_commit: str,
    channels_summary: dict,
    web_client_summary: dict | None,
    is_ancestor: Callable[[str, str, str], bool | None] | None,
) -> dict:
    commit = _normalize_sha40(check_commit, "check commit")
    component, query_repo = classify_component(check_repo)
    per_channel = {
        channel_name: _check_channel_commit(
            channels_summary[channel_name],
            component=component,
            query_repo=query_repo,
            commit=commit,
            is_ancestor=is_ancestor,
        )
        for channel_name in CHANNEL_ORDER
    }
    result = {
        "repository": query_repo,
        "component": component,
        "commit": commit,
        "channels": per_channel,
    }
    if component == "web-client" and web_client_summary is not None:
        result["inMainPin"] = _check_revision_contains(
            query_repo, commit, web_client_summary["pinnedRevision"], is_ancestor=is_ancestor
        )
    return result


def build_status(
    channels_catalog: dict,
    *,
    shells_catalog: dict | None = None,
    web_client_source: dict | None = None,
    repository: str = DEFAULT_REPO,
    client_web_head: str | None = None,
    read_recipe: Callable[[dict], dict | None] | None = None,
    read_web_client_source_at: Callable[[str], dict | None] | None = None,
    is_ancestor: Callable[[str, str, str], bool | None] | None = None,
    compare_commits: Callable[[str, str, str], str | None] | None = None,
    check_repo: str | None = None,
    check_commit: str | None = None,
) -> dict:
    """Build a structured composition-aware release status document."""
    validated_channels = channels.catalog(channels_catalog)
    validated_shells = (
        composition.validate_shells_catalog(shells_catalog) if shells_catalog is not None else None
    )

    recipe_cache: dict[tuple[str, str, int], dict | None] = {}
    web_source_cache: dict[str, dict | None] = {}
    channels_summary: dict[str, dict] = {}
    for channel_name in CHANNEL_ORDER:
        unified_entries = validated_channels["channels"][channel_name]
        shell_entries = validated_shells["channels"][channel_name] if validated_shells is not None else {}
        channels_summary[channel_name] = {
            "unified": _summarize_unified_channel(
                unified_entries,
                recipe_cache=recipe_cache,
                read_recipe=read_recipe,
                web_source_cache=web_source_cache,
                read_web_client_source_at=read_web_client_source_at,
            ),
            "shells": _summarize_shells_channel(shell_entries),
        }

    web_client_summary = _summarize_web_client(
        web_client_source,
        client_web_head=client_web_head,
        compare_commits=compare_commits,
    )

    document: dict = {
        "schemaVersion": 1,
        "kind": "amplifier-release-composition-status",
        "repository": repository,
        "channels": channels_summary,
        "webClient": web_client_summary,
    }
    if check_repo is not None or check_commit is not None:
        if not check_repo or not check_commit:
            raise ValueError("Both --check-repo and --check-commit must be provided together.")
        document["commitCheck"] = _evaluate_commit_check(
            check_repo=check_repo,
            check_commit=check_commit,
            channels_summary=channels_summary,
            web_client_summary=web_client_summary,
            is_ancestor=is_ancestor,
        )
    return document


def load_status(
    *,
    repository: str = DEFAULT_REPO,
    channels_ref: str = DEFAULT_CHANNELS_REF,
    source_ref: str = DEFAULT_SOURCE_REF,
    channels_file: Path | None = None,
    shells_file: Path | None = None,
    web_client_source_file: Path | None = None,
    resolve_recipes: bool | None = None,
    client_web_head: str | None = None,
    query_client_web_head: bool = False,
    check_repo: str | None = None,
    check_commit: str | None = None,
    api: Callable[[str], dict] = _gh_api_json,
    read_public: Callable[[str], bytes] = channels.read_public,
) -> dict:
    """Load channel, shell, and web-client source inputs from local files or GitHub refs."""
    offline_channels = channels_file is not None
    if channels_file is not None:
        channels_catalog = json.loads(Path(channels_file).read_text(encoding="utf-8"))
    else:
        channels_catalog = _read_github_json(repository, "channels.json", channels_ref, api=api)

    if shells_file is not None:
        shells_catalog = json.loads(Path(shells_file).read_text(encoding="utf-8"))
    elif offline_channels:
        shells_catalog = None
    else:
        shells_catalog = _read_github_json(
            repository, "shells.json", channels_ref, api=api, allow_missing=True
        )

    if web_client_source_file is not None:
        web_client_source = json.loads(Path(web_client_source_file).read_text(encoding="utf-8"))
    elif offline_channels:
        default_local = ROOT / WEB_CLIENT_SOURCE_PATH
        web_client_source = (
            json.loads(default_local.read_text(encoding="utf-8")) if default_local.is_file() else None
        )
    else:
        web_client_source = _read_github_json(
            repository, WEB_CLIENT_SOURCE_PATH, source_ref, api=api, allow_missing=True
        )

    should_resolve_recipes = (not offline_channels) if resolve_recipes is None else resolve_recipes
    read_recipe_fn = (
        (lambda item: fetch_verified_recipe(item, read_public=read_public))
        if should_resolve_recipes
        else None
    )

    read_web_source_at_fn = None
    if not offline_channels:
        read_web_source_at_fn = lambda ref: _read_github_json(
            repository, WEB_CLIENT_SOURCE_PATH, ref, api=api, allow_missing=True
        )

    resolved_web_head = client_web_head
    if resolved_web_head is None and query_client_web_head and web_client_source is not None:
        validated_web_source = _try_validate_web_client_source(web_client_source)
        if validated_web_source is not None:
            web_repo = validated_web_source["repository"]
            head_payload = api(f"repos/{web_repo}/git/ref/heads/main")
            resolved_web_head = (head_payload.get("object") or {}).get("sha")

    compare_fn = None
    ancestor_fn = None
    if not offline_channels:
        compare_fn = lambda repo, base, head: github_compare_commits(repo, base, head, api=api)
        ancestor_fn = lambda repo, anc, desc: github_is_ancestor(repo, anc, desc, compare=compare_fn)

    return build_status(
        channels_catalog,
        shells_catalog=shells_catalog,
        web_client_source=web_client_source,
        repository=repository,
        client_web_head=resolved_web_head,
        read_recipe=read_recipe_fn,
        read_web_client_source_at=read_web_source_at_fn,
        is_ancestor=ancestor_fn,
        compare_commits=compare_fn,
        check_repo=check_repo,
        check_commit=check_commit,
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repository", default=DEFAULT_REPO, help="Unified repository (owner/repo)")
    parser.add_argument("--channels-ref", default=DEFAULT_CHANNELS_REF, help="Branch/ref holding channels.json and shells.json")
    parser.add_argument("--source-ref", default=DEFAULT_SOURCE_REF, help="Ref holding components/web-client.source.json")
    parser.add_argument("--channels-file", type=Path, default=None, help="Local channels.json file (skips GitHub read)")
    parser.add_argument("--shells-file", type=Path, default=None, help="Local shells.json file")
    parser.add_argument("--web-client-source-file", type=Path, default=None, help="Local components/web-client.source.json file")
    parser.add_argument("--resolve-recipes", action=argparse.BooleanOptionalAction, default=None,
                        help="Fetch public recipes to resolve exact Unified commit revisions (default: true for GitHub, false for local files)")
    parser.add_argument("--client-web-head", default=None, help="Optional 40-char amplifier-client-web HEAD SHA for drift check")
    parser.add_argument("--query-client-web-head", action="store_true", help="Query amplifier-client-web main HEAD via GitHub API for drift check")
    parser.add_argument("--check-repo", default=None, help="Composed repository (e.g. bkrabach/amplifier-client-windows) for commit containment check")
    parser.add_argument("--check-commit", default=None, help="40-char commit SHA to check across experimental, preview, and recommended")
    args = parser.parse_args(argv)

    result = load_status(
        repository=args.repository,
        channels_ref=args.channels_ref,
        source_ref=args.source_ref,
        channels_file=args.channels_file,
        shells_file=args.shells_file,
        web_client_source_file=args.web_client_source_file,
        resolve_recipes=args.resolve_recipes,
        client_web_head=args.client_web_head,
        query_client_web_head=args.query_client_web_head,
        check_repo=args.check_repo,
        check_commit=args.check_commit,
    )
    print(json.dumps(result, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
