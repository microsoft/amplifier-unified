"""Orchestrate a Track 1.5 six-platform packaged runtime refresh and delivery.

Uses the maintainer's existing `gh` authentication across
`microsoft/amplifier-unified` and `microsoft/amplifier-client-macos` without
introducing new workflow secrets or bypassing repository protections.
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import subprocess
import tempfile
import time
import tomllib
import zipfile

UNIFIED_REPO = 'microsoft/amplifier-unified'
MACOS_REPO = 'microsoft/amplifier-client-macos'
ALL_TARGETS = (
    'linux-x86_64',
    'linux-aarch64',
    'windows-x86_64',
    'windows-aarch64',
    'darwin-aarch64',
    'darwin-x86_64',
)
DARWIN_TARGETS = ('darwin-aarch64', 'darwin-x86_64')
WINDOWS_TARGETS = ('windows-x86_64', 'windows-aarch64')
SHA40 = re.compile(r'^[a-f0-9]{40}$')
SHA64 = re.compile(r'^[a-f0-9]{64}$')
VERSION_RE = re.compile(r'^\d+\.\d+\.\d+$')


def _gh_run(*args, input_bytes=None, timeout=120):
    completed = subprocess.run(
        ['gh', *args], input=input_bytes, capture_output=True, timeout=timeout,
    )
    if completed.returncode:
        detail = (completed.stderr or completed.stdout or b'').decode('utf-8', errors='replace').strip()
        raise RuntimeError(f"gh {' '.join(args[:3])} failed (exit {completed.returncode}): {detail[:300]}")
    return completed.stdout


def gh_json(*args, timeout=120):
    raw = _gh_run('api', *args, timeout=timeout).decode('utf-8')
    return json.loads(raw) if raw.strip() else None


def gh_bytes(*args, timeout=120):
    return _gh_run('api', *args, timeout=timeout)


def gh_dispatch(repo: str, workflow: str, fields: dict[str, str], *, ref: str = 'main') -> int | None:
    """Dispatch via REST with return_run_details=true, returning exact workflow_run_id when supported."""
    inputs = {k: str(v) for k, v in fields.items() if v is not None and str(v) != ''}
    body = json.dumps({'ref': ref, 'inputs': inputs, 'return_run_details': True}).encode('utf-8')
    raw = _gh_run(
        'api', '--method', 'POST',
        f'repos/{repo}/actions/workflows/{workflow}/dispatches',
        '--input', '-',
        input_bytes=body,
    ).decode('utf-8')
    if raw.strip():
        data = json.loads(raw)
        if isinstance(data, dict) and isinstance(data.get('workflow_run_id'), int) and data['workflow_run_id'] > 0:
            return int(data['workflow_run_id'])
    return None


def atomic_write_json(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    raw = json.dumps(data, sort_keys=True, indent=2) + '\n'
    tmp = path.with_suffix(path.suffix + f'.tmp.{os.getpid()}')
    tmp.write_text(raw, encoding='utf-8')
    os.replace(tmp, path)


def safe_extract_zip(raw_zip: bytes, destination: Path) -> Path:
    archive = destination / 'artifact.zip'
    archive.write_bytes(raw_zip)
    out = destination / 'files'
    out.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(archive) as zf:
        for info in zf.infolist():
            member = PurePosixPath(info.filename)
            if member.is_absolute() or '..' in member.parts:
                raise ValueError(f'Unsafe path in artifact archive: {info.filename}')
            if (info.external_attr >> 16) & 0o170000 == 0o120000:
                raise ValueError(f'Symlink refused in artifact archive: {info.filename}')
        zf.extractall(out)
    return out


def list_run_artifacts(repo: str, run_id: int, *, api_json=gh_json) -> list[dict]:
    """List artifacts for a workflow run using portable explicit pagination (no --slurp)."""
    rows: list[dict] = []
    for page in range(1, 11):
        data = api_json(f'repos/{repo}/actions/runs/{run_id}/artifacts?per_page=100&page={page}')
        batch = data.get('artifacts', []) if isinstance(data, dict) else []
        rows.extend(batch)
        if len(batch) < 100:
            return rows
    raise RuntimeError(f'Artifact listing for {repo}#{run_id} exceeded pagination bound')


def download_artifact_json(repo: str, run_id: int, artifact_name: str, filename: str, *,
                           api_json=gh_json, api_bytes=gh_bytes) -> dict:
    matches = [
        row for row in list_run_artifacts(repo, run_id, api_json=api_json)
        if row.get('name') == artifact_name and row.get('expired') is False
    ]
    if len(matches) != 1:
        raise RuntimeError(f'Expected one non-expired artifact {artifact_name!r} on {repo}#{run_id}, found {len(matches)}')
    raw = api_bytes(f"repos/{repo}/actions/artifacts/{matches[0]['id']}/zip")
    with tempfile.TemporaryDirectory(prefix='refresh-art-') as tmp:
        extracted = safe_extract_zip(raw, Path(tmp))
        target = extracted / filename
        if not target.is_file():
            raise RuntimeError(f'Artifact {artifact_name!r} on {repo}#{run_id} is missing {filename!r}')
        return json.loads(target.read_text(encoding='utf-8'))


def _read_published_source_from_distributions(run_id: int, artifacts: list[dict], *, api_bytes=gh_bytes) -> tuple[str, str]:
    """Extract canonical (version, revision) stamped into the published wheel's release-source.json."""
    matches = [a for a in artifacts if a.get('name') == 'release-distributions' and a.get('expired') is False]
    if len(matches) != 1:
        raise ValueError(f'Publication run {run_id} must retain one non-expired release-distributions artifact')
    raw = api_bytes(f"repos/{UNIFIED_REPO}/actions/artifacts/{matches[0]['id']}/zip")
    with tempfile.TemporaryDirectory(prefix='refresh-dist-') as tmp:
        extracted = safe_extract_zip(raw, Path(tmp))
        wheels = list(extracted.glob('amplifier_unified-*-py3-none-any.whl'))
        if len(wheels) != 1:
            raise ValueError(f'Expected one amplifier_unified wheel in release-distributions, found {len(wheels)}')
        with zipfile.ZipFile(wheels[0]) as whl:
            if 'amplifier_web/release-source.json' not in whl.namelist():
                raise ValueError('Published wheel is missing amplifier_web/release-source.json')
            record = json.loads(whl.read('amplifier_web/release-source.json').decode('utf-8'))
    version = str(record.get('version', ''))
    source = str(record.get('revision', ''))
    if not VERSION_RE.fullmatch(version) or not SHA40.fullmatch(source):
        raise ValueError('Invalid version or revision inside published wheel release-source.json')
    return version, source


def _resolve_tag_commit(version: str, *, api_json=gh_json) -> str:
    ref = api_json(f'repos/{UNIFIED_REPO}/git/ref/tags/v{version}')
    obj = (ref or {}).get('object') or {}
    sha = str(obj.get('sha', ''))
    if obj.get('type') == 'tag' and SHA40.fullmatch(sha):
        tag_obj = api_json(f'repos/{UNIFIED_REPO}/git/tags/{sha}')
        sha = str(((tag_obj or {}).get('object') or {}).get('sha', ''))
    if not SHA40.fullmatch(sha):
        raise ValueError(f'Published tag v{version} does not resolve to a commit SHA')
    return sha


def _preflight_channel_and_release(version: str, *, allow_existing_plan: bool = False, api_json=gh_json) -> None:
    """Fail fast before 1-2h of builds if a plan already exists or channels already serve >= version."""
    rel = api_json(f'repos/{UNIFIED_REPO}/releases/tags/v{version}')
    if not isinstance(rel, dict) or rel.get('draft') or rel.get('prerelease'):
        raise ValueError(f'GitHub release v{version} is not a stable published release')
    asset_names = {a.get('name') for a in rel.get('assets', []) if a.get('state') == 'uploaded'}
    if not allow_existing_plan and 'release-delivery-plan.json' in asset_names:
        raise ValueError(
            f'Release v{version} already has a frozen release-delivery-plan.json; '
            'resume delivery directly or cut a new deferred release version.'
        )
    if allow_existing_plan:
        return
    channels_raw = api_json(f'repos/{UNIFIED_REPO}/contents/channels.json?ref=release-channels')
    if isinstance(channels_raw, dict) and channels_raw.get('encoding') == 'base64':
        catalog = json.loads(base64.b64decode(channels_raw['content']).decode('utf-8'))
        recommended = (catalog.get('channels') or {}).get('recommended') or {}
        target_ver = tuple(map(int, version.split('.')))
        for target, entry in recommended.items():
            url = str((entry or {}).get('url', ''))
            match = re.search(r'/releases/download/v(\d+\.\d+\.\d+)/', url)
            if match and tuple(map(int, match[1].split('.'))) >= target_ver:
                raise ValueError(
                    f'Recommended channel for {target} already serves v{match[1]} (>= v{version}); '
                    'cut a newer version with delivery_mode=defer-for-runtime-refresh.'
                )


def verify_publication(run_id: int, *, attempt: int | None = None,
                       allow_existing_plan: bool = False,
                       api_json=gh_json, api_bytes=gh_bytes) -> dict:
    """Resolve and verify an actually published release.yml run using its canonical stamped wheel."""
    endpoint = (
        f'repos/{UNIFIED_REPO}/actions/runs/{run_id}/attempts/{attempt}'
        if attempt else f'repos/{UNIFIED_REPO}/actions/runs/{run_id}'
    )
    run = api_json(endpoint)
    if (run.get('id') != int(run_id)
            or run.get('path') != '.github/workflows/release.yml'
            or run.get('status') != 'completed'
            or run.get('conclusion') != 'success'
            or not SHA40.fullmatch(str(run.get('head_sha', '')))):
        raise ValueError(f'Run {run_id} is not a completed successful release.yml publication')
    resolved_attempt = int(run['run_attempt'])
    if attempt is not None and resolved_attempt != int(attempt):
        raise ValueError(f'Run {run_id} attempt mismatch: expected {attempt}, observed {resolved_attempt}')

    jobs = api_json(f'repos/{UNIFIED_REPO}/actions/runs/{run_id}/attempts/{resolved_attempt}/jobs?per_page=100')
    release_jobs = [j for j in jobs.get('jobs', []) if j.get('name') == 'release']
    if len(release_jobs) != 1 or release_jobs[0].get('conclusion') != 'success':
        raise ValueError(f'Run {run_id} did not complete its release publication job cleanly')

    artifacts = list_run_artifacts(UNIFIED_REPO, int(run_id), api_json=api_json)
    active_names = {row['name'] for row in artifacts if row.get('expired') is False}
    missing = {'release-distributions', 'host-source-resolution'} - active_names
    if missing:
        raise ValueError(f'Publication run {run_id} is missing required non-expired artifacts: {", ".join(sorted(missing))}')

    # Resolve canonical (version, source) from the stamped wheel, NOT blindly run['head_sha']
    # (which differs from release_revision on manual workflow_dispatch publications).
    version, source = _read_published_source_from_distributions(int(run_id), artifacts, api_bytes=api_bytes)
    tag_commit = _resolve_tag_commit(version, api_json=api_json)
    if tag_commit != source:
        raise ValueError(f'Published tag v{version} points to {tag_commit}, not wheel source {source}')

    _preflight_channel_and_release(version, allow_existing_plan=allow_existing_plan, api_json=api_json)

    pyproject = api_json(f'repos/{UNIFIED_REPO}/contents/pyproject.toml?ref={source}')
    text = base64.b64decode(pyproject['content']).decode('utf-8')
    if str(tomllib.loads(text)['project']['version']) != version:
        raise ValueError(f'pyproject.toml at {source} does not match published version {version}')

    return {
        'runId': int(run_id),
        'attempt': resolved_attempt,
        'version': version,
        'tag': f'v{version}',
        'source': source,
        'pyprojectText': text,
    }


def check_authored_pins(pyproject_text: str, *, api_json=gh_json) -> list[dict]:
    """Compare 40-char Git pins in [project].dependencies against upstream main HEAD."""
    parsed = tomllib.loads(pyproject_text)
    findings = []
    for raw in parsed.get('project', {}).get('dependencies', ()):
        match = re.match(
            r'^\s*([A-Za-z0-9._-]+)(?:\[[^\]]+\])?\s*@\s*git\+https://github\.com/(microsoft/[\w.-]+?)(?:\.git)?@([a-f0-9]{40})(?:#|$)',
            str(raw),
        )
        if not match:
            continue
        pkg, repo, pinned = match[1], match[2], match[3]
        ref = api_json(f'repos/{repo}/git/ref/heads/main')
        upstream = str((ref.get('object') or {}).get('sha', ''))
        findings.append({
            'package': pkg,
            'repository': repo,
            'pinnedSha': pinned,
            'upstreamMainSha': upstream,
            'stale': bool(SHA40.fullmatch(upstream) and pinned != upstream),
        })
    return findings


def validate_runtime_metadata(meta: dict, *, expected_source: str, expected_target: str,
                              expected_producer_run: int, expected_app_run: int,
                              expected_producer_source: str | None = None) -> dict:
    """Validate compact consumer-runtime-metadata-<target> before signing or delivery."""
    if meta.get('schemaVersion') != 1:
        raise ValueError(f'Unsupported runtime metadata schema: {meta.get("schemaVersion")!r}')
    if meta.get('target') != expected_target:
        raise ValueError(f'Runtime metadata target {meta.get("target")!r} != expected {expected_target!r}')
    if meta.get('source') != expected_source:
        raise ValueError(f'Runtime metadata source {meta.get("source")!r} != expected {expected_source!r}')
    if str(meta.get('producerRunId')) != str(expected_producer_run):
        raise ValueError(f'Runtime metadata producerRunId {meta.get("producerRunId")!r} != {expected_producer_run}')
    if str(meta.get('applicationRunId')) != str(expected_app_run):
        raise ValueError(f'Runtime metadata applicationRunId {meta.get("applicationRunId")!r} != {expected_app_run}')
    producer_source = str(meta.get('producerSource', ''))
    if not SHA40.fullmatch(producer_source):
        raise ValueError(f'Invalid producerSource in runtime metadata: {producer_source!r}')
    if expected_producer_source and producer_source != expected_producer_source:
        raise ValueError(
            f'Runtime metadata producerSource {producer_source!r} != expected {expected_producer_source!r}'
        )
    runtime = meta.get('runtime') or {}
    runtime_sha = str(runtime.get('sha256', ''))
    if not SHA64.fullmatch(runtime_sha):
        raise ValueError(f'Invalid runtime.sha256 in runtime metadata: {runtime_sha!r}')
    return meta


def verify_cross_target_coherence(frozen_by_target: dict[str, list[dict]]) -> list[str]:
    """Check that targets in the same configuration group froze identical upstream revisions."""
    groups = {
        'non-windows': [t for t in ('linux-x86_64', 'linux-aarch64', 'darwin-aarch64', 'darwin-x86_64') if t in frozen_by_target],
        'windows': [t for t in WINDOWS_TARGETS if t in frozen_by_target],
    }
    drifts = []
    for group_name, members in groups.items():
        if len(members) < 2:
            continue
        baseline_target = members[0]
        baseline = {row['uri']: row['revision'] for row in frozen_by_target[baseline_target]}
        for other in members[1:]:
            current = {row['uri']: row['revision'] for row in frozen_by_target[other]}
            for uri in sorted(set(baseline) | set(current)):
                if baseline.get(uri) != current.get(uri):
                    drifts.append(
                        f'{group_name}: {uri} differs between {baseline_target} '
                        f'({(baseline.get(uri) or "missing")[:12]}) and {other} '
                        f'({(current.get(uri) or "missing")[:12]})'
                    )
    return drifts


def build_native_candidates(state: dict) -> dict[str, dict[str, int]]:
    """Assemble exact 6-target native_candidates JSON (signed Mac runs + Unified Linux/Windows runs)."""
    result: dict[str, dict[str, int]] = {}
    for target in ALL_TARGETS:
        if target in DARWIN_TARGETS:
            rec = state['signed'].get(target) or {}
            if rec.get('conclusion') != 'success' or not rec.get('runId'):
                raise ValueError(f'Signed macOS candidate for {target} is not complete')
            result[target] = {'run_id': int(rec['runId']), 'attempt': int(rec.get('attempt', 1))}
        else:
            rec = state['unified'].get(target) or {}
            if rec.get('conclusion') != 'success' or not rec.get('runId'):
                raise ValueError(f'Native candidate for {target} is not complete')
            result[target] = {'run_id': int(rec['runId']), 'attempt': int(rec.get('attempt', 1))}
    return result


def overrides_digest(overrides_text: str) -> str:
    return hashlib.sha256(overrides_text.encode('utf-8')).hexdigest() if overrides_text else ''


def init_or_load_state(state_path: Path, pub: dict, *, producer_source: str,
                       macos_target: str, skip_darwin_first_chat: bool,
                       windows_installed_acceptance: bool = True,
                       source_overrides_sha256: str = '') -> dict:
    expected_cfg = {
        'schemaVersion': 1,
        'publicationRun': pub['runId'],
        'publicationAttempt': pub['attempt'],
        'version': pub['version'],
        'source': pub['source'],
        'producerSource': producer_source,
        'macosDeploymentTarget': macos_target,
        'skipDarwinFirstChat': skip_darwin_first_chat,
        'windowsInstalledAcceptance': windows_installed_acceptance,
        'sourceOverridesSha256': source_overrides_sha256,
    }
    if state_path.is_file():
        state = json.loads(state_path.read_text(encoding='utf-8'))
        # Legacy schema-v1 state files created before windowsInstalledAcceptance existed
        # always used the workflow's default (True); accept resume under True, reject explicit False.
        if state.get('schemaVersion') == 1 and 'windowsInstalledAcceptance' not in state:
            state['windowsInstalledAcceptance'] = True
        mismatches = [
            f'{k}: saved={state.get(k)!r} vs requested={v!r}'
            for k, v in expected_cfg.items()
            if state.get(k) != v
        ]
        if mismatches:
            raise ValueError(
                f'State file {state_path} configuration differs ({"; ".join(mismatches)}); '
                'match the original arguments/producer or start a new --state-file.'
            )
        return state
    state = {**expected_cfg, 'unified': {}, 'signed': {}, 'delivery': {}}
    atomic_write_json(state_path, state)
    return state


def _latest_run_id(repo: str, workflow: str, *, api_json=gh_json) -> int:
    data = api_json(f'repos/{repo}/actions/workflows/{workflow}/runs?event=workflow_dispatch&per_page=5')
    runs = data.get('workflow_runs') or []
    return max((int(r['id']) for r in runs), default=0)


def _known_run_ids(state: dict, repo: str) -> set[int]:
    ids: set[int] = set()
    if repo == UNIFIED_REPO:
        for rec in state.get('unified', {}).values():
            if rec.get('runId'):
                ids.add(int(rec['runId']))
        if state.get('delivery', {}).get('runId'):
            ids.add(int(state['delivery']['runId']))
    elif repo == MACOS_REPO:
        for rec in state.get('signed', {}).values():
            if rec.get('runId'):
                ids.add(int(rec['runId']))
    return ids


def _await_dispatched_run(repo: str, workflow: str, *, after_id: int,
                          dispatched_run_id: int | None = None,
                          exclude_ids: set[int] | None = None,
                          expected_head_sha: str | None = None,
                          expected_job_prefix: str | None = None,
                          api_json=gh_json, sleep=time.sleep) -> tuple[int, int]:
    """Bind an exact workflow_run_id from REST return_run_details; fail closed if unconfirmed or mismatched."""
    if dispatched_run_id is None:
        raise RuntimeError(
            f'Dispatch of {repo}/{workflow} did not return an exact workflow_run_id (return_run_details). '
            'Refusing heuristic run-list matching; inspect GitHub Actions and record the exact runId in '
            'the state file before resuming.'
        )
    excluded = set(exclude_ids or ())
    if int(dispatched_run_id) in excluded:
        raise RuntimeError(f'Dispatched run ID {dispatched_run_id} is already recorded in state.')
    run = None
    for attempt in range(6):
        try:
            run = api_json(f'repos/{repo}/actions/runs/{int(dispatched_run_id)}')
            break
        except RuntimeError as exc:
            if attempt == 5 or ('HTTP 404' not in str(exc) and 'Not Found' not in str(exc)):
                raise
            sleep(2)
    assert run is not None
    if expected_head_sha and run.get('head_sha') != expected_head_sha:
        raise RuntimeError(
            f'Dispatched {repo}/{workflow} run {run["id"]} resolved to head_sha {run.get("head_sha")!r}, '
            f'not expected producer SHA {expected_head_sha!r}. Start a new state file if main intentionally advanced.'
        )
    return int(run['id']), int(run.get('run_attempt', 1))


def _refresh_run_status(repo: str, rec: dict, *, api_json=gh_json) -> dict:
    run = api_json(f'repos/{repo}/actions/runs/{rec["runId"]}')
    rec['status'] = run.get('status')
    rec['conclusion'] = run.get('conclusion')
    rec['attempt'] = int(run.get('run_attempt', rec.get('attempt', 1)))
    rec['headSha'] = run.get('head_sha')
    return rec


def _reconcile_resumed_state(state: dict, state_path: Path, *, api_json=gh_json) -> None:
    """Re-verify recorded runs via GitHub API on resume and clear only failed/stale entries."""
    for target in ALL_TARGETS:
        rec = state['unified'].get(target)
        if not rec:
            continue
        if rec.get('dispatchPending') and not rec.get('runId'):
            raise RuntimeError(
                f'Previous dispatch for unified target {target} had an unconfirmed run ID in {state_path}. '
                'Inspect GitHub Actions and update or clear that entry manually before resuming.'
            )
        if rec.get('runId'):
            _refresh_run_status(UNIFIED_REPO, rec, api_json=api_json)
            if rec.get('status') == 'completed' and rec.get('conclusion') != 'success':
                print(f'[{target}] previous run {rec["runId"]} ended {rec["conclusion"]}; will retry')
                state['unified'].pop(target)
                state['signed'].pop(target, None)
            elif target in DARWIN_TARGETS and target in state['signed']:
                srec = state['signed'][target]
                if (srec.get('originalRun') != int(rec['runId'])
                        or (srec.get('originalAttempt') is not None
                            and int(srec['originalAttempt']) != int(rec['attempt']))):
                    print(f'[signed {target}] producer run/attempt changed; invalidating stale signed entry')
                    state['signed'].pop(target)
    for target in DARWIN_TARGETS:
        rec = state['signed'].get(target)
        if not rec:
            continue
        if rec.get('dispatchPending') and not rec.get('runId'):
            raise RuntimeError(
                f'Previous signing dispatch for {target} had an unconfirmed run ID in {state_path}. '
                'Inspect microsoft/amplifier-client-macos Actions before resuming.'
            )
        if rec.get('runId'):
            _refresh_run_status(MACOS_REPO, rec, api_json=api_json)
            if rec.get('status') == 'completed' and rec.get('conclusion') != 'success':
                print(f'[signed {target}] previous run {rec["runId"]} ended {rec["conclusion"]}; will retry')
                state['signed'].pop(target)
    atomic_write_json(state_path, state)


def _dispatch_missing_unified(state: dict, state_path: Path, pub: dict, *,
                              producer_source: str, macos_target: str,
                              skip_darwin_first_chat: bool, overrides_text: str,
                              windows_installed_acceptance: bool = True,
                              dispatch_fn=gh_dispatch, api_json=gh_json, sleep=time.sleep) -> None:
    for target in ALL_TARGETS:
        if target in state['unified']:
            continue
        after_id = _latest_run_id(UNIFIED_REPO, 'consumer-host-candidates.yml', api_json=api_json)
        known = _known_run_ids(state, UNIFIED_REPO)
        state['unified'][target] = {'dispatchPending': True, 'target': target}
        atomic_write_json(state_path, state)
        fields = {
            'source': pub['source'],
            'application_run_id': str(pub['runId']),
            'application_attempt': str(pub['attempt']),
            'target': target,
        }
        if target in DARWIN_TARGETS:
            fields['macos_engine_deployment_target'] = macos_target
            fields['skip_darwin_first_chat'] = 'true' if skip_darwin_first_chat else 'false'
        if target == 'windows-x86_64':
            fields['windows_installed_acceptance'] = 'true' if windows_installed_acceptance else 'false'
        if overrides_text:
            fields['source_overrides'] = overrides_text
        print(f'Dispatching consumer-host-candidates.yml for {target}...')
        dispatched_id = dispatch_fn(UNIFIED_REPO, 'consumer-host-candidates.yml', fields, ref='main')
        rid, attempt = _await_dispatched_run(
            UNIFIED_REPO, 'consumer-host-candidates.yml',
            after_id=after_id, dispatched_run_id=dispatched_id, exclude_ids=known,
            expected_head_sha=producer_source, expected_job_prefix=f'native ({target},',
            api_json=api_json, sleep=sleep,
        )
        state['unified'][target] = {
            'dispatchPending': False, 'target': target,
            'runId': rid, 'attempt': attempt, 'status': 'queued', 'conclusion': None,
        }
        atomic_write_json(state_path, state)
        print(f'  -> {target}: run {rid} (attempt {attempt})')


def _dispatch_signed_darwin(state: dict, state_path: Path, pub: dict, target: str, *,
                            dispatch_fn=gh_dispatch, api_json=gh_json, api_bytes=gh_bytes,
                            sleep=time.sleep) -> None:
    rec = state['unified'][target]
    meta = download_artifact_json(
        UNIFIED_REPO, int(rec['runId']),
        f'consumer-runtime-metadata-{target}', 'runtime-metadata.json',
        api_json=api_json, api_bytes=api_bytes,
    )
    validate_runtime_metadata(
        meta, expected_source=pub['source'], expected_target=target,
        expected_producer_run=int(rec['runId']), expected_app_run=pub['runId'],
    )
    after_id = _latest_run_id(MACOS_REPO, 'signed-host-candidate.yml', api_json=api_json)
    known = _known_run_ids(state, MACOS_REPO)
    state['signed'][target] = {
        'dispatchPending': True, 'target': target,
        'originalRun': int(rec['runId']), 'originalAttempt': int(rec['attempt']),
        'runtimeSha256': meta['runtime']['sha256'], 'producerSource': meta['producerSource'],
    }
    atomic_write_json(state_path, state)
    print(f'Dispatching {MACOS_REPO}/signed-host-candidate.yml for {target} (from run {rec["runId"]})...')
    dispatched_id = dispatch_fn(MACOS_REPO, 'signed-host-candidate.yml', {
        'source': pub['source'],
        'producer_source': meta['producerSource'],
        'original_run': str(rec['runId']),
        'original_attempt': str(rec['attempt']),
        'retained_runtime_source': meta['producerSource'],
        'retained_runtime_sha256': meta['runtime']['sha256'],
        'application_run': str(pub['runId']),
        'application_attempt': str(pub['attempt']),
        'target': target,
    }, ref='main')
    s_rid, s_attempt = _await_dispatched_run(
        MACOS_REPO, 'signed-host-candidate.yml',
        after_id=after_id, dispatched_run_id=dispatched_id, exclude_ids=known,
        api_json=api_json, sleep=sleep,
    )
    state['signed'][target].update(
        dispatchPending=False, runId=s_rid, attempt=s_attempt, status='queued', conclusion=None,
    )
    atomic_write_json(state_path, state)
    print(f'  -> signed {target}: run {s_rid} (attempt {s_attempt})')


def _poll_candidates(state: dict, state_path: Path, pub: dict, *, poll_seconds: int) -> None:
    while True:
        pending = False
        failed = []
        summary = []
        for target in ALL_TARGETS:
            rec = state['unified'][target]
            if rec.get('status') != 'completed':
                _refresh_run_status(UNIFIED_REPO, rec)
            summary.append(f'{target}={rec.get("conclusion") or rec.get("status")}')
            if rec.get('status') != 'completed':
                pending = True
            elif rec.get('conclusion') != 'success':
                failed.append(f'unified:{target}#{rec["runId"]}={rec["conclusion"]}')
            elif target in DARWIN_TARGETS and target not in state['signed']:
                _dispatch_signed_darwin(state, state_path, pub, target)
                pending = True
        for target in DARWIN_TARGETS:
            srec = state['signed'].get(target)
            if not srec:
                pending = True
                continue
            if srec.get('status') != 'completed':
                _refresh_run_status(MACOS_REPO, srec)
            summary.append(f'signed:{target}={srec.get("conclusion") or srec.get("status")}')
            if srec.get('status') != 'completed':
                pending = True
            elif srec.get('conclusion') != 'success':
                failed.append(f'signed:{target}#{srec["runId"]}={srec["conclusion"]}')
        atomic_write_json(state_path, state)
        print(f'[{time.strftime("%H:%M:%S")}] ' + ', '.join(summary))
        if failed:
            raise RuntimeError(f'Candidate builds failed: {", ".join(failed)}. Resume with --state-file {state_path} after inspecting.')
        if not pending:
            return
        time.sleep(poll_seconds)


def _deliver_release(state: dict, state_path: Path, pub: dict, candidates: dict, *,
                     poll_seconds: int, dispatch_fn=gh_dispatch, api_json=gh_json, sleep=time.sleep) -> int:
    if state['delivery'].get('dispatchPending') and not state['delivery'].get('runId'):
        raise RuntimeError(f'Previous delivery dispatch was unconfirmed in {state_path}; inspect Actions before retrying.')
    if not state['delivery'].get('runId'):
        after_id = _latest_run_id(UNIFIED_REPO, 'release-delivery.yml', api_json=api_json)
        known = _known_run_ids(state, UNIFIED_REPO)
        state['delivery'] = {'dispatchPending': True}
        atomic_write_json(state_path, state)
        print(f'\nDispatching release-delivery.yml for v{pub["version"]} (publication_run_id={pub["runId"]})...')
        dispatched_id = dispatch_fn(UNIFIED_REPO, 'release-delivery.yml', {
            'publication_run_id': str(pub['runId']),
            'native_candidates': json.dumps(candidates, sort_keys=True, separators=(',', ':')),
        }, ref='main')
        d_rid, d_attempt = _await_dispatched_run(
            UNIFIED_REPO, 'release-delivery.yml',
            after_id=after_id, dispatched_run_id=dispatched_id, exclude_ids=known,
            api_json=api_json, sleep=sleep,
        )
        state['delivery'] = {'dispatchPending': False, 'runId': d_rid, 'attempt': d_attempt, 'status': 'queued', 'conclusion': None}
        atomic_write_json(state_path, state)
        print(f'  -> release-delivery.yml run {d_rid}')
    while True:
        _refresh_run_status(UNIFIED_REPO, state['delivery'], api_json=api_json)
        atomic_write_json(state_path, state)
        if state['delivery']['status'] == 'completed':
            break
        sleep(poll_seconds)
    if state['delivery']['conclusion'] != 'success':
        rid = state['delivery']['runId']
        raise RuntimeError(
            f'release-delivery.yml run {rid} ended {state["delivery"]["conclusion"]}. '
            'Inspect that run and any frozen release-delivery-plan.json before resuming manually via '
            f'gh workflow run release-delivery.yml -f publication_run_id={pub["runId"]} (do not blindly clear delivery state).'
        )
    return int(state['delivery']['runId'])


def orchestrate(args) -> dict:
    default_dir = Path(os.environ['AMPLIFIER_SCRATCH_DIR']) if os.environ.get('AMPLIFIER_SCRATCH_DIR') else Path(tempfile.gettempdir())
    state_path = args.state_file or (default_dir / f'refresh-runtimes-{args.publication_run}.json')
    resuming_delivery = False
    saved_state = None
    if state_path.is_file() and not args.dry_run:
        saved_state = json.loads(state_path.read_text(encoding='utf-8'))
        resuming_delivery = bool((saved_state.get('delivery') or {}).get('runId'))

    pub = verify_publication(args.publication_run, attempt=args.attempt, allow_existing_plan=resuming_delivery)

    if saved_state is not None:
        producer_source = str(saved_state.get('producerSource', ''))
    else:
        main_ref = gh_json(f'repos/{UNIFIED_REPO}/git/ref/heads/main')
        producer_source = str((main_ref.get('object') or {}).get('sha', ''))
    if not SHA40.fullmatch(producer_source):
        raise RuntimeError(f'Could not resolve {UNIFIED_REPO} producer SHA')

    overrides_text = Path(args.source_overrides).read_text(encoding='utf-8').strip() if args.source_overrides else ''
    pin_checks = check_authored_pins(pub['pyprojectText'])
    stale_pins = [row for row in pin_checks if row['stale']]
    if stale_pins and not args.allow_stale_pins and not overrides_text:
        summary = ', '.join(f"{r['package']} ({r['pinnedSha'][:12]} vs main {r['upstreamMainSha'][:12]})" for r in stale_pins)
        raise ValueError(
            f'Authored commit pins in v{pub["version"]} pyproject.toml lag upstream main: {summary}. '
            'Bump the pin in pyproject.toml + amplifier_web/runtime_deps/pyproject.toml first, '
            'or pass --allow-stale-pins / --source-overrides explicitly.'
        )

    plan_preview = {
        'version': pub['version'], 'publicationRun': pub['runId'], 'publicationAttempt': pub['attempt'],
        'source': pub['source'], 'producerSource': producer_source,
        'macosDeploymentTarget': args.macos_deployment_target,
        'skipDarwinFirstChat': args.skip_darwin_first_chat,
        'windowsInstalledAcceptance': args.windows_installed_acceptance,
        'deliver': args.deliver,
        'stateFile': str(state_path), 'pinChecks': pin_checks, 'targets': list(ALL_TARGETS),
    }
    if args.dry_run:
        print(json.dumps({'dryRun': True, **plan_preview}, indent=2))
        return plan_preview

    if args.deliver and not args.windows_installed_acceptance:
        print(
            'WARNING: --no-windows-installed-acceptance combined with --deliver skips the installed '
            'Windows Setup/service acceptance pass on windows-x86_64; per docs/validation/release-qualification.md, '
            'only use this for routine upstream refreshes that do not change Windows Setup/services/ACLs '
            '(assign a separate Setup pass if Windows packaging changed).'
        )

    print(f'State file: {state_path}')
    state = init_or_load_state(
        state_path, pub, producer_source=producer_source,
        macos_target=args.macos_deployment_target, skip_darwin_first_chat=args.skip_darwin_first_chat,
        windows_installed_acceptance=args.windows_installed_acceptance,
        source_overrides_sha256=overrides_digest(overrides_text),
    )
    _reconcile_resumed_state(state, state_path)
    _dispatch_missing_unified(
        state, state_path, pub, producer_source=producer_source,
        macos_target=args.macos_deployment_target,
        skip_darwin_first_chat=args.skip_darwin_first_chat,
        windows_installed_acceptance=args.windows_installed_acceptance,
        overrides_text=overrides_text,
    )
    _poll_candidates(state, state_path, pub, poll_seconds=args.poll_seconds)

    # Verify compact runtime metadata for ALL 6 unified targets before delivery
    for target in ALL_TARGETS:
        rid = int(state['unified'][target]['runId'])
        meta = download_artifact_json(UNIFIED_REPO, rid, f'consumer-runtime-metadata-{target}', 'runtime-metadata.json')
        validate_runtime_metadata(
            meta, expected_source=pub['source'], expected_target=target,
            expected_producer_run=rid, expected_app_run=pub['runId'],
            expected_producer_source=producer_source,
        )

    frozen_by_target = {
        target: download_artifact_json(
            UNIFIED_REPO, int(state['unified'][target]['runId']),
            'consumer-frozen-sources-windows' if target in WINDOWS_TARGETS else 'consumer-frozen-sources',
            'frozen-sources.json',
        )
        for target in ALL_TARGETS
    }
    drifts = verify_cross_target_coherence(frozen_by_target)
    if drifts:
        print('Cross-target frozen-source drift detected:')
        for line in drifts:
            print('  -', line)
        if not args.allow_source_drift:
            raise RuntimeError('Refusing automatic delivery due to cross-target source drift; pass --allow-source-drift to proceed.')

    candidates = build_native_candidates(state)
    output = {
        'version': pub['version'], 'publicationRun': pub['runId'],
        'nativeCandidates': candidates, 'stateFile': str(state_path),
    }
    print('\nAll 6 fresh native candidates succeeded:')
    print(json.dumps(candidates, sort_keys=True, indent=2))
    if not args.deliver:
        print('\nRe-run with --deliver (or dispatch release-delivery.yml with the JSON above) to promote channels.')
        return output

    delivery_run = _deliver_release(state, state_path, pub, candidates, poll_seconds=args.poll_seconds)
    output['deliveryRun'] = delivery_run
    print(f'\nDelivered v{pub["version"]} with all 6 fresh native runtimes (run {delivery_run}).')
    return output


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--publication-run', type=int, required=True, help='Successful release.yml run ID')
    parser.add_argument('--attempt', type=int, help='Exact release.yml run attempt')
    parser.add_argument('--state-file', type=Path, help='Atomic JSON state file for resumable orchestration')
    parser.add_argument('--macos-deployment-target', default='26.0',
                        help='Explicit macOS deployment floor passed to darwin-* builds (default: 26.0)')
    parser.add_argument('--skip-darwin-first-chat', action=argparse.BooleanOptionalAction, default=True,
                        help='Skip unsigned macOS first-chat step before signed-host-candidate.yml (default: true)')
    parser.add_argument('--windows-installed-acceptance', action=argparse.BooleanOptionalAction, default=True,
                        help='Run installed Windows acceptance on windows-x86_64 (default: true; pass --no-windows-installed-acceptance for routine upstream-provider refreshes)')
    parser.add_argument('--source-overrides', type=Path, help='Optional JSON file passed as source_overrides')
    parser.add_argument('--allow-stale-pins', action='store_true',
                        help='Continue even if authored pyproject.toml commit pins lag upstream main')
    parser.add_argument('--allow-source-drift', action='store_true',
                        help='Allow --deliver even if frozen sources diverged between sibling targets')
    parser.add_argument('--deliver', action='store_true',
                        help='Dispatch release-delivery.yml with the 6 fresh native_candidates once built')
    parser.add_argument('--dry-run', action='store_true',
                        help='Validate publisher, artifacts, and pins without dispatching any workflow')
    parser.add_argument('--poll-seconds', type=int, default=30, help='Polling interval in seconds (default: 30)')
    return parser


def main(argv=None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        orchestrate(args)
    except (ValueError, RuntimeError, KeyError, OSError, zipfile.BadZipFile, subprocess.TimeoutExpired) as exc:
        parser.exit(1, f'Runtime refresh stopped: {exc}\n')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
