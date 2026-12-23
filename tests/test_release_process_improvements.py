"""Tests for Track 1.5 release-process improvements, pin parity, and runtime refresh tooling."""
from __future__ import annotations

import copy
import json
from pathlib import Path
import re
import sys
import tomllib
from types import SimpleNamespace
import zipfile

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / 'scripts'))

from scripts import collect_consumer_inputs
from scripts import consumer_desktop_inputs
from scripts import refresh_runtimes
from scripts import release
from scripts import release_delivery as delivery
from scripts import release_request as request
from tests.test_release_delivery import _fake_native_candidate, selected as delivery_selected  # noqa: F401
from tests.test_release_request import candidate as req_candidate, clean_writer, git, prepare as req_prepare  # noqa: F401


# ---------------------------------------------------------------------------
# 1. Version-scoped runtime_refresh policy in pyproject.toml + release.py
# ---------------------------------------------------------------------------

SAMPLE_PYPROJECT = """\
[project]
name = "amplifier-unified"
version = "0.145.2"

[tool.amplifier.release]
native_delivery = true
native_targets = ["darwin-aarch64", "darwin-x86_64", "windows-x86_64", "windows-aarch64", "linux-aarch64", "linux-x86_64"]
independent_platforms = true
latest_promotion = {}
runtime_refresh = {}
"""


def test_replace_runtime_refresh_sets_and_resets_without_touching_other_fields():
    deferred = release.replace_runtime_refresh(SAMPLE_PYPROJECT, '0.145.3', defer=True)
    assert release.runtime_refresh_required(deferred, '0.145.3') is True
    assert release.runtime_refresh_required(deferred, '0.145.4') is False
    assert 'latest_promotion = {}' in deferred
    assert 'independent_platforms = true' in deferred

    reset = release.replace_runtime_refresh(deferred, '0.145.4', defer=False)
    assert release.runtime_refresh_required(reset, '0.145.3') is False
    assert release.runtime_refresh_required(reset, '0.145.4') is False
    assert 'runtime_refresh = {}' in reset


@pytest.mark.parametrize('bad_line', [
    'runtime_refresh = "required"',
    'runtime_refresh = { "not-a-version" = "required" }',
    'runtime_refresh = { "0.145.3" = "maybe" }',
])
def test_runtime_refresh_required_fails_closed_on_malformed_policy(bad_line):
    text = SAMPLE_PYPROJECT.replace('runtime_refresh = {}', bad_line)
    with pytest.raises(ValueError):
        release.runtime_refresh_required(text, '0.145.3')


# ---------------------------------------------------------------------------
# 2. release_delivery.py: clean workflow_run deferral & 6-target enforcement
# ---------------------------------------------------------------------------

def test_resolve_workflow_status_defers_only_for_marked_workflow_run():
    marked = release.replace_runtime_refresh(SAMPLE_PYPROJECT, '1.1.0', defer=True)
    unmarked = SAMPLE_PYPROJECT
    ident = {'publicationStatus': 'published', 'version': '1.1.0', 'revision': 'a' * 40,
             'tag': 'v1.1.0', 'publisher': {'id': 42, 'attempt': 1}}

    assert delivery.resolve_workflow_status(ident, 'workflow_run', read_pyproject=lambda *_: marked) == 'deferred-for-runtime-refresh'
    assert ident['publicationStatus'] == 'published'
    assert delivery.resolve_workflow_status(ident, 'workflow_dispatch', read_pyproject=lambda *_: marked) == 'published'
    assert delivery.resolve_workflow_status(ident, 'workflow_run', read_pyproject=lambda *_: unmarked) == 'published'


def test_freeze_plan_refuses_empty_or_partial_native_candidates_when_refresh_required(delivery_selected, tmp_path, monkeypatch):
    from scripts import consumer_release_handoff
    targets = {'linux-x86_64', 'darwin-aarch64'}
    (tmp_path / 'pyproject.toml').write_text(
        release.replace_runtime_refresh(SAMPLE_PYPROJECT, delivery_selected.identity['version'], defer=True),
        encoding='utf-8',
    )
    monkeypatch.setattr(consumer_release_handoff, 'delivery_policy', lambda root: (set(targets), True))
    monkeypatch.setattr(delivery, 'git_head', lambda root: delivery_selected.identity['revision'])
    monkeypatch.setattr(delivery, 'inventory', lambda tag: {})
    monkeypatch.setattr(delivery, 'catalog_snapshot', lambda: pytest.fail('must refuse before reading catalog'))

    with pytest.raises(ValueError, match='freshly rebuilt native candidates for every declared target'):
        delivery.freeze_plan(delivery_selected.identity, tmp_path, tmp_path / 'empty.json', native_candidates_text='')

    partial = json.dumps({'linux-x86_64': {'run_id': 9001, 'attempt': 1}})
    with pytest.raises(ValueError, match='missing: darwin-aarch64'):
        delivery.freeze_plan(delivery_selected.identity, tmp_path, tmp_path / 'partial.json', native_candidates_text=partial)


def test_freeze_plan_recovery_rejects_mismatched_explicit_attempt(delivery_selected, tmp_path, monkeypatch):
    from scripts import consumer_release_handoff
    plan = copy.deepcopy(delivery_selected.plan)
    plan['runtimePolicy'] = 'selected-native-candidates'
    plan['targets'] = {'linux-x86_64': {'nativeCandidate': _fake_native_candidate('linux-x86_64', run_id=9001, attempt=1)}}
    raw = delivery.encoded(plan)
    row = {'state': 'uploaded', 'digest': 'sha256:' + delivery.digest(raw), 'size': len(raw),
           'browser_download_url': delivery.composition.RELEASE_URL + 'v1.1.0/' + delivery.PLAN}
    monkeypatch.setattr(consumer_release_handoff, 'delivery_policy', lambda root: ({'linux-x86_64'}, True))
    monkeypatch.setattr(delivery, 'git_head', lambda root: plan['revision'])
    monkeypatch.setattr(delivery, 'inventory', lambda tag: {delivery.PLAN: row})
    monkeypatch.setattr(delivery, 'read_asset', lambda item, **kwargs: raw)

    wrong_attempt = json.dumps({'linux-x86_64': {'run_id': 9001, 'attempt': 2}})
    with pytest.raises(ValueError, match='different native candidate attempt'):
        delivery.freeze_plan(delivery_selected.identity, tmp_path, tmp_path / 'out.json', native_candidates_text=wrong_attempt)

    same_attempt = json.dumps({'linux-x86_64': {'run_id': 9001, 'attempt': 1}})
    assert delivery.freeze_plan(delivery_selected.identity, tmp_path, tmp_path / 'ok.json', native_candidates_text=same_attempt) == plan


# ---------------------------------------------------------------------------
# 3. release_request.py: delivery_mode, advisory drift, and standalone open-pr
# ---------------------------------------------------------------------------

def test_release_request_delivery_mode_validation_and_pr_body(req_candidate):
    root, _, event, env, api = req_candidate
    event['inputs']['delivery_mode'] = 'defer-for-runtime-refresh'
    chosen = request.plan(root, event, env, api)
    assert chosen['deliveryMode'] == 'defer-for-runtime-refresh'
    body = request.pr_body(root, chosen, {'run': 123, 'base': chosen['base'], 'head': 'b' * 40, 'tree': 'c' * 40, 'inputSha256': chosen['inputSha256']})
    assert 'defer-for-runtime-refresh' in body and 'scripts/refresh_runtimes.py' in body

    event['inputs']['delivery_mode'] = 'invalid-mode'
    with pytest.raises(ValueError, match='Unsupported delivery_mode'):
        request.plan(root, event, env, api)


def test_advisory_drift_stays_outside_deterministic_plan_and_fails_open(req_candidate, tmp_path):
    root, output, event, env, api = req_candidate
    chosen_before = req_prepare(req_candidate)

    # Advisory drift runs independently and detects behind packaged & pinned SHAs
    summary_file = tmp_path / 'summary.md'
    old_sha = '1' * 40
    new_sha = '2' * 40

    class DriftAPI:
        repository = 'microsoft/amplifier-unified'
        def call(self, path, **kw):
            if 'channels.json' in path:
                import base64
                catalog = {'channels': {'recommended': {'linux-x86_64': {
                    'url': 'https://github.com/microsoft/amplifier-unified/releases/download/v0.145.2/recipe.json'}}}}
                return {'encoding': 'base64', 'content': base64.b64encode(json.dumps(catalog).encode()).decode()}
            raise ValueError('unexpected')

    def fake_fetch(url, **kw):
        if url.endswith('recipe.json'):
            return {'version': '0.145.2', 'runtime': {'url': 'https://github.com/microsoft/amplifier-unified/releases/download/v0.145.2/amplifier-runtime-0.145.2-linux-x86_64.zip'},
                    'manifest': {'url': 'https://github.com/microsoft/amplifier-unified/releases/download/v0.145.2/manifest.json'}}
        if url.endswith('release-delivery-plan.json'):
            return {'targets': {}}
        return {'build_inputs': {'source_bindings': [
            {'name': 'amplifier-foundation', 'requirement_url': 'git+https://github.com/microsoft/amplifier-foundation@main', 'resolved_commit': old_sha},
            {'name': 'amplifier-module-tool-skills', 'requirement_url': f'git+https://github.com/microsoft/amplifier-bundle-skills@{old_sha}#subdirectory=modules/tool-skills', 'resolved_commit': old_sha},
        ]}}

    report = request.drift(
        ROOT, output, DriftAPI(),
        delivery_mode='auto-retain-runtime',
        fetch_url=fake_fetch,
        fetch_main=lambda repo, **kw: new_sha,
        summary_path=summary_file,
    )
    assert report['basis'] == 'packaged-runtime'
    assert report['behindCount'] >= 1
    assert report['pinBehindCount'] >= 1
    md = summary_file.read_text(encoding='utf-8')
    assert 'Pin alert:' in md and 'defer-for-runtime-refresh' in md

    # Even after drift wrote upstream-drift.json and upstream moved, deterministic request() still succeeds!
    res = request.request(clean_writer(req_candidate), output, event, env, api, sleep=lambda _: None)
    assert res['status'] == 'awaiting-normal-pr-merge'
    assert chosen_before == json.loads((output / 'plan.json').read_text())

    # Fail-open check when GitHub API is completely unreachable
    class BrokenAPI:
        repository = 'microsoft/amplifier-unified'
        def call(self, path, **kw):
            raise ValueError('network down')

    fallback = request.drift(
        ROOT, tmp_path / 'fallback', BrokenAPI(),
        fetch_main=lambda repo, **kw: (_ for _ in ()).throw(ValueError('timeout')),
        summary_path=tmp_path / 'fallback-summary.md',
    )
    assert fallback['basis'] == 'declared-fallback'
    assert all(row['status'] == 'unavailable' for row in fallback['repositories'])


def test_open_pr_creates_draft_from_retained_refusal_artifact_and_is_idempotent(req_candidate, tmp_path):
    chosen = req_prepare(req_candidate)
    _, output, event, env, api = req_candidate
    api.refuse_pr = True
    env['GITHUB_STEP_SUMMARY'] = str(output / 'summary.md')
    with pytest.raises(ValueError, match='PR creation was not confirmed'):
        request.request(clean_writer(req_candidate), output, event, env, api, sleep=lambda _: None)
    assert f"open-pr --run-id {chosen['requestRun']}" in (output / 'summary.md').read_text()

    head = git(api.origin, 'rev-parse', chosen['branch'])
    tree = git(api.origin, 'rev-parse', head + '^{tree}')

    class OpenPrAPI:
        repository = api.repository
        def __init__(self):
            self.prs = []
            self.created = 0
        def call(self, path, *, method='GET', value=None):
            if path == f"actions/runs/{chosen['requestRun']}":
                return {'id': chosen['requestRun'], 'run_attempt': 1, 'event': 'workflow_dispatch',
                        'path': '.github/workflows/release-request.yml', 'head_branch': 'main'}
            if path.startswith('git/matching-refs/heads/'):
                return [{'ref': f"refs/heads/{chosen['branch']}", 'object': {'sha': head}}]
            if path.startswith('git/matching-refs/tags/'):
                return []
            if path == f'git/commits/{head}':
                return {'sha': head, 'parents': [{'sha': chosen['base']}], 'tree': {'sha': tree}}
            if path == 'pulls' and method == 'POST':
                self.created += 1
                pr = {'number': 999, 'state': 'open', 'draft': value['draft'], 'body': value['body'],
                      'title': value['title'], 'head': {'ref': value['head'], 'sha': head, 'repo': {'full_name': self.repository}},
                      'base': {'ref': value['base']}, 'html_url': f'https://github.com/{self.repository}/pull/999'}
                self.prs.append(pr)
                return pr
            raise AssertionError(f'Unexpected call: {method} {path}')
        def pages(self, path):
            if path.startswith('pulls?state=all'):
                return list(self.prs)
            if path.startswith('pulls?state=open'):
                return [p for p in self.prs if p['state'] == 'open']
            return []

    helper_api = OpenPrAPI()
    created = request.open_pr(chosen['requestRun'], api=helper_api, artifact_loader=lambda *_: output)
    assert created['status'] == 'draft-pr-created' and created['number'] == 999
    assert helper_api.prs[0]['draft'] is True
    assert helper_api.prs[0]['body'] == (output / 'maintainer-pr-body.md').read_text(encoding='utf-8')

    # Calling again returns existing PR without recreating
    repeated = request.open_pr(chosen['requestRun'], api=helper_api, artifact_loader=lambda *_: output)
    assert repeated['status'] == 'existing-pr' and helper_api.created == 1


# ---------------------------------------------------------------------------
# 4. consumer-host-candidates.yml: skip_darwin_first_chat & runtime metadata
# ---------------------------------------------------------------------------

def test_consumer_host_candidates_darwin_skip_and_compact_metadata():
    wf = yaml.safe_load((ROOT / '.github/workflows/consumer-host-candidates.yml').read_text(encoding='utf-8'))
    triggers = wf.get('on', wf.get(True))
    for event_name in ('workflow_dispatch', 'workflow_call'):
        inputs = triggers[event_name]['inputs']
        assert inputs['skip_darwin_first_chat']['type'] == 'boolean'
        assert inputs['skip_darwin_first_chat']['default'] is False
        # Preserve documented explicit macos_engine_deployment_target contract (no default)
        assert 'default' not in inputs['macos_engine_deployment_target']

    steps = wf['jobs']['native']['steps']
    first_chat = next(s for s in steps if s.get('name') == 'Run actual Work first chat under macOS loopback-only policy')
    assert first_chat['if'] == "runner.os == 'macOS' && !inputs.skip_darwin_first_chat"
    scope = next(s for s in steps if s.get('name') == 'Record selected macOS first-chat scope')
    assert scope['if'] == "runner.os == 'macOS'"
    meta_upload = next(s for s in steps if s.get('name') == 'Retain compact runtime dispatch metadata')
    assert meta_upload['if'] == "success() && steps.runtime-meta.outputs.present == 'true'"
    assert meta_upload['with']['name'] == 'consumer-runtime-metadata-${{ matrix.target }}'


def test_compact_runtime_metadata_projection_skips_historical_candidates_without_composition(tmp_path):
    """Historical pre-composition candidates (no composition key) must exit 0 with present=false."""
    wf = yaml.safe_load((ROOT / '.github/workflows/consumer-host-candidates.yml').read_text(encoding='utf-8'))
    step = next(s for s in wf['jobs']['native']['steps'] if s.get('id') == 'runtime-meta')
    script_body = step['run'].split("<<'PY'\n", 1)[1].rsplit('\nPY', 1)[0]

    native_dir = tmp_path / 'native-consumer'
    native_dir.mkdir()
    (native_dir / 'candidate.json').write_text(json.dumps({
        'version': '0.130.0', 'source': 'a' * 40, 'target': 'linux-x86_64', 'manifestSha256': 'b' * 64,
    }), encoding='utf-8')
    (native_dir / 'producer-inputs.json').write_text(json.dumps({'producerSource': 'c' * 40}), encoding='utf-8')
    gh_out = tmp_path / 'gh_output.txt'
    gh_out.write_text('', encoding='utf-8')

    import os, subprocess
    env = {**os.environ, 'RUNNER_TEMP': str(tmp_path), 'GITHUB_OUTPUT': str(gh_out),
           'EXPECTED_TARGET': 'linux-x86_64', 'PRODUCER_RUN_ID': '10', 'PRODUCER_ATTEMPT': '1',
           'APPLICATION_RUN_ID': '9', 'APPLICATION_ATTEMPT': '1'}
    completed = subprocess.run([sys.executable, '-c', script_body], env=env, capture_output=True, text=True)
    assert completed.returncode == 0, completed.stderr
    assert 'present=false' in gh_out.read_text(encoding='utf-8')
    assert not (tmp_path / 'runtime-metadata.json').exists()


def test_validate_materialized_host_run_accepts_skipped_darwin_first_chat():
    sha = 'a' * 40
    digest = 'sha256:' + 'b' * 64
    run = {'id': 700, 'run_attempt': 1, 'head_sha': sha, 'status': 'completed', 'conclusion': 'success',
           'path': '.github/workflows/consumer-host-candidates.yml',
           'repository': {'full_name': 'microsoft/amplifier-unified'},
           'head_repository': {'full_name': 'microsoft/amplifier-unified'},
           'run_started_at': '2026-12-16T20:00:00Z', 'updated_at': '2026-12-16T20:20:00Z'}
    steps = [
        {'name': 'Materialize native wheels and seal the complete payload', 'number': 10, 'status': 'completed', 'conclusion': 'success'},
        {'name': 'Run actual Work first chat under macOS loopback-only policy', 'number': 20, 'status': 'completed', 'conclusion': 'skipped'},
        {'name': 'Retain exact candidate assets and finite producer evidence', 'number': 25, 'status': 'completed', 'conclusion': 'success'},
    ]
    jobs = {'total_count': 2, 'jobs': [
        {'id': 1, 'run_id': 700, 'run_attempt': 1, 'head_sha': sha, 'name': 'freeze', 'status': 'completed', 'conclusion': 'success'},
        {'id': 2, 'run_id': 700, 'run_attempt': 1, 'head_sha': sha, 'name': 'native (darwin-x86_64, macos-15-intel, x64)',
         'status': 'completed', 'conclusion': 'success', 'started_at': '2026-12-16T20:01:00Z',
         'completed_at': '2026-12-16T20:19:00Z', 'steps': steps},
    ]}
    artifacts = {'total_count': 1, 'artifacts': [
        {'id': 99, 'name': 'consumer-host-darwin-x86_64', 'expired': False, 'digest': digest,
         'created_at': '2026-12-16T20:18:00Z', 'workflow_run': {'id': 700, 'head_sha': sha}},
    ]}
    admitted = consumer_desktop_inputs.validate_materialized_host_run(
        run, jobs, artifacts, source=sha, target='darwin-x86_64', run_id='700', attempt='1',
    )
    assert admitted['materialization']['scope'] == 'materialized-runtime-only'
    with pytest.raises(ValueError, match='Work and owned cleanup step'):
        consumer_desktop_inputs.validate_successful_host_target(
            run, jobs, artifacts, source=sha, target='darwin-x86_64', run_id='700', attempt='1',
        )


# ---------------------------------------------------------------------------
# 5. scripts/refresh_runtimes.py unit tests
# ---------------------------------------------------------------------------

def test_refresh_runtimes_metadata_coherence_candidates_and_resume(tmp_path):
    app_sha = 'a' * 40
    prod_sha = 'b' * 40
    rt_sha = 'c' * 64
    meta = {
        'schemaVersion': 1, 'version': '0.145.3', 'source': app_sha, 'producerSource': prod_sha,
        'target': 'darwin-aarch64', 'applicationRunId': '100', 'applicationAttempt': '1',
        'producerRunId': '200', 'producerAttempt': '1', 'manifestSha256': 'd' * 64,
        'runtime': {'name': 'amplifier-runtime-0.145.3-darwin-aarch64.zip', 'sha256': rt_sha, 'size': 123, 'inputSha256': 'e' * 64},
    }
    assert refresh_runtimes.validate_runtime_metadata(
        meta, expected_source=app_sha, expected_target='darwin-aarch64', expected_producer_run=200, expected_app_run=100,
    ) == meta
    with pytest.raises(ValueError, match='Runtime metadata target'):
        refresh_runtimes.validate_runtime_metadata(
            meta, expected_source=app_sha, expected_target='darwin-x86_64', expected_producer_run=200, expected_app_run=100,
        )

    frozen_same = [{'uri': 'git+https://github.com/microsoft/amplifier-foundation@main', 'revision': app_sha}]
    frozen_diff = [{'uri': 'git+https://github.com/microsoft/amplifier-foundation@main', 'revision': prod_sha}]
    assert refresh_runtimes.verify_cross_target_coherence({'linux-x86_64': frozen_same, 'linux-aarch64': frozen_same}) == []
    assert len(refresh_runtimes.verify_cross_target_coherence({'linux-x86_64': frozen_same, 'darwin-x86_64': frozen_diff})) == 1

    state_path = tmp_path / 'state.json'
    state = {
        'schemaVersion': 1, 'publicationRun': 100, 'publicationAttempt': 1, 'version': '0.145.3',
        'source': app_sha, 'producerSource': prod_sha, 'macosDeploymentTarget': '26.0', 'skipDarwinFirstChat': True,
        'unified': {
            'linux-x86_64': {'runId': 11, 'attempt': 1, 'status': 'completed', 'conclusion': 'success'},
            'linux-aarch64': {'runId': 12, 'attempt': 1, 'status': 'completed', 'conclusion': 'success'},
            'windows-x86_64': {'runId': 13, 'attempt': 1, 'status': 'completed', 'conclusion': 'success'},
            'windows-aarch64': {'runId': 14, 'attempt': 1, 'status': 'completed', 'conclusion': 'success'},
            'darwin-aarch64': {'runId': 15, 'attempt': 1, 'status': 'completed', 'conclusion': 'success'},
            'darwin-x86_64': {'runId': 16, 'attempt': 1, 'status': 'completed', 'conclusion': 'failure'},
        },
        'signed': {
            'darwin-aarch64': {'runId': 25, 'attempt': 1, 'originalRun': 15, 'originalAttempt': 1, 'status': 'completed', 'conclusion': 'success'},
            'darwin-x86_64': {'runId': 26, 'attempt': 1, 'originalRun': 16, 'originalAttempt': 1, 'status': 'completed', 'conclusion': 'success'},
        },
        'delivery': {},
    }
    def fake_api(path):
        rid = int(path.rsplit('/', 1)[-1])
        concl = 'failure' if rid == 16 else 'success'
        return {'id': rid, 'status': 'completed', 'conclusion': concl, 'run_attempt': 1, 'head_sha': prod_sha}

    refresh_runtimes._reconcile_resumed_state(state, state_path, api_json=fake_api)
    assert 'linux-x86_64' in state['unified']
    assert 'darwin-x86_64' not in state['unified'] and 'darwin-x86_64' not in state['signed']

    # Refuses to auto-replay an unconfirmed dispatchPending entry
    state['unified']['darwin-x86_64'] = {'dispatchPending': True, 'target': 'darwin-x86_64'}
    with pytest.raises(RuntimeError, match='unconfirmed run ID'):
        refresh_runtimes._reconcile_resumed_state(state, state_path, api_json=fake_api)

    # build_native_candidates uses signed Mac run IDs for darwin-* and Unified run IDs for Linux/Windows
    state['unified']['darwin-x86_64'] = {'runId': 116, 'attempt': 1, 'status': 'completed', 'conclusion': 'success'}
    state['signed']['darwin-x86_64'] = {'runId': 126, 'attempt': 2, 'status': 'completed', 'conclusion': 'success'}
    cands = refresh_runtimes.build_native_candidates(state)
    assert cands == {
        'linux-x86_64': {'run_id': 11, 'attempt': 1},
        'linux-aarch64': {'run_id': 12, 'attempt': 1},
        'windows-x86_64': {'run_id': 13, 'attempt': 1},
        'windows-aarch64': {'run_id': 14, 'attempt': 1},
        'darwin-aarch64': {'run_id': 25, 'attempt': 1},
        'darwin-x86_64': {'run_id': 126, 'attempt': 2},
    }


def test_refresh_runtimes_dispatch_requires_exact_run_id_and_enforces_producer_sha():
    prod_sha = 'b' * 40
    other_sha = '9' * 40
    # Direct workflow_run_id matching expected_head_sha succeeds
    direct_id, direct_att = refresh_runtimes._await_dispatched_run(
        refresh_runtimes.UNIFIED_REPO, 'consumer-host-candidates.yml', after_id=100,
        dispatched_run_id=205, expected_head_sha=prod_sha,
        api_json=lambda path: {'id': 205, 'run_attempt': 1, 'head_sha': prod_sha} if path.endswith('/205') else pytest.fail(path),
    )
    assert (direct_id, direct_att) == (205, 1)

    # Direct workflow_run_id with mismatched head_sha (main advanced on resume) fails closed
    with pytest.raises(RuntimeError, match='not expected producer SHA'):
        refresh_runtimes._await_dispatched_run(
            refresh_runtimes.UNIFIED_REPO, 'consumer-host-candidates.yml', after_id=100,
            dispatched_run_id=206, expected_head_sha=prod_sha,
            api_json=lambda path: {'id': 206, 'run_attempt': 1, 'head_sha': other_sha},
        )

    # Missing workflow_run_id fails closed instead of heuristic run-list adoption
    with pytest.raises(RuntimeError, match='Refusing heuristic run-list matching'):
        refresh_runtimes._await_dispatched_run(
            refresh_runtimes.UNIFIED_REPO, 'consumer-host-candidates.yml', after_id=100,
            dispatched_run_id=None, expected_head_sha=prod_sha,
        )

    # Already-recorded run ID is refused
    with pytest.raises(RuntimeError, match='already recorded in state'):
        refresh_runtimes._await_dispatched_run(
            refresh_runtimes.UNIFIED_REPO, 'consumer-host-candidates.yml', after_id=100,
            dispatched_run_id=101, exclude_ids={101}, expected_head_sha=prod_sha,
        )

    # Transient HTTP 404 right after workflow_dispatch retries cleanly and succeeds
    calls = []
    sleeps = []

    def flaky_404(path):
        calls.append(path)
        if len(calls) < 3:
            raise RuntimeError(f'gh api {path} failed (exit 1): gh: Not Found (HTTP 404)')
        return {'id': 207, 'run_attempt': 1, 'head_sha': prod_sha}

    rid, att = refresh_runtimes._await_dispatched_run(
        refresh_runtimes.UNIFIED_REPO, 'consumer-host-candidates.yml', after_id=100,
        dispatched_run_id=207, expected_head_sha=prod_sha,
        api_json=flaky_404, sleep=sleeps.append,
    )
    assert (rid, att) == (207, 1) and len(calls) == 3 and sleeps == [2, 2]

    # Non-404 API errors (even with contradictory "Not Found" text) fail immediately without sleeping
    non_404_sleeps = []
    with pytest.raises(RuntimeError, match='HTTP 503'):
        refresh_runtimes._await_dispatched_run(
            refresh_runtimes.UNIFIED_REPO, 'consumer-host-candidates.yml', after_id=100,
            dispatched_run_id=208, expected_head_sha=prod_sha,
            api_json=lambda path: (_ for _ in ()).throw(RuntimeError('gh: Not Found (HTTP 503)')),
            sleep=non_404_sleeps.append,
        )
    assert non_404_sleeps == []

    # Persistent HTTP 404 exhausts bounded retries (6 calls, 5 sleeps) and re-raises
    exhausted_calls = []
    exhausted_sleeps = []

    def always_404(path):
        exhausted_calls.append(path)
        raise RuntimeError(f'gh api {path} failed (exit 1): gh: Not Found (HTTP 404)')

    with pytest.raises(RuntimeError, match='HTTP 404'):
        refresh_runtimes._await_dispatched_run(
            refresh_runtimes.UNIFIED_REPO, 'consumer-host-candidates.yml', after_id=100,
            dispatched_run_id=209, expected_head_sha=prod_sha,
            api_json=always_404, sleep=exhausted_sleeps.append,
        )
    assert len(exhausted_calls) == 6 and exhausted_sleeps == [2, 2, 2, 2, 2]


def test_refresh_runtimes_verify_publication_uses_stamped_wheel_not_workflow_head(tmp_path):
    """When workflow_dispatch publishes an earlier release_revision, source must come from the wheel, not run['head_sha']."""
    import base64, io
    workflow_head = 'f' * 40
    selected_release_rev = 'e' * 40
    whl_buf = io.BytesIO()
    with zipfile.ZipFile(whl_buf, 'w') as zf:
        zf.writestr('amplifier_web/release-source.json', json.dumps({'version': '0.145.9', 'revision': selected_release_rev}))
    art_buf = io.BytesIO()
    with zipfile.ZipFile(art_buf, 'w') as zf:
        zf.writestr('amplifier_unified-0.145.9-py3-none-any.whl', whl_buf.getvalue())
    dist_zip = art_buf.getvalue()

    pyproj = SAMPLE_PYPROJECT.replace('0.145.2', '0.145.9')
    channels_doc = {'channels': {'recommended': {'linux-x86_64': {
        'url': 'https://github.com/microsoft/amplifier-unified/releases/download/v0.145.2/recipe.json'}}}}

    def fake_api(path):
        if path.endswith('/actions/runs/500'):
            return {'id': 500, 'path': '.github/workflows/release.yml', 'status': 'completed',
                    'conclusion': 'success', 'head_sha': workflow_head, 'run_attempt': 1}
        if '/jobs?' in path:
            return {'jobs': [{'name': 'release', 'conclusion': 'success'}]}
        if '/artifacts?' in path:
            return {'artifacts': [
                {'id': 1, 'name': 'release-distributions', 'expired': False},
                {'id': 2, 'name': 'host-source-resolution', 'expired': False},
            ]}
        if path.endswith('/git/ref/tags/v0.145.9'):
            return {'object': {'type': 'commit', 'sha': selected_release_rev}}
        if path.endswith('/releases/tags/v0.145.9'):
            return {'draft': False, 'prerelease': False, 'assets': []}
        if 'channels.json' in path:
            return {'encoding': 'base64', 'content': base64.b64encode(json.dumps(channels_doc).encode()).decode()}
        if f'pyproject.toml?ref={selected_release_rev}' in path:
            return {'encoding': 'base64', 'content': base64.b64encode(pyproj.encode()).decode()}
        raise AssertionError(f'Unexpected API call: {path}')

    pub = refresh_runtimes.verify_publication(500, api_json=fake_api, api_bytes=lambda _: dist_zip)
    assert pub['version'] == '0.145.9'
    assert pub['source'] == selected_release_rev
    assert pub['source'] != workflow_head


def test_refresh_runtimes_strict_resume_config_and_immediate_signing_persist(tmp_path):
    pub = {'runId': 100, 'attempt': 1, 'version': '0.145.9', 'source': 'a' * 40}
    state_path = tmp_path / 'state.json'
    state = refresh_runtimes.init_or_load_state(
        state_path, pub, producer_source='b' * 40, macos_target='26.0',
        skip_darwin_first_chat=True, source_overrides_sha256='',
    )
    # Rejects resume with changed macos_target, skip flag, overrides, or attempt
    with pytest.raises(ValueError, match='configuration differs'):
        refresh_runtimes.init_or_load_state(
            state_path, pub, producer_source='b' * 40, macos_target='25.0',
            skip_darwin_first_chat=True, source_overrides_sha256='',
        )
    with pytest.raises(ValueError, match='configuration differs'):
        refresh_runtimes.init_or_load_state(
            state_path, pub, producer_source='b' * 40, macos_target='26.0',
            skip_darwin_first_chat=False, source_overrides_sha256='',
        )

    # Producer attempt change invalidates dependent signed entry on resume
    state['unified']['darwin-aarch64'] = {'runId': 15, 'attempt': 1, 'status': 'completed', 'conclusion': 'success'}
    state['signed']['darwin-aarch64'] = {'runId': 25, 'attempt': 1, 'originalRun': 15, 'originalAttempt': 1,
                                         'status': 'completed', 'conclusion': 'success'}
    refresh_runtimes._reconcile_resumed_state(
        state, state_path,
        api_json=lambda path: {'id': 15, 'status': 'completed', 'conclusion': 'success', 'run_attempt': 2, 'head_sha': 'b' * 40}
        if path.endswith('/15') else {'id': 25, 'status': 'completed', 'conclusion': 'success', 'run_attempt': 1, 'head_sha': 'c' * 40},
    )
    assert 'darwin-aarch64' not in state['signed']

    # _dispatch_signed_darwin immediately persists confirmed signing runId to disk
    import io
    meta_buf = io.BytesIO()
    with zipfile.ZipFile(meta_buf, 'w') as zf:
        zf.writestr('runtime-metadata.json', json.dumps({
            'schemaVersion': 1, 'version': '0.145.9', 'source': 'a' * 40, 'producerSource': 'b' * 40,
            'target': 'darwin-aarch64', 'applicationRunId': '100', 'applicationAttempt': '1',
            'producerRunId': '15', 'producerAttempt': '2', 'manifestSha256': 'd' * 64,
            'runtime': {'name': 'amplifier-runtime-0.145.9-darwin-aarch64.zip', 'sha256': 'e' * 64, 'size': 10, 'inputSha256': 'f' * 64},
        }))
    refresh_runtimes._dispatch_signed_darwin(
        state, state_path, pub, 'darwin-aarch64',
        dispatch_fn=lambda *a, **kw: 901,
        api_json=lambda path: {'artifacts': [{'id': 7, 'name': 'consumer-runtime-metadata-darwin-aarch64', 'expired': False}]}
        if '/artifacts?' in path else {'workflow_runs': []} if '/runs?' in path else {'id': 901, 'run_attempt': 1},
        api_bytes=lambda _: meta_buf.getvalue(),
        sleep=lambda _: None,
    )
    persisted = json.loads(state_path.read_text(encoding='utf-8'))
    assert persisted['signed']['darwin-aarch64']['dispatchPending'] is False
    assert persisted['signed']['darwin-aarch64']['runId'] == 901


def test_drift_includes_all_authored_pins_and_open_pr_distinguishes_closed_and_tampered(req_candidate, tmp_path):
    # Verify tool-mcp pin is included in drift allowlist (M1)
    assert 'microsoft/amplifier-module-tool-mcp' in request._drift_allowlist(ROOT)

    # Verify open_pr distinguishes closed PRs and rejects tampered body markers (M3)
    chosen = req_prepare(req_candidate)
    _, output, event, env, api = req_candidate
    api.refuse_pr = True
    with pytest.raises(ValueError, match='PR creation was not confirmed'):
        request.request(clean_writer(req_candidate), output, event, env, api, sleep=lambda _: None)
    head = git(api.origin, 'rev-parse', chosen['branch'])
    tree = git(api.origin, 'rev-parse', head + '^{tree}')
    body = (output / 'maintainer-pr-body.md').read_text(encoding='utf-8')

    def make_api(existing_pr):
        class _API:
            repository = api.repository
            def call(self, path, *, method='GET', value=None):
                if path == f"actions/runs/{chosen['requestRun']}":
                    return {'id': chosen['requestRun'], 'run_attempt': 1, 'event': 'workflow_dispatch',
                            'path': '.github/workflows/release-request.yml', 'head_branch': 'main', 'head_sha': chosen['base']}
                if path.startswith('git/matching-refs/heads/'):
                    return [{'ref': f"refs/heads/{chosen['branch']}", 'object': {'sha': head}}]
                if path == f'git/commits/{head}':
                    return {'sha': head, 'parents': [{'sha': chosen['base']}], 'tree': {'sha': tree}}
                raise AssertionError(path)
            def pages(self, path):
                return [existing_pr] if path.startswith('pulls?state=all') else []
        return _API()

    closed = {'number': 88, 'state': 'closed', 'body': body,
              'head': {'ref': chosen['branch'], 'sha': head}, 'base': {'ref': 'main'}, 'html_url': 'https://example/88'}
    res = request.open_pr(chosen['requestRun'], api=make_api(closed), artifact_loader=lambda *_: output)
    assert res['status'] == 'existing-closed-request'

    tampered = {**closed, 'state': 'open', 'body': body.replace(head, '0' * 40)}
    with pytest.raises(ValueError, match='Existing PR identity differs'):
        request.open_pr(chosen['requestRun'], api=make_api(tampered), artifact_loader=lambda *_: output)


# ---------------------------------------------------------------------------
# 6. Pin parity (tool-skills) & work-media modes non-collision regression
# ---------------------------------------------------------------------------

def test_tool_skills_immutable_pin_matches_between_host_and_runtime_deps():
    root_data = tomllib.loads((ROOT / 'pyproject.toml').read_text(encoding='utf-8'))
    runtime_data = tomllib.loads((ROOT / 'amplifier_web/runtime_deps/pyproject.toml').read_text(encoding='utf-8'))

    host_reqs = [r for r in root_data['project']['dependencies'] if r.startswith('amplifier-module-tool-skills')]
    assert len(host_reqs) == 1
    match = re.match(
        r'^amplifier-module-tool-skills\s*@\s*git\+(https://github\.com/microsoft/amplifier-bundle-skills)@([a-f0-9]{40})#subdirectory=(.+)$',
        host_reqs[0],
    )
    assert match, f'Expected immutable 40-char commit pin for amplifier-module-tool-skills, got: {host_reqs[0]}'
    host_url, host_rev, host_sub = match.groups()

    rt_spec = runtime_data['tool']['uv']['sources']['amplifier-module-tool-skills']
    assert rt_spec['git'].rstrip('/') == host_url
    assert rt_spec['rev'] == host_rev
    assert rt_spec['subdirectory'] == host_sub


def test_stale_work_media_modes_seed_does_not_override_collected_modes_revision(tmp_path):
    stale_sha = '1' * 40
    fresh_sha = '2' * 40
    wheel = tmp_path / 'amplifier_unified-0.145.3-py3-none-any.whl'
    wheel.write_bytes(b'wheel-bytes')
    seed_lock = tmp_path / 'uv.lock'
    seed_lock.write_text(
        'version = 1\n\n'
        '[[package]]\n'
        'name = "amplifier-module-hooks-mode"\n'
        'version = "1.0.0"\n'
        f'source = {{ git = "https://github.com/microsoft/amplifier-bundle-modes?subdirectory=modules%2Fhooks-mode&rev={stale_sha}#{stale_sha}" }}\n',
        encoding='utf-8',
    )
    collection_path = tmp_path / 'collection.json'
    collection_path.write_text(json.dumps({
        'schema_version': 1,
        'app': {'wheel': str(wheel), 'wheel_sha256': collect_consumer_inputs.sha256(wheel)},
        'packages': [{
            'name': 'amplifier-module-hooks-mode',
            'uri': 'git+https://github.com/microsoft/amplifier-bundle-modes@main',
            'revision': fresh_sha,
            'subdirectory': 'modules/hooks-mode',
        }],
        'runtime_roots': [],
        'runtime_sources': {},
    }), encoding='utf-8')
    out = tmp_path / 'project'
    collect_consumer_inputs.prepare_project(
        collection=collection_path, seed_lock=seed_lock, output=out, bootstrap=[],
    )
    generated = tomllib.loads((out / 'pyproject.toml').read_text(encoding='utf-8'))
    overrides = generated['tool']['uv']['override-dependencies']
    assert any(f'amplifier-bundle-modes@{fresh_sha}#subdirectory=modules/hooks-mode' in item for item in overrides)
    assert not any(stale_sha in item for item in overrides)


def test_request_exits_green_on_403_with_allow_deferred_pr_and_fails_on_non_403(req_candidate):
    chosen = req_prepare(req_candidate)
    _, output, event, env, api = req_candidate
    env['GITHUB_STEP_SUMMARY'] = str(output / 'summary.md')

    # Simulate HTTP 403 policy refusal with allow_deferred_pr=True -> returns green deferred receipt.
    orig_call = api.call

    def refuse_403(path, *, method='GET', value=None):
        if path == 'pulls' and method == 'POST':
            raise ValueError('gh api failed (HTTP 403)')
        return orig_call(path, method=method, value=value)

    api.call = refuse_403
    deferred = request.request(
        clean_writer(req_candidate), output, event, env, api, sleep=lambda _: None, allow_deferred_pr=True
    )
    assert deferred['status'] == 'branch-prepared-awaiting-open-pr'
    assert deferred['branch'] == chosen['branch']
    assert (output / 'pr-creation-failure.json').is_file()
    assert json.loads((output / 'request-result.json').read_text())['status'] == 'branch-prepared-awaiting-open-pr'

    # Non-403 failures must still fail closed even when allow_deferred_pr=True.
    def refuse_500(path, *, method='GET', value=None):
        if path == 'pulls' and method == 'POST':
            raise ValueError('gh api failed (HTTP 500)')
        return orig_call(path, method=method, value=value)

    api.call = refuse_500
    with pytest.raises(ValueError, match='PR creation was not confirmed'):
        request.request(
            clean_writer(req_candidate, 'second'), output, event, env, api, sleep=lambda _: None, allow_deferred_pr=True
        )

    wf_text = (ROOT / '.github/workflows/release-request.yml').read_text(encoding='utf-8')
    assert '--allow-deferred-pr' in wf_text


def test_cut_dispatches_waits_and_opens_draft_pr_end_to_end():
    dispatched = []
    opened = []

    class FakeCutAPI:
        repository = 'microsoft/amplifier-unified'

        def __init__(self, *, conclusion='success', existing_pr=None):
            self.polls = 0
            self.conclusion = conclusion
            self.existing_pr = existing_pr

        def call(self, path, *, method='GET', value=None):
            if path.startswith('actions/workflows/release-request.yml/runs'):
                self.polls += 1
                if self.polls == 1:
                    return {'workflow_runs': [{'id': 100}]}
                return {'workflow_runs': [{'id': 101, 'status': 'in_progress', 'run_attempt': 1, 'html_url': 'https://example/runs/101'}]}
            if path == 'actions/runs/101':
                return {'id': 101, 'status': 'completed', 'conclusion': self.conclusion, 'run_attempt': 1, 'html_url': 'https://example/runs/101'}
            raise AssertionError(f'Unexpected call: {method} {path}')

        def pages(self, path):
            return [self.existing_pr] if (self.existing_pr and path.startswith('pulls?state=all')) else []

    def fake_dispatch(repo, **kwargs):
        dispatched.append((repo, kwargs))

    def fake_open_pr(run_id, *, repository, attempt, api):
        opened.append((run_id, repository, attempt))
        return {'status': 'draft-pr-created', 'pr': 'https://example/pull/42', 'number': 42, 'branch': f'codex/release-request-{run_id}'}

    # 1. Green run with deferred PR -> automatically calls open_pr.
    res = request.cut(
        version='patch',
        notes='Title\nChange 1',
        api=FakeCutAPI(conclusion='success'),
        dispatch_fn=fake_dispatch,
        open_pr_fn=fake_open_pr,
        sleep=lambda _: None,
    )
    assert res['status'] == 'draft-pr-created' and res['number'] == 42 and res['runId'] == 101
    assert opened == [(101, 'microsoft/amplifier-unified', 1)]
    assert dispatched[0][1]['delivery_mode'] == 'auto-retain-runtime'

    # 2. Failed workflow run -> stops loud without calling open_pr.
    opened.clear()
    with pytest.raises(ValueError, match="conclusion='failure'"):
        request.cut(
            version='patch',
            notes='Title\nChange 1',
            api=FakeCutAPI(conclusion='failure'),
            dispatch_fn=fake_dispatch,
            open_pr_fn=fake_open_pr,
            sleep=lambda _: None,
        )
    assert opened == []
