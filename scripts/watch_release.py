#!/usr/bin/env python3
"""Durable, change-only CI & release watcher for microsoft/amplifier-unified.

Designed to run once (foreground or in a managed background process) instead of
repeated `gh pr checks` / `gh run watch` / `sleep` polling loops. Emits one JSON
line only when a check, job, or release stage changes state, and exits 0 on
confirmed success or 1 on failure/timeout.
"""
from __future__ import annotations

import argparse
import base64
import json
import re
import subprocess
import sys
import time
from typing import Callable


DEFAULT_REPO = 'microsoft/amplifier-unified'
PASSING_CONCLUSIONS = frozenset({'success', 'neutral', 'skipped'})
FAILING_CONCLUSIONS = frozenset({'failure', 'timed_out', 'cancelled', 'action_required', 'startup_failure', 'stale'})
RELEASE_WORKFLOWS = (
    ('publish', 'release.yml'),
    ('smoke', 'post-release.yml'),
    ('deliver', 'release-delivery.yml'),
)
VERSION_RE = re.compile(r'^v?([0-9]+\.[0-9]+\.[0-9]+)$')


def gh_api_json(path: str, *, repo: str = DEFAULT_REPO) -> dict:
    endpoint = path if path.startswith(('repos/', '/repos/')) else f'repos/{repo}/{path.lstrip("/")}'
    raw = subprocess.check_output(['gh', 'api', endpoint], text=True)
    return json.loads(raw)


def _emit_line(payload: dict) -> None:
    print(json.dumps(payload, sort_keys=True), flush=True)


def _normalize_version(value: str) -> tuple[str, str]:
    match = VERSION_RE.fullmatch(value.strip())
    if not match:
        raise ValueError(f'Expected a stable version like 0.145.10 or v0.145.10, got {value!r}')
    ver = match.group(1)
    return ver, f'v{ver}'


def watch_pr(
    pr_number: int,
    *,
    repo: str = DEFAULT_REPO,
    interval: float = 15.0,
    timeout: float = 1800.0,
    api: Callable[[str], dict] | None = None,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
    emit: Callable[[dict], None] = _emit_line,
) -> dict:
    """Watch all check-runs and commit statuses on a PR's current head SHA."""
    call = api or (lambda path: gh_api_json(path, repo=repo))
    deadline = clock() + max(1.0, timeout)
    pr = call(f'pulls/{pr_number}')
    head_sha = (pr.get('head') or {}).get('sha')
    if not head_sha:
        raise ValueError(f'PR #{pr_number} is missing head SHA')
    emit({'event': 'watching_pr', 'pr': pr_number, 'head': head_sha, 'url': pr.get('html_url')})

    last_states: dict[str, tuple[str, str | None]] = {}
    while True:
        runs_resp = call(f'commits/{head_sha}/check-runs?per_page=100')
        status_resp = call(f'commits/{head_sha}/status')

        current: dict[str, tuple[str, str | None]] = {}
        for row in runs_resp.get('check_runs') or []:
            name = row.get('name') or str(row.get('id'))
            current[name] = (str(row.get('status') or 'unknown'), row.get('conclusion'))
        for row in status_resp.get('statuses') or []:
            ctx = row.get('context') or 'status'
            raw_state = str(row.get('state') or 'pending')
            if raw_state == 'pending':
                current[ctx] = ('in_progress', None)
            elif raw_state == 'success':
                current[ctx] = ('completed', 'success')
            else:
                current[ctx] = ('completed', 'failure')

        for name, state in sorted(current.items()):
            if last_states.get(name) != state:
                emit({'event': 'check_update', 'pr': pr_number, 'name': name, 'status': state[0], 'conclusion': state[1]})
        last_states = current

        if current:
            failed = sorted(n for n, (st, conc) in current.items() if st == 'completed' and conc in FAILING_CONCLUSIONS)
            pending = sorted(n for n, (st, _) in current.items() if st != 'completed')
            if not pending:
                ok = not failed
                summary = {
                    'event': 'completed',
                    'ok': ok,
                    'pr': pr_number,
                    'head': head_sha,
                    'passed': sorted(n for n, (_, conc) in current.items() if conc in PASSING_CONCLUSIONS),
                    'failed': failed,
                }
                emit(summary)
                return summary

        if clock() >= deadline:
            summary = {
                'event': 'timeout',
                'ok': False,
                'pr': pr_number,
                'head': head_sha,
                'pending': sorted(n for n, (st, _) in current.items() if st != 'completed'),
            }
            emit(summary)
            return summary
        sleep(min(interval, max(0.0, deadline - clock())))


def watch_run(
    run_id: int,
    *,
    repo: str = DEFAULT_REPO,
    interval: float = 15.0,
    timeout: float = 2700.0,
    api: Callable[[str], dict] | None = None,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
    emit: Callable[[dict], None] = _emit_line,
) -> dict:
    """Watch one workflow run, emitting job transitions until completion."""
    call = api or (lambda path: gh_api_json(path, repo=repo))
    deadline = clock() + max(1.0, timeout)
    last_run_state: tuple[str, str | None] | None = None
    last_jobs: dict[str, tuple[str, str | None]] = {}

    while True:
        run_info = call(f'actions/runs/{run_id}')
        run_state = (str(run_info.get('status') or 'unknown'), run_info.get('conclusion'))
        if run_state != last_run_state:
            emit({
                'event': 'run_update',
                'runId': run_id,
                'name': run_info.get('name'),
                'status': run_state[0],
                'conclusion': run_state[1],
                'url': run_info.get('html_url'),
            })
            last_run_state = run_state

        jobs_resp = call(f'actions/runs/{run_id}/jobs?per_page=100')
        current_jobs: dict[str, tuple[str, str | None]] = {}
        for job in jobs_resp.get('jobs') or []:
            jname = job.get('name') or str(job.get('id'))
            current_jobs[jname] = (str(job.get('status') or 'unknown'), job.get('conclusion'))
        for jname, jstate in sorted(current_jobs.items()):
            if last_jobs.get(jname) != jstate:
                emit({'event': 'job_update', 'runId': run_id, 'job': jname, 'status': jstate[0], 'conclusion': jstate[1]})
        last_jobs = current_jobs

        if run_state[0] == 'completed':
            ok = run_state[1] in PASSING_CONCLUSIONS
            summary = {
                'event': 'completed',
                'ok': ok,
                'runId': run_id,
                'name': run_info.get('name'),
                'conclusion': run_state[1],
                'url': run_info.get('html_url'),
                'failedJobs': sorted(n for n, (_, c) in current_jobs.items() if c in FAILING_CONCLUSIONS),
            }
            emit(summary)
            return summary

        if clock() >= deadline:
            summary = {'event': 'timeout', 'ok': False, 'runId': run_id, 'status': run_state[0], 'url': run_info.get('html_url')}
            emit(summary)
            return summary
        sleep(min(interval, max(0.0, deadline - clock())))


def _find_matching_run(runs: list[dict], *, tag: str, version: str, tag_sha: str | None) -> dict | None:
    for row in runs:
        if tag_sha and row.get('head_sha') == tag_sha:
            return row
        title = str(row.get('display_title') or '')
        if tag in title or version in title:
            return row
    return None


def _extract_channel_tags(entries: object) -> list[str]:
    if not isinstance(entries, dict):
        return []
    return sorted({
        url.split('/download/', 1)[1].split('/', 1)[0]
        for row in entries.values()
        if isinstance(row, dict) and isinstance((url := row.get('url')), str) and '/download/' in url
    })


def _check_channels_version(call: Callable[[str], dict], tag: str, *, channel: str = 'experimental') -> dict:
    try:
        payload = call('contents/channels.json?ref=release-channels')
        raw = base64.b64decode(payload['content'])
        data = json.loads(raw.decode('utf-8'))
    except Exception as exc:  # noqa: BLE001 - report readback status cleanly
        return {'verified': False, 'channel': channel, 'error': str(exc)}
    channels_map = data.get('channels') or {}
    selected = channels_map.get(channel) or {}
    tags = _extract_channel_tags(selected)
    channel_tags = {
        name: _extract_channel_tags(entries)
        for name, entries in sorted(channels_map.items())
        if isinstance(entries, dict)
    }
    return {
        'verified': bool(tags) and tags == [tag],
        'channel': channel,
        'tags': tags,
        'channelTags': channel_tags,
        'recommendedTags': channel_tags.get('recommended', []),
        'targetCount': len(selected),
    }


def watch_release(
    version_arg: str,
    *,
    repo: str = DEFAULT_REPO,
    interval: float = 20.0,
    timeout: float = 3600.0,
    verify_channels: bool = True,
    channel: str = 'experimental',
    api: Callable[[str], dict] | None = None,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
    emit: Callable[[dict], None] = _emit_line,
) -> dict:
    """Watch release.yml -> post-release.yml -> release-delivery.yml and channels.json for one release."""
    ver, tag = _normalize_version(version_arg)
    call = api or (lambda path: gh_api_json(path, repo=repo))
    deadline = clock() + max(1.0, timeout)
    emit({'event': 'watching_release', 'version': ver, 'tag': tag, 'repo': repo})

    last_stage: dict[str, tuple[int | None, str, str | None]] = {}
    tag_sha: str | None = None

    while True:
        if tag_sha is None:
            try:
                ref = call(f'git/ref/tags/{tag}')
                obj = ref.get('object') or {}
                if obj.get('type') == 'tag' and obj.get('sha'):
                    tag_obj = call(f'git/tags/{obj["sha"]}')
                    tag_sha = (tag_obj.get('object') or {}).get('sha')
                else:
                    tag_sha = obj.get('sha')
            except Exception:  # noqa: BLE001 - tag may not exist until release.yml finishes
                tag_sha = None

        stages: dict[str, dict] = {}
        for label, workflow in RELEASE_WORKFLOWS:
            runs = (call(f'actions/workflows/{workflow}/runs?per_page=15') or {}).get('workflow_runs') or []
            matched = _find_matching_run(runs, tag=tag, version=ver, tag_sha=tag_sha)
            if matched is None:
                state = (None, 'waiting', None)
                stages[label] = {'status': 'waiting', 'conclusion': None, 'runId': None, 'url': None}
            else:
                rid = int(matched['id'])
                st = str(matched.get('status') or 'unknown')
                conc = matched.get('conclusion')
                state = (rid, st, conc)
                stages[label] = {'status': st, 'conclusion': conc, 'runId': rid, 'url': matched.get('html_url')}
            if last_stage.get(label) != state:
                emit({'event': 'stage_update', 'version': ver, 'stage': label, **stages[label]})
                last_stage[label] = state

        failed_stages = [lbl for lbl, info in stages.items() if info['status'] == 'completed' and info['conclusion'] in FAILING_CONCLUSIONS]
        if failed_stages:
            summary = {'event': 'completed', 'ok': False, 'version': ver, 'tag': tag, 'failedStages': failed_stages, 'stages': stages}
            emit(summary)
            return summary

        if all(info['status'] == 'completed' and info['conclusion'] in PASSING_CONCLUSIONS for info in stages.values()):
            channels_info = _check_channels_version(call, tag, channel=channel) if verify_channels else None
            summary = {
                'event': 'completed',
                'ok': True,
                'version': ver,
                'tag': tag,
                'stages': stages,
                **({'channels': channels_info} if channels_info is not None else {}),
            }
            emit(summary)
            return summary

        if clock() >= deadline:
            summary = {'event': 'timeout', 'ok': False, 'version': ver, 'tag': tag, 'stages': stages}
            emit(summary)
            return summary
        sleep(min(interval, max(0.0, deadline - clock())))


def main(argv: list[str] | None = None) -> int:
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument('--repo', default=argparse.SUPPRESS, help='GitHub owner/repo')
    common.add_argument('--interval', type=float, default=argparse.SUPPRESS, help='Poll interval in seconds')
    common.add_argument('--timeout', type=float, default=argparse.SUPPRESS, help='Overall timeout in seconds')

    parser = argparse.ArgumentParser(description=__doc__, parents=[common])
    parser.set_defaults(repo=DEFAULT_REPO, interval=15.0, timeout=2700.0)
    sub = parser.add_subparsers(dest='command', required=True)

    p_pr = sub.add_parser('pr', parents=[common], help='Watch all check-runs/statuses on a PR')
    p_pr.add_argument('number', type=int)

    p_run = sub.add_parser('run', parents=[common], help='Watch one GitHub Actions workflow run')
    p_run.add_argument('run_id', type=int)

    p_rel = sub.add_parser('release', parents=[common], help='Watch publish -> smoke -> deliver -> channels.json for a version')
    p_rel.add_argument('version', help='Stable release version (e.g. 0.145.10 or v0.145.10)')
    p_rel.add_argument('--channel', choices=('experimental', 'preview', 'recommended'), default='experimental',
                       help='Channel to verify in release-channels/channels.json (default: experimental)')
    p_rel.add_argument('--no-channels-check', action='store_true', help='Skip reading release-channels/channels.json')

    args = parser.parse_args(argv)
    if args.command == 'pr':
        res = watch_pr(args.number, repo=args.repo, interval=args.interval, timeout=args.timeout)
    elif args.command == 'run':
        res = watch_run(args.run_id, repo=args.repo, interval=args.interval, timeout=args.timeout)
    else:
        res = watch_release(
            args.version,
            repo=args.repo,
            interval=args.interval,
            timeout=args.timeout,
            verify_channels=not args.no_channels_check,
            channel=args.channel,
        )
    return 0 if res.get('ok') is True else 1


if __name__ == '__main__':
    raise SystemExit(main())
