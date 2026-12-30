"""Regression tests for pre-PR/pre-plan runtime contract guards, branch readback retry,
and the optional Windows installed acceptance toggle in scripts/refresh_runtimes.py.
"""

import base64
import hashlib
import io
import json
import tomllib
import urllib.error
import zipfile
from email.parser import BytesParser
from pathlib import Path

import pytest
import yaml

from amplifier_web import consumer_composition as comp
from scripts import refresh_runtimes, release
from scripts import release_delivery as delivery
from scripts import release_request as request
from tests.test_release_delivery import selected as delivery_selected  # noqa: F401
from tests.test_release_request import (
    candidate as req_candidate,  # noqa: F401
)
from tests.test_release_request import (
    clean_writer,
)
from tests.test_release_request import (
    prepare as req_prepare,
)

ROOT = Path(__file__).resolve().parent.parent


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _write_contract_checkout(root: Path, *, reach=b'{"version":"0.6.4"}\n', sandbox=b'{"version":"1"}\n',
                             worker=b'[project]\nname = "worker"\n', deps=('httpx>=0.28',)):
    (root / 'pyproject.toml').write_text(
        '[project]\nname = "amplifier-unified"\nversion = "0.145.6"\n'
        'requires-python = ">=3.13"\n'
        f'dependencies = {json.dumps(list(deps))}\n',
        encoding='utf-8',
    )
    (root / 'amplifier_web/runtime_deps').mkdir(parents=True, exist_ok=True)
    (root / 'amplifier_web/runtime_deps/pyproject.toml').write_bytes(worker)
    (root / 'components').mkdir(parents=True, exist_ok=True)
    (root / 'components/reach.source.json').write_bytes(reach)
    (root / 'components/sandbox-engines.source.json').write_bytes(sandbox)


def _build_valid_application_zip(version: str, revision: str, *, requires_dist=('httpx>=0.28',),
                                 worker=b'[project]\nname = "worker"\n',
                                 reach=b'{"version":"0.6.4"}\n',
                                 sandbox=b'{"version":"1"}\n') -> bytes:
    dist_info = f'amplifier_unified-{version}.dist-info'
    meta_bytes = '\n'.join([
        'Metadata-Version: 2.3', 'Name: amplifier-unified', f'Version: {version}',
        'Requires-Python: >=3.13', *[f'Requires-Dist: {req}' for req in requires_dist], '',
    ]).encode('utf-8')
    wheel_sha = _sha256(f'wheel-{version}'.encode())
    wheel_name = f'amplifier_unified-{version}-py3-none-any.whl'
    wheel_origin = f'file:///dist/{wheel_name}'
    members = {
        f'{dist_info}/METADATA': meta_bytes,
        f'{dist_info}/direct_url.json': json.dumps({
            'url': wheel_origin, 'archive_info': {'hashes': {'sha256': wheel_sha}},
        }).encode('utf-8'),
        'amplifier_web/release-source.json': json.dumps({
            'schema': 1, 'repository': 'microsoft/amplifier-unified', 'version': version, 'revision': revision,
        }).encode('utf-8'),
        'amplifier_web/runtime_deps/pyproject.toml': worker,
        comp.REACH_SELECTION: reach,
        comp.SANDBOX_SELECTION: sandbox,
    }
    metadata = BytesParser().parsebytes(meta_bytes)
    descriptor = {
        'schemaVersion': 1, 'kind': 'amplifier-application', 'version': version, 'revision': revision,
        'wheel': {'filename': wheel_name, 'sha256': wheel_sha, 'size': 12, 'origin': wheel_origin},
        'contract': comp._contract(metadata, worker, reach, sandbox),
        'files': [
            {'path': p, 'sha256': _sha256(d), 'size': len(d), 'mode': 0o644}
            for p, d in sorted(members.items())
        ],
    }
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, 'w', compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr(comp.APPLICATION, json.dumps(descriptor, sort_keys=True))
        for p, d in sorted(members.items()):
            zf.writestr(p, d)
    return buf.getvalue()


def _make_verified_channel_fixture(tmp_path: Path, promoted_rev: str, base_contract: dict, promoted_py: str):
    public_assets = {}
    recommended = {}
    for target in ('linux-x86_64', 'darwin-aarch64'):
        manifest = {
            'version': '0.145.5', 'source': promoted_rev, 'target': target,
            'build_inputs': {
                'reach': {'selectionSha256': base_contract['reachSelectionSha256']},
                'sandbox_engines': {'selectionSha256': base_contract['sandboxEnginesSelectionSha256']},
            },
            'files': [
                {'path': comp.site_packages(target) + '/amplifier_web/runtime_deps/pyproject.toml',
                 'sha256': base_contract['workerSha256']},
            ],
        }
        m_bytes = json.dumps(manifest).encode('utf-8')
        m_url = f'{comp.RELEASE_URL}v0.145.5/amplifier-unified-0.145.5-{target}.manifest.json'
        public_assets[m_url] = m_bytes
        recipe = {
            'schemaVersion': 1, 'kind': 'amplifier-release',
            'version': '0.145.5', 'revision': promoted_rev, 'target': target, 'sequence': 130,
            'application': {'url': f'{comp.RELEASE_URL}v0.145.5/amplifier-application-0.145.5.zip', 'sha256': '1' * 64, 'size': 10},
            'runtime': {'url': f'{comp.RELEASE_URL}v0.145.5/amplifier-runtime-0.145.5-{target}.zip', 'sha256': '2' * 64, 'size': 20},
            'manifest': {'url': m_url, 'sha256': _sha256(m_bytes), 'size': len(m_bytes)},
        }
        r_bytes = json.dumps(recipe).encode('utf-8')
        r_url = f'{comp.RELEASE_URL}v0.145.5/amplifier-release-0.145.5-{target}-130.json'
        public_assets[r_url] = r_bytes
        recommended[target] = {'url': r_url, 'sha256': _sha256(r_bytes), 'size': len(r_bytes)}

    catalog = {
        'schemaVersion': 1, 'kind': 'amplifier-release-channels',
        'channels': {'recommended': recommended, 'preview': recommended, 'experimental': recommended},
    }

    class _API:
        def call(self, path):
            if path == 'contents/channels.json?ref=release-channels':
                return {'encoding': 'base64', 'content': base64.b64encode(json.dumps(catalog).encode()).decode()}
            if path == f'contents/pyproject.toml?ref={promoted_rev}':
                return {'encoding': 'base64', 'content': base64.b64encode(promoted_py.encode()).decode()}
            raise AssertionError(path)

    return _API(), public_assets


def test_check_runtime_contract_verified_catalog_normalization_retries_and_summary(tmp_path, monkeypatch):
    promoted_rev = 'a' * 40
    _write_contract_checkout(tmp_path, deps=('Pillow>=13,<14', 'httpx>=0.28'))
    base_contract = release.source_runtime_contract(tmp_path)
    promoted_py = (
        '[project]\nname = "amplifier-unified"\nversion = "0.145.5"\n'
        'requires-python = ">=3.13"\n'
        'dependencies = ["httpx >= 0.28", "pillow<14,>=13"]\n'
    )
    api, public_assets = _make_verified_channel_fixture(tmp_path, promoted_rev, base_contract, promoted_py)
    monkeypatch.setattr(
        'scripts.consumer_release_handoff.delivery_policy',
        lambda root: (('linux-x86_64', 'darwin-aarch64'), True),
    )

    transient = {'failed_once': False}
    sleeps = []

    def flaky_read(url, *, limit):
        if not transient['failed_once']:
            transient['failed_once'] = True
            raise urllib.error.URLError('transient timeout')
        return public_assets[url]

    ok = request.check_runtime_contract(tmp_path, api, delivery_mode='auto-retain-runtime', read=flaky_read, sleep=sleeps.append)
    assert ok['status'] == 'compatible'
    assert set(ok['targets']) == {'linux-x86_64', 'darwin-aarch64'}
    assert sleeps == [1]

    summary_file = tmp_path / 'step-summary.md'
    monkeypatch.setenv('GITHUB_STEP_SUMMARY', str(summary_file))
    (tmp_path / 'components/reach.source.json').write_bytes(b'{"version":"0.6.5"}\n')
    with pytest.raises(ValueError, match=r'reachSelectionSha256.*defer-for-runtime-refresh'):
        request.check_runtime_contract(tmp_path, api, delivery_mode='auto-retain-runtime', read=flaky_read)
    assert 'reachSelectionSha256' in summary_file.read_text(encoding='utf-8')

    skipped = request.check_runtime_contract(tmp_path, api, delivery_mode='defer-for-runtime-refresh', read=flaky_read)
    assert skipped['status'] == 'skipped-deferred'

    (tmp_path / 'components/reach.source.json').write_bytes(b'{"version":"0.6.4"}\n')
    _write_contract_checkout(tmp_path, deps=('Pillow>=13,<14', 'httpx>=0.28', 'newdep>=1.0'))
    with pytest.raises(ValueError, match=r'dependencies.*defer-for-runtime-refresh'):
        request.check_runtime_contract(tmp_path, api, delivery_mode='auto-retain-runtime', read=flaky_read)

    _write_contract_checkout(tmp_path, deps=('Pillow>=13,<14', 'httpx>=0.28'))
    monkeypatch.setattr(
        'scripts.consumer_release_handoff.delivery_policy',
        lambda root: (('linux-x86_64', 'darwin-aarch64', 'windows-x86_64'), True),
    )
    with pytest.raises(ValueError, match='Experimental channel targets differ'):
        request.check_runtime_contract(tmp_path, api, delivery_mode='auto-retain-runtime', read=flaky_read)


def test_runtime_contract_uses_experimental_when_recommended_lags_and_falls_back_when_empty(tmp_path, monkeypatch):
    """When recommended lags experimental with an older runtime contract, experimental is the retention basis."""
    exp_rev = 'e' * 40
    rec_rev = 'a' * 40
    _write_contract_checkout(tmp_path, reach=b'{"version":"0.6.5"}\n', deps=('httpx>=0.28',))
    new_contract = release.source_runtime_contract(tmp_path)
    exp_py = '[project]\nname = "amplifier-unified"\nversion = "0.145.6"\nrequires-python = ">=3.13"\ndependencies = ["httpx>=0.28"]\n'
    rec_py = '[project]\nname = "amplifier-unified"\nversion = "0.145.5"\nrequires-python = ">=3.13"\ndependencies = ["httpx>=0.28", "olddep>=1.0"]\n'

    public_assets = {}
    exp_entries, rec_entries = {}, {}
    for target in ('linux-x86_64', 'darwin-aarch64'):
        for ver, rev, seq, reach_sha, dest in (
            ('0.145.6', exp_rev, 131, new_contract['reachSelectionSha256'], exp_entries),
            ('0.145.5', rec_rev, 130, '0' * 64, rec_entries),
        ):
            manifest = {
                'version': ver, 'source': rev, 'target': target,
                'build_inputs': {
                    'reach': {'selectionSha256': reach_sha},
                    'sandbox_engines': {'selectionSha256': new_contract['sandboxEnginesSelectionSha256']},
                },
                'files': [{'path': comp.site_packages(target) + '/amplifier_web/runtime_deps/pyproject.toml',
                           'sha256': new_contract['workerSha256']}],
            }
            m_bytes = json.dumps(manifest).encode('utf-8')
            m_url = f'{comp.RELEASE_URL}v{ver}/amplifier-unified-{ver}-{target}.manifest.json'
            public_assets[m_url] = m_bytes
            recipe = {
                'schemaVersion': 2, 'kind': 'amplifier-release',
                'version': ver, 'revision': rev, 'target': target, 'sequence': seq,
                'application': {'url': f'{comp.RELEASE_URL}v{ver}/amplifier-application-{ver}.zip', 'sha256': '1' * 64, 'size': 10},
                'runtime': {'url': f'{comp.RELEASE_URL}v{ver}/amplifier-runtime-{ver}-{target}.zip', 'sha256': '2' * 64, 'size': 20},
                'manifest': {'url': m_url, 'sha256': _sha256(m_bytes), 'size': len(m_bytes)},
            }
            r_bytes = json.dumps(recipe).encode('utf-8')
            r_url = f'{comp.RELEASE_URL}v{ver}/amplifier-release-{ver}-{target}-{seq}.json'
            public_assets[r_url] = r_bytes
            dest[target] = {'url': r_url, 'sha256': _sha256(r_bytes), 'size': len(r_bytes)}

    catalog = {
        'schemaVersion': 1, 'kind': 'amplifier-release-channels',
        'channels': {'experimental': exp_entries, 'preview': rec_entries, 'recommended': rec_entries},
    }

    class _API:
        def call(self, path):
            if path == 'contents/channels.json?ref=release-channels':
                return {'encoding': 'base64', 'content': base64.b64encode(json.dumps(catalog).encode()).decode()}
            if path == f'contents/pyproject.toml?ref={exp_rev}':
                return {'encoding': 'base64', 'content': base64.b64encode(exp_py.encode()).decode()}
            if path == f'contents/pyproject.toml?ref={rec_rev}':
                return {'encoding': 'base64', 'content': base64.b64encode(rec_py.encode()).decode()}
            raise AssertionError(path)

    monkeypatch.setattr(
        'scripts.consumer_release_handoff.delivery_policy',
        lambda root: (('linux-x86_64', 'darwin-aarch64'), True),
    )

    # Succeeds against experimental even though recommended lags with incompatible reach + dependencies!
    ok = request.check_runtime_contract(
        tmp_path, _API(), delivery_mode='auto-retain-runtime',
        read=lambda url, *, limit: public_assets[url],
    )
    assert ok['status'] == 'compatible'
    assert ok['basisChannel'] == 'experimental'
    assert ok['targets'] == {'darwin-aarch64': '0.145.6', 'linux-x86_64': '0.145.6'}

    # If experimental is empty, falls back to recommended and catches the mismatch against recommended!
    catalog['channels']['experimental'] = {}
    with pytest.raises(ValueError, match=r'reachSelectionSha256.*defer-for-runtime-refresh'):
        request.check_runtime_contract(
            tmp_path, _API(), delivery_mode='auto-retain-runtime',
            read=lambda url, *, limit: public_assets[url],
        )


def test_check_runtime_contract_cli_resolves_repo_imports_in_bare_python(tmp_path):
    """Verify the exact workflow CLI invocation resolves amplifier_web/scripts without PYTHONPATH or site-packages."""
    import os
    import subprocess
    import sys

    plan_dir = tmp_path / 'req'
    plan_dir.mkdir()
    # Use a tiny inline wrapper running under -EBS (no site-packages, no PYTHONPATH)
    # that loads scripts/release_request.py directly and executes check_runtime_contract's import block.
    clean_env = {k: v for k, v in os.environ.items() if k not in ('PYTHONPATH', 'PYTHONHOME', 'VIRTUAL_ENV')}
    proc = subprocess.run(
        [
            sys.executable, '-I', '-B', '-S', '-c',
            ('import runpy; ns = runpy.run_path("scripts/release_request.py"); '
             'from amplifier_web import consumer_bundles, consumer_composition; '
             'from scripts.consumer_release_handoff import delivery_policy; '
             'from scripts.release_delivery import channels, read_asset; '
             'assert callable(ns["check_runtime_contract"])'),
        ],
        cwd=ROOT, env=clean_env, capture_output=True, text=True, check=False,
    )
    assert proc.returncode == 0, f'Bare-Python CLI import failed: {proc.stderr}'


def _patch_delivery_fixture(sel, targets, sample_recipe, promoted_zip, new_zip):
    new_ver = sel.identity['version']
    blobs = {
        f'{comp.RELEASE_URL}v{new_ver}/amplifier-application-{new_ver}.zip': new_zip,
        sample_recipe['application']['url']: promoted_zip,
    }
    patched_recipes = {}
    for target in targets:
        entry = sel.snapshot['catalog']['channels']['recommended'][target]
        rec = json.loads(sel.read(entry['url'], limit=1024 * 1024))
        rec['application'] = {
            'url': sample_recipe['application']['url'],
            'sha256': _sha256(promoted_zip),
            'size': len(promoted_zip),
        }
        r_bytes = json.dumps(rec).encode('utf-8')
        patched_recipes[target] = {'url': entry['url'], 'sha256': _sha256(r_bytes), 'size': len(r_bytes)}
        blobs[entry['url']] = r_bytes
    snap = json.loads(json.dumps(sel.snapshot))
    for ch in snap['catalog']['channels']:
        for target in targets:
            if target in snap['catalog']['channels'][ch]:
                snap['catalog']['channels'][ch][target] = patched_recipes[target]
    assets = dict(sel.assets)
    app_name = f'amplifier-application-{new_ver}.zip'
    assets[app_name] = {
        'name': app_name, 'state': 'uploaded',
        'browser_download_url': f'{comp.RELEASE_URL}v{new_ver}/{app_name}',
        'digest': 'sha256:' + _sha256(new_zip), 'size': len(new_zip),
    }

    def read(url, *, limit):
        return blobs[url] if url in blobs else sel.read(url, limit=limit)

    return snap, assets, read


def test_make_plan_canonical_application_contract_guard(delivery_selected):  # noqa: F811 - imported pytest fixture
    sel = delivery_selected
    targets = tuple(sel.snapshot['catalog']['channels']['recommended'].keys())
    sample_recipe = json.loads(sel.read(sel.snapshot['catalog']['channels']['recommended'][targets[0]]['url'], limit=1024 * 1024))
    prev_ver, prev_rev = sample_recipe['version'], sample_recipe['revision']
    new_ver, new_rev = sel.identity['version'], sel.identity['revision']

    promoted_zip = _build_valid_application_zip(prev_ver, prev_rev, requires_dist=('httpx>=0.28',))
    compat_zip = _build_valid_application_zip(new_ver, new_rev, requires_dist=('httpx>=0.28',))
    incompat_reach = _build_valid_application_zip(new_ver, new_rev, requires_dist=('httpx>=0.28',), reach=b'{"version":"0.6.5"}\n')
    incompat_dep = _build_valid_application_zip(new_ver, new_rev, requires_dist=('httpx>=0.28', 'newdep>=1.0'))

    snap, assets, read = _patch_delivery_fixture(sel, targets, sample_recipe, promoted_zip, compat_zip)
    plan = delivery.make_plan(sel.identity, snap, targets, assets, sequences=sel.sequences, read=read, verify_application_contract=True)
    assert plan['runtimePolicy'] == 'retain-compatible-recommended'

    snap_r, assets_r, read_r = _patch_delivery_fixture(sel, targets, sample_recipe, promoted_zip, incompat_reach)
    with pytest.raises(ValueError, match=r'canonical applicationContract differs.*reachSelectionSha256.*refresh_runtimes\.py --publication-run'):
        delivery.make_plan(sel.identity, snap_r, targets, assets_r, sequences=sel.sequences, read=read_r, verify_application_contract=True)

    snap_d, assets_d, read_d = _patch_delivery_fixture(sel, targets, sample_recipe, promoted_zip, incompat_dep)
    with pytest.raises(ValueError, match=r'canonical applicationContract differs.*requiresDist'):
        delivery.make_plan(sel.identity, snap_d, targets, assets_d, sequences=sel.sequences, read=read_d, verify_application_contract=True)

    full_cands = {
        t: {
            'repository': delivery.NATIVE_PRODUCERS[t][0], 'workflow': delivery.NATIVE_PRODUCERS[t][1],
            'runId': 9000 + i, 'attempt': 1, 'headSha': 'd' * 40,
            'artifact': {'id': 8000 + i, 'name': delivery.NATIVE_PRODUCERS[t][2], 'sha256': 'e' * 64, 'size': 100},
        }
        for i, t in enumerate(targets)
    }
    full_plan = delivery.make_plan(
        sel.identity, snap_d, targets, assets_d, sequences=sel.sequences, read=read_d,
        native_candidates=full_cands, verify_application_contract=True,
    )
    assert full_plan['runtimePolicy'] == 'selected-native-candidates'

    mixed_plan = delivery.make_plan(
        sel.identity, snap, targets, assets, sequences=sel.sequences, read=read,
        native_candidates={targets[0]: full_cands[targets[0]]}, verify_application_contract=True,
    )
    assert 'nativeCandidate' in mixed_plan['targets'][targets[0]]
    assert 'origin' in mixed_plan['targets'][targets[1]]


def test_freeze_plan_blocks_upload_on_mismatch_and_skips_reads_on_existing_plan(delivery_selected, tmp_path, monkeypatch):  # noqa: F811 - imported pytest fixture
    sel = delivery_selected
    targets = tuple(sel.snapshot['catalog']['channels']['recommended'].keys())
    sample_recipe = json.loads(sel.read(sel.snapshot['catalog']['channels']['recommended'][targets[0]]['url'], limit=1024 * 1024))
    prev_ver, prev_rev = sample_recipe['version'], sample_recipe['revision']
    new_ver, new_rev = sel.identity['version'], sel.identity['revision']

    promoted_zip = _build_valid_application_zip(prev_ver, prev_rev)
    compat_zip = _build_valid_application_zip(new_ver, new_rev)
    incompat_zip = _build_valid_application_zip(new_ver, new_rev, reach=b'{"version":"0.6.5"}\n')

    snap_bad, assets_bad, read_bad = _patch_delivery_fixture(sel, targets, sample_recipe, promoted_zip, incompat_zip)
    uploaded = []
    monkeypatch.setattr(delivery, 'git_head', lambda _: new_rev)
    monkeypatch.setattr('scripts.consumer_release_handoff.delivery_policy', lambda _: (targets, True))
    monkeypatch.setattr(delivery, 'inventory', lambda tag: assets_bad)
    monkeypatch.setattr(delivery, 'catalog_snapshot', lambda: snap_bad)
    monkeypatch.setattr(delivery, 'published_sequences', lambda recipes=None: sel.sequences)
    monkeypatch.setattr(delivery.channels, 'read_public', read_bad)
    monkeypatch.setattr(delivery.subprocess, 'run', lambda *a, **kw: uploaded.append((a, kw)))
    (tmp_path / 'pyproject.toml').write_text('[project]\nname = "amplifier-unified"\nversion = "0.145.6"\n', encoding='utf-8')
    with pytest.raises(ValueError, match='canonical applicationContract differs'):
        delivery.freeze_plan(sel.identity, tmp_path, tmp_path / 'plan.json')
    assert uploaded == []

    snap_ok, assets_ok, read_ok = _patch_delivery_fixture(sel, targets, sample_recipe, promoted_zip, compat_zip)
    existing_plan = delivery.make_plan(sel.identity, snap_ok, targets, assets_ok, sequences=sel.sequences, read=read_ok)
    frozen_raw = delivery.encoded(existing_plan)
    plan_asset = {
        'name': delivery.PLAN, 'state': 'uploaded',
        'browser_download_url': f'{comp.RELEASE_URL}v{new_ver}/{delivery.PLAN}',
        'digest': 'sha256:' + _sha256(frozen_raw), 'size': len(frozen_raw),
    }
    contract_reads = []
    monkeypatch.setattr(delivery, 'application_contract_from_asset', lambda *a, **kw: contract_reads.append(a))
    monkeypatch.setattr(delivery, 'inventory', lambda tag: {**assets_ok, delivery.PLAN: plan_asset})
    monkeypatch.setattr(delivery, 'read_plan', lambda *a, **kw: (frozen_raw, existing_plan))
    assert delivery.freeze_plan(sel.identity, tmp_path, tmp_path / 'resumed.json') == existing_plan
    assert contract_reads == []


def test_release_request_workflow_has_blocking_contract_check_before_prepare():
    wf = yaml.safe_load((ROOT / '.github/workflows/release-request.yml').read_text(encoding='utf-8'))
    steps = wf['jobs']['prepare']['steps']
    plan_idx = next(i for i, s in enumerate(steps) if s.get('id') == 'plan')
    check_idx = next(i for i, s in enumerate(steps) if 'check-runtime-contract' in str(s.get('run', '')))
    prepare_idx = next(i for i, s in enumerate(steps) if 'scripts/release.py prepare' in str(s.get('run', '')))
    assert plan_idx < check_idx < prepare_idx
    check_step = steps[check_idx]
    assert check_step.get('continue-on-error') is not True
    assert isinstance(check_step.get('timeout-minutes'), int) and check_step['timeout-minutes'] > 0


def test_request_retries_transient_none_branch_readback(req_candidate):  # noqa: F811 - imported pytest fixture
    chosen = req_prepare(req_candidate)
    _, output, event, env, api = req_candidate
    orig_call = api.call
    readback_calls = {'count': 0}
    sleeps = []

    def flaky_call(path, *, method='GET', value=None):
        if path == 'git/matching-refs/heads/' + chosen['branch']:
            res = orig_call(path, method=method, value=value)
            readback_calls['count'] += 1
            if readback_calls['count'] in (3, 4):
                return []
            return res
        return orig_call(path, method=method, value=value)

    api.call = flaky_call
    result = request.request(clean_writer(req_candidate), output, event, env, api, sleep=sleeps.append)
    assert result['status'] == 'awaiting-normal-pr-merge'
    assert sleeps == [2, 2]


def test_request_fails_fast_without_retry_on_mismatched_branch_readback_sha(req_candidate):  # noqa: F811 - imported pytest fixture
    chosen = req_prepare(req_candidate)
    _, output, event, env, api = req_candidate
    orig_call = api.call
    sleeps = []
    calls = {'count': 0}

    def mismatch_call(path, *, method='GET', value=None):
        if path == 'git/matching-refs/heads/' + chosen['branch']:
            calls['count'] += 1
            if calls['count'] <= 2:
                return orig_call(path, method=method, value=value)
            return [{'ref': 'refs/heads/' + chosen['branch'], 'object': {'sha': 'f' * 40}}]
        return orig_call(path, method=method, value=value)

    api.call = mismatch_call
    with pytest.raises(ValueError, match=r'Published branch readback differs after 1 attempt\(s\)'):
        request.request(clean_writer(req_candidate), output, event, env, api, sleep=sleeps.append)
    assert sleeps == []


def test_refresh_runtimes_windows_installed_acceptance_toggle_and_legacy_resume(tmp_path):
    parser = refresh_runtimes.build_parser()
    assert parser.parse_args(['--publication-run', '100']).windows_installed_acceptance is True
    assert parser.parse_args(['--publication-run', '100', '--no-windows-installed-acceptance']).windows_installed_acceptance is False

    pub = {'runId': 100, 'attempt': 1, 'version': '0.145.6', 'source': 'a' * 40}
    legacy_path = tmp_path / 'legacy.json'
    legacy_path.write_text(json.dumps({
        'schemaVersion': 1, 'publicationRun': 100, 'publicationAttempt': 1,
        'version': '0.145.6', 'source': 'a' * 40, 'producerSource': 'b' * 40,
        'macosDeploymentTarget': '26.0', 'skipDarwinFirstChat': True,
        'sourceOverridesSha256': '', 'unified': {}, 'signed': {}, 'delivery': {},
    }), encoding='utf-8')
    resumed = refresh_runtimes.init_or_load_state(
        legacy_path, pub, producer_source='b' * 40,
        macos_target='26.0', skip_darwin_first_chat=True, windows_installed_acceptance=True,
    )
    assert resumed['windowsInstalledAcceptance'] is True
    with pytest.raises(ValueError, match='windowsInstalledAcceptance'):
        refresh_runtimes.init_or_load_state(
            legacy_path, pub, producer_source='b' * 40,
            macos_target='26.0', skip_darwin_first_chat=True, windows_installed_acceptance=False,
        )

    state_path = tmp_path / 'state.json'
    state = refresh_runtimes.init_or_load_state(
        state_path, pub, producer_source='b' * 40,
        macos_target='26.0', skip_darwin_first_chat=True, windows_installed_acceptance=False,
    )
    with pytest.raises(ValueError, match='windowsInstalledAcceptance'):
        refresh_runtimes.init_or_load_state(
            state_path, pub, producer_source='b' * 40,
            macos_target='26.0', skip_darwin_first_chat=True, windows_installed_acceptance=True,
        )

    dispatched = {}
    seq = iter(range(501, 510))

    def fake_dispatch(repo, wf, fields, *, ref='main'):
        rid = next(seq)
        dispatched[fields['target']] = dict(fields)
        return rid

    refresh_runtimes._dispatch_missing_unified(
        state, state_path, pub, producer_source='b' * 40,
        macos_target='26.0', skip_darwin_first_chat=True, overrides_text='',
        windows_installed_acceptance=False, dispatch_fn=fake_dispatch,
        api_json=lambda path: {'workflow_runs': []} if '/runs?' in path
        else {'id': int(path.rsplit('/', 1)[-1]), 'run_attempt': 1, 'head_sha': 'b' * 40},
        sleep=lambda _: None,
    )
    assert dispatched['windows-x86_64']['windows_installed_acceptance'] == 'false'
    assert 'windows_installed_acceptance' not in dispatched['windows-aarch64']
    assert 'windows_installed_acceptance' not in dispatched['linux-x86_64']


def _init_release_repo(root: Path, *, deps: tuple[str, ...]) -> None:
    import shutil
    import subprocess

    def git(*args: str) -> None:
        subprocess.run(['git', *args], cwd=root, check=True, capture_output=True)

    _write_contract_checkout(root, deps=deps)
    pyproject = (root / 'pyproject.toml').read_text(encoding='utf-8')
    (root / 'pyproject.toml').write_text(
        pyproject
        + '\n[tool.amplifier.release]\nnative_delivery = true\nruntime_refresh = {}\n',
        encoding='utf-8',
    )
    (root / 'amplifier_web/__init__.py').write_text('__version__ = "0.145.6"\n', encoding='utf-8')
    shutil.copy2(ROOT / 'amplifier_web/release_notes.py', root / 'amplifier_web/release_notes.py')
    (root / 'amplifier_web/release-notes.json').write_text(
        json.dumps({'schemaVersion': 1, 'releases': [{'version': '0.145.6', 'date': '2026-12-17', 'title': 'Prior', 'changes': ['prior']}]}, indent=2) + '\n',
        encoding='utf-8',
    )
    (root / 'uv.lock').write_text(
        'version = 1\n\n[[package]]\nname = "amplifier-unified"\nversion = "0.145.6"\nsource = { editable = "." }\n',
        encoding='utf-8',
    )
    (root / 'amplifier_web/static').mkdir(parents=True, exist_ok=True)
    (root / 'amplifier_web/static/build.json').write_text(json.dumps({'version': '0.145.6'}) + '\n', encoding='utf-8')
    (root / 'components/web-client.source.json').write_text(json.dumps({'schemaVersion': 1}) + '\n', encoding='utf-8')
    (root / 'tests/web').mkdir(parents=True, exist_ok=True)
    (root / 'tests/web/package.json').write_text('{}\n', encoding='utf-8')
    (root / 'scripts').mkdir(parents=True, exist_ok=True)
    (root / 'scripts/web_client_build.py').write_text('\n', encoding='utf-8')
    git('init')
    git('config', 'user.email', 'test@example.com')
    git('config', 'user.name', 'Test')
    git('add', '.')
    git('commit', '-m', 'v0.145.6')
    git('tag', 'v0.145.6')


def test_release_prepare_auto_detects_runtime_contract_changes_against_previous_tag(tmp_path, monkeypatch):
    monkeypatch.setattr(release.public_client_guard, 'source', lambda *a, **kw: None)
    _init_release_repo(tmp_path, deps=('Pillow>=13,<14', 'httpx>=0.28'))
    notes = tmp_path / 'notes.json'
    notes.write_text(json.dumps({'version': '0.145.7', 'title': 'Next', 'changes': ['change']}), encoding='utf-8')

    # 1. Unchanged runtime contract -> runtime_refresh stays empty.
    unchanged = release.prepare(tmp_path, '0.145.7', notes, build=False)
    assert 'runtimeRefresh' not in unchanged
    assert release.runtime_refresh_required((tmp_path / 'pyproject.toml').read_text(encoding='utf-8'), '0.145.7') is False

    # 2. Mutate pyproject dependencies relative to v0.145.6 -> prepare auto-marks runtime_refresh without flag.
    repo2 = tmp_path / 'changed'
    repo2.mkdir()
    _init_release_repo(repo2, deps=('Pillow>=13,<14', 'httpx>=0.28'))
    py = (repo2 / 'pyproject.toml').read_text(encoding='utf-8')
    (repo2 / 'pyproject.toml').write_text(py.replace('httpx>=0.28', 'httpx>=0.28", "newdep>=1.0'), encoding='utf-8')
    notes2 = repo2 / 'notes.json'
    notes2.write_text(json.dumps({'version': '0.145.7', 'title': 'Next', 'changes': ['dep bump']}), encoding='utf-8')

    detected = release.prepare(repo2, '0.145.7', notes2, build=False)
    assert detected['runtimeRefresh']['required'] is True
    assert detected['runtimeRefresh']['autoDetected'] is True
    assert detected['runtimeRefresh']['comparedTo'] == 'v0.145.6'
    assert any('dependencies' in reason for reason in detected['runtimeRefresh']['reasons'])
    assert release.runtime_refresh_required((repo2 / 'pyproject.toml').read_text(encoding='utf-8'), '0.145.7') is True
    assert any('refresh_runtimes.py' in step for step in detected['nextSteps'])


def test_windows_media_worker_contract_requires_fresh_runtime(tmp_path):
    """Even unchanged main-tracking host requirements cannot reuse a pre-media worker."""
    worker = (ROOT / 'amplifier_web/runtime_deps/pyproject.toml').read_bytes()
    version = tomllib.loads(worker.decode('utf-8'))['project']['version']
    old_worker = worker.replace(f'version = "{version}"'.encode(), b'version = "0.1.1"', 1)
    assert old_worker != worker
    _write_contract_checkout(tmp_path, worker=old_worker)
    promoted = release.source_runtime_contract(tmp_path)
    (tmp_path / 'amplifier_web/runtime_deps/pyproject.toml').write_bytes(worker)
    current = release.source_runtime_contract(tmp_path)
    assert current['workerSha256'] == _sha256(worker)
    assert current['workerSha256'] != promoted['workerSha256']
    assert release.runtime_contract_mismatches(current, promoted) == [
        'workerSha256 (amplifier_web/runtime_deps/pyproject.toml)']


def test_python_support_download_retries_transient_network_errors_only(tmp_path, monkeypatch):
    import hashlib
    import io
    import urllib.error

    from scripts.package_consumer_host import python_support as load_python_support

    python_support = load_python_support()

    body = b'pinned-python-archive-bytes'
    asset = {
        'filename': 'cpython-test.tar.gz',
        'url': 'https://example.invalid/cpython-test.tar.gz',
        'sha256': hashlib.sha256(body).hexdigest(),
        'size': len(body),
    }
    calls = []
    sleeps = []

    def flaky_open(request, timeout=120):
        calls.append(request.full_url)
        if len(calls) < 3:
            raise urllib.error.URLError('transient timeout')
        return io.BytesIO(body)

    monkeypatch.setattr(python_support.urllib.request, 'urlopen', flaky_open)
    out = python_support.download(asset, tmp_path / 'cache', attempts=3, backoff=1.0, sleep=sleeps.append)
    assert out.read_bytes() == body
    assert len(calls) == 3
    assert sleeps == [1.0, 2.0]

    # Checksum mismatch must fail immediately without retrying.
    bad_calls = []

    def bad_body(request, timeout=120):
        bad_calls.append(request.full_url)
        return io.BytesIO(b'corrupted-bytes')

    monkeypatch.setattr(python_support.urllib.request, 'urlopen', bad_body)
    with pytest.raises(ValueError, match='checksum mismatch'):
        python_support.download(asset, tmp_path / 'cache-bad', attempts=3, backoff=1.0, sleep=sleeps.append)
    assert len(bad_calls) == 1


def test_materialize_uv_retry_recovers_after_transient_subprocess_failure(tmp_path, monkeypatch):
    import subprocess

    from scripts import materialize_consumer_inputs as mat

    calls = []
    sleeps = []

    def flaky_run(cmd, **kwargs):
        calls.append(list(cmd))
        if len(calls) < 2:
            raise subprocess.CalledProcessError(1, cmd)
        return subprocess.CompletedProcess(cmd, 0)

    monkeypatch.setattr(mat.subprocess, 'run', flaky_run)
    result = mat._run_uv_with_retry(['uv', 'sync'], cwd=tmp_path, env={}, attempts=3, backoff=2.0, sleep=sleeps.append)
    assert result.returncode == 0
    assert len(calls) == 2
    assert sleeps == [2.0]
