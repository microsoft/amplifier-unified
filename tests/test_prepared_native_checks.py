"""Cheap controls for the ordinary native suite; no Docker/native dependencies."""
import json
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace
import xml.etree.ElementTree as ET

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'scripts'))


def test_prepared_suite_is_one_ordinary_manual_job():
    import yaml
    value = yaml.safe_load((ROOT / '.github/workflows/python-checks.yml').read_text())
    events = value.get('on', value.get(True))
    assert 'prepared-runtime-native' in events['workflow_dispatch']['inputs']['suite']['options']
    assert 'pull_request' not in events
    job = value['jobs']['prepared-runtime-native']
    assert 'workflow_dispatch' in job['if'] and job['permissions'] == {'contents': 'read', 'actions': 'read'}
    assert all('secrets.' not in str(s) for s in job['steps'])
    checkouts = [s for s in job['steps'] if s.get('uses', '').startswith('actions/checkout@')]
    assert all(s['with']['persist-credentials'] is False for s in checkouts)
    assert any(s.get('if') == 'always()' and s.get('uses', '').startswith('actions/upload-artifact@') for s in job['steps'])
    assert "inputs.suite != 'prepared-runtime-native'" in value['jobs']['python']['if']
    assert not (ROOT / '.github/workflows/prepared-runtime-native.yml').exists()
    assert not list((ROOT / 'scripts').glob('candidate_native_*.py'))
    assert 'registered.json' not in (ROOT / 'tests/test_prepared_preset_native.py').read_text()
    driver = (ROOT / 'scripts/fresh_cleanup_native_checks.py').read_text()
    # Selection remains a pre-effect snapshot; the terminal result must not
    # inherit its initial unrun label after the exact case guard succeeds.
    assert "'native': 'unrun'" in driver and "'native': 'passed'" in driver
    assert driver.index('count = verify_cases(') < driver.index("'native': 'passed'")


@pytest.mark.parametrize('suite, filename, case', [
    ('gemini-media-native', 'test_gemini_media_dtu_native.py', 'test_gemini_media_in_independent_prepared_guest'),
    ('runtime-isolation-native', 'test_runtime_isolation_dtu_native.py', 'test_runtime_isolation_in_independent_prepared_guest'),
])
def test_source_suite_uses_same_manual_hosted_runner_and_one_guest_case(suite, filename, case):
    import yaml
    from fresh_cleanup_native_checks import SUITES
    value = yaml.safe_load((ROOT / '.github/workflows/python-checks.yml').read_text())
    events = value.get('on', value.get(True))
    assert suite in events['workflow_dispatch']['inputs']['suite']['options']
    job = value['jobs']['prepared-runtime-native']
    assert "inputs.suite == '" + suite + "'" in job['if']
    assert job['runs-on'] == 'ubuntu-24.04'
    assert job['env']['CHECK_SUITE'] == '${{ inputs.suite }}'
    assert "inputs.suite != '" + suite + "'" in value['jobs']['python']['if']
    assert SUITES[suite] == (filename, [case])
    driver = (ROOT / 'scripts/fresh_cleanup_native_checks.py').read_text()
    assert "RUNNER_ENVIRONMENT') == 'github-hosted'" in driver
    assert driver.index("daemon != 'ea270c64") < driver.index("run(['docker', 'pull'")
    assert suite not in [k for k in value['jobs'] if k != 'prepared-runtime-native']


def test_isolation_reuses_original_stamp_and_checks_current_product_bytes():
    import ast
    driver = (ROOT / 'scripts/fresh_cleanup_native_checks.py').read_text()
    assert "assert os.environ.get('CANDIDATE_REF') and source != ROOT" in driver
    assert "'stage-source'" not in driver and 'application_inputs(' not in driver
    assert 'changed <= allowed' in driver and "tree(original_source), tree(source)" in driver
    assert "origin.read_bytes() == package.read(name)" in driver
    assert "'revision': revision, 'version': declaration['project']['version']" in driver
    assert "installed['wheelSha256'] == reuse['files'][wheel_name]['sha256']" in driver
    assert "if not reuse:" in driver and 'wheel, requirements = reuse_application(source, output)' in driver
    probe = (ROOT / 'tests/fixtures/runtime_isolation_dtu_probe.py').read_text()
    assert "selected['candidate'] == contract['source']['sourceHead']" in probe
    assert "archive.read(member) == (ROOT / member).read_bytes()" in probe
    assert "assert 'composition' not in manifest" in probe
    assert "from package_consumer_host import build" in probe
    assert "from package_consumer_archive import seal" in probe
    assert "sandbox_engine_prefix=engines['prefix']" in probe
    assert "sandbox_engine_receipt=engines['receipt']" in probe
    assert "validate_bundle(engines['reference'], expected_sha256=engines['sha256'])" in probe
    assert "def compose_candidates(" not in probe and "def legacy_composed_main(" not in probe
    assert "'--frozen'" in probe and "'actual-collector-graph.json'" in probe
    native = (ROOT / 'tests/fixtures/runtime_isolation_packaged.py').read_text()
    assert "consumer_updates.stage_candidate" in native and "run=run" not in native
    assert "monkeypatch" not in probe
    assert not any(isinstance(node, ast.Attribute) and node.attr == 'prefix'
                   and isinstance(node.ctx, ast.Store) for node in ast.walk(ast.parse(probe)))


def test_complete_zip_authored_inputs_do_not_contain_self_referential_candidate():
    import re
    from packaging.requirements import Requirement
    from collect_consumer_inputs import validate_overrides, source_parts
    path = ROOT / 'tests/fixtures/runtime_isolation_inputs.json'
    value = json.loads(path.read_bytes())
    assert set(value) == {'schema', 'baseline', 'sources', 'packages', 'bootstrap', 'engines',
                          'nativeReuse', 'nativeRebuild'}
    assert value['schema'] == 1
    assert value['baseline'] == 'd8d8f638b4b6443d276f34a8b9563c4cdfb62937'
    rows = validate_overrides(value['sources'])
    assert rows['git+https://github.com/microsoft/amplifier-module-provider-gemini@main']['revision'] == (
        '8aa7e5abd87d075f45b47e9a87f1c5de123765eb')
    for name, raw in value['packages'].items():
        requirement = Requirement(raw)
        assert requirement.name == name
        if requirement.url:
            assert re.fullmatch('[a-f0-9]{40}', source_parts(requirement.url)[2])
        else:
            assert re.fullmatch(r'==[A-Za-z0-9.+]+', str(requirement.specifier))
    assert 'amplifier-module-provider-copilot' not in value['packages']
    assert 'amplifier-module-provider-github-copilot' in value['packages']
    assert not any(name in rows for name in (
        'git+https://github.com/microsoft/amplifier-module-provider-ollama@main',
        'git+https://github.com/microsoft/amplifier-module-provider-vllm@main',
        'git+https://github.com/microsoft/amplifier-module-provider-chat-completions@main'))
    driver = (ROOT / 'scripts/fresh_cleanup_native_checks.py').read_text()
    assert "contract = source / 'tests/fixtures/runtime_isolation_inputs.json'" in driver
    assert 'RUNTIME_ISOLATION_INPUTS' not in driver


def test_complete_zip_engine_reuse_keeps_original_selection_and_producer_receipt():
    import hashlib
    from amplifier_web.consumer_composition import validate_recipe
    value = json.loads((ROOT / 'tests/fixtures/runtime_isolation_inputs.json').read_bytes())['engines']
    recipe = validate_recipe(value['recipe'], target='linux-x86_64')
    assert recipe['sequence'] == 71 and recipe['schemaVersion'] == 2
    assert recipe['manifest']['sha256'] == '4cf630e32e08ae9e69bab40314f9e2506d028eb78bcb0729c4897a65a3071f8a'
    assert value['selectionSha256'] == hashlib.sha256((ROOT / 'components/sandbox-engines.source.json').read_bytes()).hexdigest()
    assert value['receipt'] == {'sha256': '8f9d0586db6b6e8299690bd7e39778c76c1e532d446804159c306631d5e89350',
                                'size': 44327}
    probe = (ROOT / 'tests/fixtures/runtime_isolation_dtu_probe.py').read_text()
    assert 'build_sandbox_engines.py' not in probe  # No needless fresh engine build.
    assert "assert 'composition' in manifest" in probe  # Reference remains composed.


def test_complete_zip_native_requires_real_qualification_and_namespace():
    probe = (ROOT / 'tests/fixtures/runtime_isolation_packaged.py').read_text()
    assert 'await freeze(updater, old, project' in probe
    assert 'await updater.validate(receipt, old)' in probe
    assert probe.count('app.update_manager = UpdateManager(app)') == 2
    assert 'allow_prepare=False' in probe
    assert 'consumer_linux_network.py' in probe
    assert 'await manager.control(session["id"], "execution.pause"' in probe
    assert 'await manager.control(session["id"], "execution.release"' in probe
    assert 'inference.entered.is_set()' in probe
    assert 'saved["envelope"]["generation"]["id"] == generation_id' in probe
    assert 'report["sendAck"].get("inputId") == input_id' in probe
    assert 'Negative failed before intended worker preparation' in probe
    assert 'Unknown executable failed for another reason' in probe
    assert 'Selected provider failed for another reason' in probe
    assert 'def native_start(' not in probe and 'retained fixture lock' not in probe
    # Preserve the maintained independently-tested provenance oracle.
    assert 'def verify_provider_provenance(' in probe and 'def provenance_summary(' in probe


def test_complete_zip_baseline_uses_exact_source_and_its_own_observed_graph():
    driver = (ROOT / 'scripts/fresh_cleanup_native_checks.py').read_text()
    assert "git(original_source, 'rev-parse', 'HEAD') == revision" in driver
    native = (ROOT / 'tests/test_runtime_isolation_dtu_native.py').read_text()
    assert "handoff['applications']['baseline']['revision'] == contract['baseline']" in native
    # Original producer evidence remains the source of the baseline graph;
    # this native repair does not rebuild or reclassify that original run.
    probe = (ROOT / 'tests/fixtures/runtime_isolation_dtu_probe.py').read_text()
    assert "capture_collector(baseline, python, 'baseline-collector-graph')" in probe
    assert "shutil.copyfile(collector_project_path / 'uv.lock', folder / 'runtime-seed.lock')" in probe
    assert "'sharedSeedSha256': digest(shared_seed)" in probe
    assert "'closure/consumer-inputs.json'" in probe and "'inputs/uv.lock'" in probe
    assert 'test_four_included_sources_have_their_installed_commits_and_no_missing_environment' in probe


def test_complete_zip_sequential_handoff_never_exports_a_qualified_home():
    probe = (ROOT / 'tests/fixtures/runtime_isolation_dtu_probe.py').read_text()
    native = (ROOT / 'tests/fixtures/runtime_isolation_packaged.py').read_text()
    test = (ROOT / 'tests/test_runtime_isolation_dtu_native.py').read_text()
    shared = (ROOT / 'tests/test_gemini_media_dtu_native.py').read_text()
    driver = (ROOT / 'scripts/fresh_cleanup_native_checks.py').read_text()
    assert 'stage_candidate' not in probe and 'unshare' not in probe
    assert "'containsQualifiedHome': False" in probe and "def export_portable(" in probe
    assert test.index('comparison, retired, inputs = reused_portable(') < test.index("--hosted-inputs")
    assert test.index("assert retired['cleanupComplete']") < test.index("comparison = import_portable(")
    assert "dependencies['complete'] is True and not dependencies['candidates'] and not dependencies['protectedIds']" in test
    assert 'portable_handoff=False' in shared  # Existing Gemini behavior is default.
    assert 'if not portable_handoff:' in shared
    assert '"sudo", "-n", "unshare", "--net"' in native
    assert '"setpriv", "--reuid", str(os.getuid())' in native
    assert '"--init-groups", "--no-new-privs"' in native
    assert '"--map-current-user"' not in native
    assert driver.index("'--namespace-preflight'") < driver.index("prefix = root / 'installed'")
    assert 'Original DTU has not fully retired' in native
    assert 'def retention_budget(' in probe and "'limitBytes': 4 * 1024**3" in probe
    workflow = (ROOT / '.github/workflows/python-checks.yml').read_text()
    assert "inputs.suite == 'runtime-isolation-native' && 90 || 50" in workflow


def test_complete_zip_build_caches_use_workspace_disk(tmp_path, monkeypatch):
    import runpy
    helper = runpy.run_path(str(ROOT / 'tests/fixtures/runtime_isolation_dtu_probe.py'))
    work, output = tmp_path / 'work', tmp_path / 'output'
    work.mkdir(); output.mkdir()
    function = helper['build_cache_environment']
    monkeypatch.setitem(function.__globals__, 'WORK', work)
    monkeypatch.setitem(function.__globals__, 'OUT', output)
    for name in ('HOME', 'XDG_CACHE_HOME', 'UV_CACHE_DIR', 'PIP_CACHE_DIR'):
        monkeypatch.setenv(name, '/tmp/old-cache')
    monkeypatch.setenv('TMPDIR', str(work))
    function()
    from materialize_consumer_inputs import build_environment
    clean = build_environment()
    assert clean['HOME'] == str(work / 'build-home')
    assert clean['XDG_CACHE_HOME'] == str(work / 'cache')
    assert 'UV_CACHE_DIR' not in clean  # The producer uses the retained XDG base.
    record = json.loads((output / 'build-cache-environment.json').read_bytes())
    assert record['UV_CACHE_DIR'] == str(work / 'cache/uv')
    assert record['PIP_CACHE_DIR'] == str(work / 'cache/pip')


def test_complete_zip_cold_skill_case_reads_through_actual_worker_not_direct_qualification():
    import ast
    probe = (ROOT / 'tests/fixtures/runtime_isolation_packaged.py').read_text()
    tree = ast.parse(probe)
    function = next(node for node in tree.body if isinstance(node, ast.AsyncFunctionDef)
                    and node.name == 'cold_skill_case')
    body = ast.get_source_segment(probe, function)
    assert 'require(not store.exists()' in body
    assert 'sourceStoreExistedBefore=False' in body
    assert body.index('require(not store.exists()') < body.index('await manager.start(session, emit)')
    assert 'GIT_CONFIG_KEY_0="url."' in body
    assert 'await manager.control(session["id"], "catalog.inspect")' in body
    assert 'await manager.control(session["id"], "tool.invoke"' in body
    assert '"name": "load_skill", "arguments": arguments' in body
    assert 'jsonschema.validate(arguments, tool["inputSchema"])' in body
    assert 'report["firstRead"] = await read_skill()' in body
    assert 'report["afterAuthoredEditRead"] = await read_skill()' in body
    assert 'Path(output["skill_directory"]) == expected_directory' in body
    assert 'content_bindings(binding["content"], home=home, identity=row["runtime_id"])' in body
    assert 'selected_runtime.admit(skill_uri, base_path=workspace, purpose="package")' in body
    assert 'except SourceResolutionDenied' in body
    assert 'qualify_content(' not in body and 'allow_prepare' not in body
    assert 'payloadAndOldReceiptsUnchanged' in body
    assert '"cold-skill", "candidate", None' in probe


@pytest.mark.parametrize('fault', ['terminal', 'frame', 'module', 'instance', 'stage'])
def test_complete_zip_selected_provider_refusal_checks_its_actual_terminal_boundary(fault):
    import runpy
    helper = runpy.run_path(str(ROOT / 'tests/fixtures/runtime_isolation_packaged.py'))
    failure = {'errorType': 'ProviderUnavailable', 'message': 'provider-gemini (broken): unavailable',
               'frames': [{'file': '/product/provider_isolation.py', 'function': 'require_selected'}]}
    failures = [{'module': 'provider-gemini', 'instance_id': 'broken',
                 'reason_code': 'provider_preparation_failed',
                 'diagnostic': {'stage': 'preparation', 'category': 'unknown'}}]
    diagnostic = lambda: json.dumps({'failure': json.dumps(failure)})
    helper['selected_provider_unavailable'](failures, diagnostic())
    if fault == 'terminal':
        failure['errorType'] = 'ValueError'
    elif fault == 'frame':
        failure['frames'][0]['function'] = 'unrelated'
    elif fault == 'module':
        failures[0]['module'] = 'provider-openai'
    elif fault == 'instance':
        failures[0]['instance_id'] = 'healthy'
    else:
        failures[0]['diagnostic']['stage'] = 'mount'
    with pytest.raises(AssertionError):
        helper['selected_provider_unavailable'](failures, diagnostic())
    text = (ROOT / 'tests/fixtures/runtime_isolation_packaged.py').read_text()
    assert 'runtime.admit(injected, base_path=workspace, purpose="package")' in text
    assert 'not reconstruction of worker preparation cause' in text


def test_complete_zip_cancellation_and_receipt_export_keep_unsettled_ownership_red():
    probe = (ROOT / 'tests/fixtures/runtime_isolation_packaged.py').read_text()
    test = (ROOT / 'tests/test_runtime_isolation_dtu_native.py').read_text()
    assert 'loop.add_signal_handler(signal.SIGTERM, cancel_once)' in probe
    assert 'task.cancel()' in probe
    assert 'run_async_owned(prepare_old(' in probe and 'run_async_owned(finish_old(' in probe
    assert 'start_new_session=True' in probe and 'start_new_session=True' in test
    assert '"descendantsSettled": False' in probe and "'descendantsSettled': False" in test
    assert 'signal.SIGTERM, 45' in probe and 'signal.SIGKILL, 10' in probe
    assert 'os.killpg(child.pid, signum)' in probe
    assert 'root.rglob("*-custody.json")' in probe
    assert "export_native_receipts(native_root, evidence)" in test
    for name in ('runtime-installed.json', 'runtime.toml', 'runtime.lock', 'runtime-project.json',
                 'profiles-qualified.json', 'validated.json', 'runtime-sources.json',
                 'profile-characteristics.json', 'receipt-export.json'):
        assert name in test
    assert 'originalSnapshotMatched' in test and 'Source receipt changed while exporting' in test


def test_complete_zip_exports_original_old_receipt_bytes_without_a_venv(tmp_path):
    from test_runtime_isolation_dtu_native import export_native_receipts
    import hashlib
    import tarfile
    root, output = tmp_path / 'native', tmp_path / 'evidence'
    root.mkdir(); output.mkdir()
    collector = root / 'collector'; collector.mkdir()
    for name in ('pyproject.toml', 'uv.lock', 'resolution.json'):
        (collector / name).write_text('fixture\n')
    generation = 'a' * 32
    receipt = root / 'home/updates/releases' / generation
    receipt.mkdir(parents=True)
    expected = {}
    for name in ('runtime-installed.json', 'runtime.toml', 'runtime.lock',
                 'runtime-project.json', 'profiles-qualified.json', 'validated.json',
                 'foundation/cache/.source-bindings/original.json'):
        raw = (name + '\n').encode()
        (receipt / name).parent.mkdir(parents=True, exist_ok=True)
        (receipt / name).write_bytes(raw)
        expected[name] = {'sha256': hashlib.sha256(raw).hexdigest(), 'size': len(raw)}
    (root / 'old-ready.json').write_text(json.dumps({
        'parentGeneration': generation, 'generation': generation, 'receipts': {str(receipt): expected}}))
    (receipt / 'unlisted-secret.txt').write_text('must not export')
    export_native_receipts(root, output)
    exported = json.loads((output / 'receipt-export.json').read_bytes())
    assert exported['complete']
    with tarfile.open(output / exported['archive']['name']) as archive:
        assert set(archive.getnames()) == set(exported['files'])
        for name in expected:
            relative = 'home/updates/releases/' + generation + '/' + name
            assert archive.extractfile(relative).read() == (receipt / name).read_bytes()
            assert exported['files'][relative]['originalSnapshotMatched']
        assert not any('unlisted-secret' in name or '.venv' in name for name in archive.getnames())
    assert exported['archive']['sha256'] == hashlib.sha256((output / 'receipts.tar').read_bytes()).hexdigest()


def test_native_final_location_respects_the_real_socket_budget():
    from test_runtime_isolation_dtu_native import native_location
    root = Path('/home/runner/work/_temp/unified-prepared-native')
    result = native_location(root, '48872092550')
    assert result == root.parent / 'n48872092550'
    with pytest.raises(AssertionError):
        native_location(Path('/' + 'x' * 100) / 'native', '1')
    with pytest.raises(AssertionError):
        native_location(root, '../other')


def test_complete_zip_reuse_download_is_fixed_and_token_does_not_cross_to_native():
    import yaml
    value = yaml.safe_load((ROOT / '.github/workflows/python-checks.yml').read_text())
    job = value['jobs']['prepared-runtime-native']
    downloads = [s for s in job['steps'] if s.get('uses', '').startswith('actions/download-artifact@')]
    download, = downloads
    reuse = json.loads((ROOT / 'tests/fixtures/runtime_isolation_inputs.json').read_bytes())['nativeReuse']
    assert download['if'] == "inputs.suite == 'runtime-isolation-native'"
    assert download['with'] == {
        'repository': 'microsoft/amplifier-unified', 'run-id': reuse['run'], 'name': reuse['name'],
        'path': '${{ runner.temp }}/runtime-isolation-original', 'github-token': '${{ github.token }}'}
    assert reuse['run'] == 48864245270 and reuse['attempt'] == 1 and reuse['artifact'] == 16566370230
    assert reuse['originalRunConclusion'] == 'failure'
    assert reuse['applicationRevision'] == 'ba53b525d5c46beb004cf992d729313cff142dac'
    assert reuse['originalZipSha256'] == '8156d5cabd30e52b5921288287fc638c560a87efddf225a58681c03189f8b559'
    backend, = [s for s in job['steps'] if s.get('with', {}).get('repository') ==
                'microsoft/amplifier-smart-tool-digital-twin-universe']
    assert backend['if'] == "inputs.suite != 'runtime-isolation-native'"
    driver = (ROOT / 'scripts/fresh_cleanup_native_checks.py').read_text()
    assert "'GH_TOKEN', 'GITHUB_TOKEN'" in driver
    assert "str(ROOT / 'tests/test_prepared_native_checks.py')" in driver
    assert driver.index("'harness-source.xml'") < driver.index("with (output / 'pytest.log')")
    native = (ROOT / 'tests/test_runtime_isolation_dtu_native.py').read_text()
    assert 'run_in_independent_prepared_guest(' not in native
    assert "'--harness-source-witness'" in native
    assert "retired['absence']['observation']['admissionSettled']" in native


def rebuild_helper():
    import runpy
    return runpy.run_path(str(ROOT / 'tests/fixtures/runtime_isolation_rebuild.py'))


def test_new_application_has_a_separate_producer_not_a_weakened_original_guard():
    import ast
    helper = rebuild_helper()
    policy = json.loads((ROOT / 'tests/fixtures/runtime_isolation_inputs.json').read_bytes())['nativeRebuild']
    assert policy == {
        'kind': helper['KIND'], 'purpose': 'qualification',
        'reviewedRuntimeRevision': helper['REVIEWED'],
        'runtimeBeforeSha256': helper['BEFORE'], 'runtimeAfterSha256': helper['AFTER'],
        'runtimeRootsSha256': helper['ROOTS'],
    }
    driver = (ROOT / 'scripts/fresh_cleanup_native_checks.py').read_text()
    tree = ast.parse(driver)
    original = ast.get_source_segment(driver, next(n for n in tree.body
        if isinstance(n, ast.FunctionDef) and n.name == 'reuse_application'))
    assert 'changed <= allowed' in original and "'nativeRebuild'" not in original
    assert "'amplifier_web/runtime.py'" not in original
    assert 'if rebuild:' in driver and 'from runtime_isolation_rebuild import prepare' in driver
    producer = (ROOT / 'tests/fixtures/runtime_isolation_rebuild.py').read_text()
    assert 'from package_consumer_host import build' in producer
    assert 'from package_consumer_archive import seal' in producer
    assert 'composition_application=' not in producer and 'runtime_output=' not in producer
    assert 'from materialize_consumer_inputs import acquire_checkout, binding_inputs' in producer
    assert 'materialize(' not in producer and 'build_git_wheel(' not in producer
    assert 'build_sandbox_engines' not in producer
    assert 'stage_source(source, "microsoft/amplifier-unified"' in producer
    assert '"hatchling==1.33.0\\n"' in producer
    assert 'snapshots(manifest) == snapshots(original_manifest)' in producer
    assert helper['HARNESS'] == (
        'tests/fixtures/runtime_isolation_packaged.py', 'tests/fixtures/consumer_first_chat.py',
        'tests/fixtures/consumer_linux_network.py', 'tests/fixtures/native_openai_transport.py')
    assert helper['SOURCE_TESTS'] == (
        'tests/test_consumer_runtime.py', 'tests/test_consumer_channel_runtime.py',
        'tests/test_host_config.py', 'tests/test_prepared_native_checks.py',
        'tests/test_native_openai_transport.py')


def cache_matrix_xml(helper, *, failures):
    suite = ET.Element('testsuites')
    for kind in ('bundle', 'skill'):
        for selection in ('pointer', 'worker-environment'):
            for composed in ('False', 'True'):
                name = helper['MATRIX'] + f'[{kind}-{selection}-{composed}]'
                case = ET.SubElement(suite, 'testcase', name=name, classname='test_consumer_runtime')
                if failures:
                    node = ET.SubElement(case, 'failure', message='AssertionError')
                    node.text = name + '\n> assert acquired == [(uri, home / "foundation/cache")]\nE AssertionError'
    return suite


@pytest.mark.parametrize('fault', ['none', 'pass', 'error', 'skip', 'missing', 'duplicate',
                                  'wrong-assertion', 'wrong-frame', 'exit'])
def test_new_candidate_baseline_records_actual_eight_cause_matched_assertions(fault):
    helper = rebuild_helper()
    suite = cache_matrix_xml(helper, failures=True)
    case = suite.find('testcase')
    if fault == 'pass':
        case.remove(case.find('failure'))
    elif fault in ('error', 'skip'):
        case.remove(case.find('failure'))
        ET.SubElement(case, 'error' if fault == 'error' else 'skipped')
    elif fault == 'missing':
        suite.remove(case)
    elif fault == 'duplicate':
        suite.append(ET.fromstring(ET.tostring(case)))
    elif fault == 'wrong-assertion':
        case.find('failure').text = helper['MATRIX'] + '\nAssertionError: unrelated failure'
    elif fault == 'wrong-frame':
        case.find('failure').text = 'another_test\nassert acquired == []\nAssertionError'
    report = helper['pytest_outcomes'](ET.tostring(suite), 0 if fault == 'exit' else 1, baseline=True)
    assert report['accepted'] is (fault == 'none')
    assert len(report['cases']) == len(list(suite))
    assert report['returncode'] == (0 if fault == 'exit' else 1)


@pytest.mark.parametrize('fault', ['none', 'failure', 'error', 'skip', 'missing-matrix', 'exit'])
def test_new_candidate_source_acceptance_does_not_hide_red_or_unrelated_skip(fault):
    helper = rebuild_helper()
    suite = cache_matrix_xml(helper, failures=False)
    extra = ET.SubElement(suite, 'testcase', name='test_tls', classname='test_native_openai_transport')
    if fault in ('failure', 'error', 'skip'):
        ET.SubElement(extra, 'skipped' if fault == 'skip' else fault)
    elif fault == 'missing-matrix':
        suite.remove(suite.find('testcase'))
    # These two are honest native-Windows skips, never Linux passes.
    for name in helper['WINDOWS_SKIPS']:
        case = ET.SubElement(suite, 'testcase', name=name, classname='test_host_config.NativeHomeBoundaryTests')
        ET.SubElement(case, 'skipped', message='requires native Windows junctions, local NTFS and profile ACLs')
    report = helper['pytest_outcomes'](ET.tostring(suite), 1 if fault == 'exit' else 0)
    assert report['accepted'] is (fault == 'none')
    assert len([r for r in report['cases'] if r['outcome'] == 'skipped']) == (3 if fault == 'skip' else 2)


@pytest.mark.parametrize('fault', ['none', 'skip', 'failure', 'missing-sdk', 'missing-provider'])
def test_new_candidate_transport_requires_real_sdk_and_provider_cases_without_skips(fault):
    helper = rebuild_helper()
    suite = ET.Element('testsuites')
    for name in ('test_actual_sdk_3361_default_httpx2_serialization_and_parsing',
                 'test_actual_provider_budget_and_complete_use_canonical_sdk_wire'):
        ET.SubElement(suite, 'testcase', name=name, classname='test_native_openai_transport')
    if fault in ('skip', 'failure'):
        ET.SubElement(suite[0], 'skipped' if fault == 'skip' else 'failure')
    elif fault == 'missing-sdk':
        suite.remove(suite[0])
    elif fault == 'missing-provider':
        suite.remove(suite[1])
    result = helper['pytest_outcomes'](ET.tostring(suite), 0, transport=True)
    assert result['accepted'] is (fault == 'none')
    code = (ROOT / 'tests/fixtures/runtime_isolation_rebuild.py').read_text()
    assert 'command = native["namespace_command"](command, env)' in code
    assert 'NATIVE_TRANSPORT_HOST_NAMESPACE=os.readlink("/proc/self/ns/net")' in code


@pytest.mark.parametrize('changed', ['none', 'client', 'dependency-metadata', 'extra-member', 'wrong-runtime'])
def test_new_wheel_only_changes_reviewed_runtime_stamp_and_record(tmp_path, monkeypatch, changed):
    import hashlib
    import zipfile
    helper = rebuild_helper()
    function = helper['wheel_delta']
    before, after = b'original runtime\n', b'reviewed runtime\n'
    monkeypatch.setitem(function.__globals__, 'BEFORE', hashlib.sha256(before).hexdigest())
    monkeypatch.setitem(function.__globals__, 'AFTER', hashlib.sha256(after).hexdigest())
    runtime = tmp_path / 'amplifier_web/runtime.py'
    runtime.parent.mkdir()
    runtime.write_bytes(after)
    version, revision = '1.0.0', 'a' * 40
    stamp = lambda rev: json.dumps({'schema': 1, 'repository': 'microsoft/amplifier-unified',
                                    'revision': rev, 'version': version}).encode()
    members = {
        'amplifier_web/runtime.py': before,
        'amplifier_web/release-source.json': stamp(helper['ORIGINAL']),
        'amplifier_web/static/index.html': b'unchanged client',
        'amplifier_unified-1.0.0.dist-info/METADATA': b'unchanged dependencies',
        'amplifier_unified-1.0.0.dist-info/RECORD': b'old record',
    }
    current = {**members, 'amplifier_web/runtime.py': after,
               'amplifier_web/release-source.json': stamp(revision),
               'amplifier_unified-1.0.0.dist-info/RECORD': b'new record'}
    if changed == 'client':
        current['amplifier_web/static/index.html'] = b'different client'
    elif changed == 'dependency-metadata':
        current['amplifier_unified-1.0.0.dist-info/METADATA'] = b'different dependencies'
    elif changed == 'extra-member':
        current['unexpected.py'] = b'extra'
    elif changed == 'wrong-runtime':
        current['amplifier_web/runtime.py'] = b'unreviewed'
    old, new = tmp_path / 'old.whl', tmp_path / 'new.whl'
    for path, rows in ((old, members), (new, current)):
        with zipfile.ZipFile(path, 'w') as archive:
            for name, content in rows.items():
                archive.writestr(name, content)
    if changed == 'none':
        result = function(old, new, tmp_path, {'version': version, 'applicationRevision': revision})
        assert result['unchangedMembers'] == 2
    else:
        with pytest.raises(AssertionError):
            function(old, new, tmp_path, {'version': version, 'applicationRevision': revision})


@pytest.mark.parametrize('fault', ['cleanup', 'admission', 'pending', 'dependencies', 'source', 'tar'])
def test_complete_zip_reuse_refuses_missing_original_retirement_before_import(tmp_path, monkeypatch, fault):
    import hashlib
    import test_runtime_isolation_dtu_native as native
    source, output = tmp_path / 'source', tmp_path / 'output'
    (source / 'tests/fixtures').mkdir(parents=True)
    (output / 'original').mkdir(parents=True)
    retired = {'cleanupComplete': True, 'absence': {'observation': {
        'absenceConfirmed': True, 'admissionSettled': True}},
        'finalOwner': {'status': 'retired', 'environmentState': 'removed', 'preparationCleanup': {'complete': True},
            'guestRemoval': {'retention': {'verified': True}},
            'guestRemovalBinding': {'snapshot': {'source_head': 'a' * 40}}},
        'dependencyAfter': {'complete': True, 'candidates': [], 'protectedIds': []},
        'portableArchive': {'sha256': 'b' * 64, 'size': 1}}
    if fault == 'cleanup': retired['cleanupComplete'] = False
    if fault == 'admission': retired['absence']['observation']['admissionSettled'] = False
    if fault == 'pending': retired['finalOwner']['pendingRequest'] = 'unknown'
    if fault == 'dependencies': retired['dependencyAfter']['candidates'] = [{'id': 'unsettled'}]
    if fault == 'source': retired['finalOwner']['guestRemovalBinding']['snapshot']['source_head'] = 'c' * 40
    if fault == 'tar': retired['portableArchive']['sha256'] = 'c' * 64
    raw = json.dumps(retired).encode()
    (output / 'original/runtime-isolation-guest.json').write_bytes(raw)
    (source / 'tests/fixtures/runtime_isolation_inputs.json').write_text(json.dumps({'nativeReuse': {
        'applicationRevision': 'a' * 40, 'files': {
            'runtime-isolation-guest.json': {'sha256': hashlib.sha256(raw).hexdigest(), 'size': len(raw)},
            'runtime-isolation-artifacts.tar': {'sha256': 'b' * 64, 'size': 1}}}}))
    monkeypatch.setenv('RUNNER_TEMP', str(tmp_path))
    monkeypatch.setattr(native, 'import_portable', lambda *args: pytest.fail('Unsettled original reached input import'))
    with pytest.raises(AssertionError):
        native.reused_portable(tmp_path / 'final', output, source)


def test_checkout_gate_uses_actual_bytes_and_distinct_evidence(monkeypatch):
    from native_cleanup_fixture import CheckoutGate
    from amplifier_web import environment_cleanup_execution as execution
    app = object()
    gate = CheckoutGate(app)
    assert gate.bootstrap()['source'] == gate.raw['amplifier_web/environment_cleanup_launcher.py'].hex()
    assert CheckoutGate.receive is execution.Gate.receive
    assert CheckoutGate.validate is execution.Gate.validate
    assert 'serving' not in gate.evidence({'phase': 'loaded'})
    assert gate.evidence({})['kind'] == 'qualification-test-checkout'
    gate.recheck()
    path = next(iter(gate.paths.values()))
    original = Path.read_bytes
    monkeypatch.setattr(Path, 'read_bytes', lambda p: b'changed' if p == path else original(p))
    with pytest.raises(ValueError, match='changed'):
        gate.recheck()


def test_checkout_gate_is_only_pytest_scoped_and_permit_not_replaced(monkeypatch):
    from native_cleanup_fixture import checkout_cleanup
    from amplifier_web import environment_cleanup_execution as execution, task_environments as owner
    original = execution.Gate
    permit, app = object(), SimpleNamespace(data_dir=Path('/unused'))
    seen = {}
    def invoke(*args, **kw):
        seen.update(kw)
        return {'ok': True}
    monkeypatch.setattr(owner, 'invoke', invoke)
    with monkeypatch.context() as scoped:
        checkout_cleanup(scoped)
        assert owner.invoke_cleanup(app, {'backend': 'docker'}, {}, 'remove', {}, permit) == {'ok': True}
    assert execution.Gate is original and seen['_cleanup_permit'] is permit
    assert seen['_cleanup_gate'].evidence({})['kind'] == 'qualification-test-checkout'


@pytest.mark.parametrize('value', [
    {'complete': False, 'candidates': [], 'protectedIds': []},
    {'complete': True, 'candidates': [], 'protectedIds': ['unknown']},
    {'complete': True, 'candidates': [{'id': 'live'}], 'protectedIds': []},
])
def test_unresolved_dependencies_never_allow_next_profile(value):
    from native_cleanup_fixture import require_absent
    with pytest.raises(AssertionError):
        require_absent(value)


def test_absent_dependencies_and_prior_cleanup_latch(tmp_path):
    from native_cleanup_fixture import require_absent, require_prior_cleanup
    require_absent({'complete': True, 'candidates': [], 'protectedIds': []})
    (tmp_path / 'python-project.json').write_text(json.dumps({'cleanupComplete': False}))
    with pytest.raises(AssertionError):
        require_prior_cleanup(tmp_path, 'browser-test')
    (tmp_path / 'python-project.json').write_text(json.dumps({'cleanupComplete': True, 'passed': False}))
    require_prior_cleanup(tmp_path, 'browser-test')  # A known test failure with safe cleanup is not physical custody.


@pytest.mark.parametrize('names', [[], ['python-project'], ['python-project', 'python-project'], ['python-project', 'browser-test', 'extra']])
def test_exact_native_case_accounting(names):
    from fresh_cleanup_native_checks import verify_cases
    suite = ET.Element('testsuites')
    for name in names:
        ET.SubElement(suite, 'testcase', name='test_native_default_prepared_preset_runtime[' + name + ']')
    with pytest.raises(AssertionError):
        verify_cases(0, ET.tostring(suite), 'prepared-runtime-native')


@pytest.mark.parametrize('bad', ['skipped', 'failure', 'error'])
def test_native_skips_and_failures_are_not_qualification(bad):
    from fresh_cleanup_native_checks import verify_cases
    suite = ET.Element('testsuites')
    for profile in ['python-project', 'browser-test']:
        case = ET.SubElement(suite, 'testcase', name='test_native_default_prepared_preset_runtime[' + profile + ']')
    ET.SubElement(case, bad)
    with pytest.raises(AssertionError):
        verify_cases(0, ET.tostring(suite), 'prepared-runtime-native')


def test_success_requires_zero_exit_and_two_named_native_cases():
    from fresh_cleanup_native_checks import verify_cases
    suite = ET.Element('testsuites')
    for profile in ['python-project', 'browser-test']:
        ET.SubElement(suite, 'testcase', name='test_native_default_prepared_preset_runtime[' + profile + ']')
    assert verify_cases(0, ET.tostring(suite), 'prepared-runtime-native') == 2
    with pytest.raises(AssertionError):
        verify_cases(1, ET.tostring(suite), 'prepared-runtime-native')


def test_actual_driver_records_both_sources_before_backend(tmp_path, monkeypatch):
    import fresh_cleanup_native_checks as driver
    root = tmp_path / 'checkout'; root.mkdir()
    product = root / 'amplifier_web'; product.mkdir()
    (product / 'task_environments.py').write_text("DTU_COMMIT='pin'\nAPPROVED_IMAGE='image'\nREPOSITORY='dtu'\n")
    subprocess.run(['git', 'init', '-q', str(root)], check=True)
    subprocess.run(['git', '-C', str(root), 'add', '.'], check=True)
    subprocess.run(['git', '-C', str(root), '-c', 'user.name=Fixture', '-c',
                    'user.email=fixture@example.invalid', 'commit', '-qm', 'fixture'], check=True)
    expected = driver.git(root, 'rev-parse', 'HEAD')
    monkeypatch.setattr(driver, 'ROOT', root)
    monkeypatch.delenv('NATIVE_CANDIDATE_ROOT', raising=False)
    for name, value in {'CHECK_SUITE': 'prepared-runtime-native', 'CLEANUP_NATIVE_ROOT': str(tmp_path / 'work'),
                        'RUNNER_TEMP': str(tmp_path), 'GITHUB_ACTIONS': 'true', 'GITHUB_SHA': expected,
                        'GITHUB_RUN_ID': '123', 'GITHUB_RUN_ATTEMPT': '2', 'CANDIDATE_REF': expected}.items():
        monkeypatch.setenv(name, value)
    real_git = driver.git
    monkeypatch.setattr(driver, 'git', lambda where, *args: 'pin' if where.name == 'dtu-core' else real_git(where, *args))
    class BackendNotStarted(Exception):
        pass
    def before_backend(argv, **kwargs):
        assert argv == ['docker', 'version']
        record = json.loads((root / 'output/prepared-runtime-native/selection.json').read_text())
        assert record['revision'] == record['candidate'] == expected and record['runAttempt'] == '2'
        assert record['native'] == 'unrun'
        raise BackendNotStarted
    monkeypatch.setattr(driver, 'run', before_backend)
    with pytest.raises(BackendNotStarted):
        driver.main()


async def test_reused_native_app_explicitly_selects_each_profile_workspace(tmp_path):
    from amplifier_web.service import AppService
    from test_prepared_preset_native import NoModelRuntime
    first, second = tmp_path / 'first', tmp_path / 'second'
    first.mkdir(); second.mkdir()
    app = AppService(tmp_path / 'app', NoModelRuntime(), workspace=first)
    await app.close()
    app = AppService(tmp_path / 'app', NoModelRuntime(), workspace=second)
    try:
        assert not any(w['path'] == str(second) for w in app.state['workspaces'])
        await app.dispatch('workspace.add', {'path': str(second)})
        selected = next(w for w in app.state['workspaces'] if w['id'] == app.state['selectedWorkspaceId'])
        assert selected['path'] == str(second)
    finally:
        await app.close()
