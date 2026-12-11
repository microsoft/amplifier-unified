"""Exact original producer selection for an existing installation's runtime update."""
import copy
import importlib.util
import io
import json
from pathlib import Path
import shutil
import stat
import tarfile
import zipfile

import pytest
import yaml

ROOT = Path(__file__).parents[1]
spec = importlib.util.spec_from_file_location('consumer_release_handoff_test', ROOT / 'scripts/consumer_release_handoff.py')
handoff = importlib.util.module_from_spec(spec)
spec.loader.exec_module(handoff)
SOURCE = 'a' * 40
VERSION = '1.2.3'


def policy(root, targets=()):
    root.mkdir(exist_ok=True)
    text = '[project]\nversion = "1.2.3"\n'
    if targets:
        text += '\n[tool.amplifier.release]\nnative_delivery = true\nnative_targets = ' + json.dumps(list(targets)) + '\n'
    (root / 'pyproject.toml').write_text(text)
    return root


def selected():
    return {'schemaVersion': 1, 'kind': 'runtime-update', 'version': VERSION, 'source': SOURCE,
            'application': {'runId': '100', 'source': SOURCE, 'attempt': 1},
            'hosts': [{'target': 'darwin-aarch64', 'host': {'runId': '101', 'source': SOURCE, 'attempt': 1},
                       'signedHost': {'runId': '102', 'source': 'b' * 40, 'attempt': 1}}]}


def original_application(tmp_path, *, common=False):
    from amplifier_web.app_component_graph import digest, requirements
    original = tmp_path / 'original-application'; original.mkdir()
    wheel = original / f'amplifier_unified-{VERSION}-py3-none-any.whl'
    if common:
        from test_consumer_composition import application as make_application
        archive, _ = make_application(original, VERSION, SOURCE)
        archive.rename(original / f'amplifier-application-{VERSION}.zip')
    else:
        wheel.write_bytes(b'original qualified application wheel')
    sdist = original / f'amplifier_unified-{VERSION}.tar.gz'
    sdist.write_bytes(b'original application source distribution')
    payloads = [wheel, sdist, *([original / f'amplifier-application-{VERSION}.zip'] if common else [])]
    (original / 'SHA256SUMS').write_text(''.join(f'{handoff.sha(path)}  {path.name}\n' for path in payloads))
    evidence = tmp_path / 'original-host-resolution'; evidence.mkdir()
    graph = [
        {'name': 'amplifier-core', 'version': '1.6.1'},
        {'name': 'amplifier-foundation', 'version': '1.0.0',
         'url': 'https://github.com/microsoft/amplifier-foundation', 'revision': 'c' * 40},
    ]
    (evidence / 'resolution.json').write_text(json.dumps({'ok': True, 'resolved': graph, 'graphSha256': digest(graph)}))
    (evidence / 'qualified-overrides.txt').write_text(requirements(graph))
    (evidence / 'development.lock').write_text('original development dependency lock\n')
    return original, evidence, Github({'release-distributions': original, 'host-source-resolution': evidence})


def application(tmp_path, *, common=False):
    _, _, github = original_application(tmp_path, common=common)
    work = tmp_path / 'app-work'; work.mkdir()
    dist = tmp_path / 'dist'
    proof = handoff.application(selected(), dist=dist, work=work, github=github)
    return dist, proof, github



def run(chosen=None):
    chosen = chosen or selected()['application']
    return {'id': int(chosen['runId']), 'head_sha': chosen['source'], 'run_attempt': 1,
            'repository': {'full_name': handoff.UNIFIED}, 'head_repository': {'full_name': handoff.UNIFIED},
            'path': '.github/workflows/consumer-host-candidates.yml', 'status': 'completed', 'conclusion': 'success'}


class Github:
    def __init__(self, originals):
        self.originals, self.reads = originals, []

    def artifact(self, repository, chosen, *, workflows, name, destination):
        self.reads.append((repository, chosen, workflows, name))
        shutil.copytree(self.originals[name], destination)
        return {'repository': repository, 'source': chosen['source'], 'runId': chosen['runId'],
                'attempt': chosen.get('attempt', 1), 'workflow': '.github/workflows/' + workflows[0],
                'artifact': name, 'artifactId': 123, 'transportSha256': 'f' * 64}


def test_github_json_reads_utf8_independently_of_windows_text_encoding(monkeypatch):
    endpoint = f'repos/{handoff.UNIFIED}/commits/v{VERSION}'
    value = {'sha': SOURCE, 'commit': {'message': 'Keep the person\u2019s \u201cAmplifier\u201d settings'}}
    raw = json.dumps(value, ensure_ascii=False).encode('utf-8')

    def output(args, **options):
        assert args == ['gh', 'api', endpoint]
        # gh emits UTF-8 JSON; Windows text-mode pipes otherwise use the locale.
        return raw.decode('cp1252') if options.get('text') else raw

    monkeypatch.setattr(handoff.subprocess, 'check_output', output)
    assert handoff.Github().json(endpoint) == value


@pytest.mark.parametrize('change', ['repository', 'fork', 'workflow', 'source', 'run', 'attempt', 'status', 'failure'])
def test_run_identity_requires_successful_original_allowlisted_workflow(change):
    value = run(); chosen = selected()['application']
    handoff.validate_run(value, chosen, repository=handoff.UNIFIED, workflows=['consumer-host-candidates.yml'])
    if change == 'repository': value['repository']['full_name'] = 'elsewhere/repo'
    elif change == 'fork': value['head_repository']['full_name'] = 'elsewhere/repo'
    elif change == 'workflow': value['path'] = '.github/workflows/other.yml'
    elif change == 'source': value['head_sha'] = 'b' * 40
    elif change == 'run': value['id'] = 200
    elif change == 'attempt': value['run_attempt'] = 2
    elif change == 'status': value['status'] = 'in_progress'
    else: value['conclusion'] = 'failure'
    with pytest.raises(ValueError, match='has not succeeded'):
        handoff.validate_run(value, chosen, repository=handoff.UNIFIED, workflows=['consumer-host-candidates.yml'])


@pytest.mark.parametrize('name,mode', [('../outside', 0), ('/absolute', 0), ('folder\\other', 0), ('link', stat.S_IFLNK | 0o777)])
def test_transport_zip_cannot_escape_or_follow_links(tmp_path, name, mode):
    archive = tmp_path / 'artifact.zip'
    with zipfile.ZipFile(archive, 'w') as zipped:
        info = zipfile.ZipInfo(name); info.external_attr = mode << 16
        zipped.writestr(info, b'bad')
    with pytest.raises(ValueError, match='Unsafe'):
        handoff.extract_artifact(archive, tmp_path / 'extracted')
    assert not (tmp_path / 'outside').exists()


@pytest.mark.parametrize('change', ['none', 'expired', 'ambiguous', 'digest'])
def test_github_download_is_bound_to_one_original_artifact(tmp_path, monkeypatch, change):
    archive = tmp_path / 'input.zip'
    with zipfile.ZipFile(archive, 'w') as zipped:
        zipped.writestr('original.txt', b'original')
    item = {'id': 42, 'name': 'release-distributions', 'expired': False,
            'size_in_bytes': archive.stat().st_size, 'digest': 'sha256:' + handoff.sha(archive)}
    if change == 'expired': item['expired'] = True
    if change == 'digest': item['digest'] = 'sha256:' + 'e' * 64
    items = [item, item.copy()] if change == 'ambiguous' else [item]
    github = handoff.Github()
    monkeypatch.setattr(github, 'json', lambda endpoint: {'total_count': len(items), 'artifacts': items}
                        if '/artifacts?' in endpoint else run())
    downloaded = []

    def download(args, *, stdout, check):
        downloaded.append(args)
        assert args == ['gh', 'api', f'repos/{handoff.UNIFIED}/actions/artifacts/42/zip']
        stdout.write(archive.read_bytes())

    monkeypatch.setattr(handoff.subprocess, 'run', download)
    arguments = dict(workflows=['consumer-host-candidates.yml'], name='release-distributions', destination=tmp_path / 'download')
    if change == 'none':
        proof = github.artifact(handoff.UNIFIED, selected()['application'], **arguments)
        assert proof['artifactId'] == 42 and proof['transportSha256'] == handoff.sha(archive)
        assert (tmp_path / 'download/original.txt').read_bytes() == b'original'
    else:
        with pytest.raises(ValueError):
            github.artifact(handoff.UNIFIED, selected()['application'], **arguments)
        if change in {'expired', 'ambiguous'}:
            assert not downloaded


def test_required_darwin_update_cannot_fall_back_to_a_wheel_only_release(tmp_path):
    root = policy(tmp_path / 'source')
    assert handoff.selection('', root=root, version=VERSION, source=SOURCE) is None
    policy(root, ['darwin-aarch64'])
    assert handoff.required_targets(root) == {'darwin-aarch64'}
    with pytest.raises(ValueError, match='required'):
        handoff.selection('', root=root, version=VERSION, source=SOURCE)
    with pytest.raises(ValueError):
        handoff.require_delivery(root, tmp_path / 'dist')
    value = selected()
    assert handoff.selection(json.dumps(value), root=root, version=VERSION, source=SOURCE) == value
    policy(root, ['darwin-aarch64', 'darwin-x86_64'])
    with pytest.raises(ValueError, match='missing required'):
        handoff.selection(json.dumps(value), root=root, version=VERSION, source=SOURCE)


@pytest.mark.parametrize('target', ['windows-riscv64'])
def test_runtime_update_policy_does_not_declare_an_unimplemented_native_target(tmp_path, target):
    root = policy(tmp_path / 'source', [target])
    with pytest.raises(ValueError):
        handoff.required_targets(root)
    policy(root)
    value = selected(); value['hosts'][0]['target'] = target
    with pytest.raises(ValueError):
        handoff.selection(json.dumps(value), root=root, version=VERSION, source=SOURCE)


@pytest.mark.parametrize('change', ['source', 'version', 'kind', 'duplicate', 'run', 'attempt',
                                    'application-source', 'invalid-host-source', 'missing-signing', 'missing-setup-composer'])
def test_runtime_selection_refuses_ambiguous_or_unbound_original_producers(tmp_path, change):
    root = policy(tmp_path / 'source', ['darwin-aarch64'])
    value = selected()
    if change == 'source': value['source'] = 'c' * 40
    elif change == 'version': value['version'] = '1.2.4'
    elif change == 'kind': value['kind'] = 'fresh-installation'
    elif change == 'duplicate': value['hosts'].append(copy.deepcopy(value['hosts'][0]))
    elif change == 'run': value['application']['runId'] = 'latest'
    elif change == 'attempt': value['application']['attempt'] = 0
    elif change == 'application-source': value['application']['source'] = 'c' * 40
    elif change == 'invalid-host-source': value['hosts'][0]['host']['source'] = 'main'
    elif change == 'missing-signing': value['hosts'][0].pop('signedHost')
    else: value['hosts'][0]['setup'] = {'runId': '103', 'source': 'b' * 40, 'attempt': 1}
    with pytest.raises(ValueError):
        handoff.selection(json.dumps(value), root=root, version=VERSION, source=SOURCE)


def test_host_producer_revision_is_selected_separately_from_packaged_application_source(tmp_path):
    root = policy(tmp_path / 'source', ['darwin-aarch64'])
    value = selected()
    value['hosts'][0]['host']['source'] = 'c' * 40
    assert handoff.selection(json.dumps(value), root=root, version=VERSION, source=SOURCE) == value


@pytest.mark.parametrize('owner_present', [True, False])
def test_required_runtime_update_is_checked_before_publication_effects(tmp_path, monkeypatch, owner_present):
    root = policy(tmp_path / 'source', ['darwin-aarch64'])
    (root / 'scripts').mkdir()
    shutil.copyfile(ROOT / 'scripts/consumer_release_handoff.py', root / 'scripts/consumer_release_handoff.py')
    if owner_present:
        shutil.copyfile(ROOT / 'scripts/consumer_release_assets.py', root / 'scripts/consumer_release_assets.py')
    specification = importlib.util.spec_from_file_location('release_handoff_guard_test', ROOT / 'scripts/release.py')
    release = importlib.util.module_from_spec(specification)
    specification.loader.exec_module(release)
    monkeypatch.setattr(release, 'version_at', lambda _: VERSION)
    calls = []

    def command(*args, **kwargs):
        calls.append(args)
        assert args == ('git', 'rev-parse', 'HEAD')
        return SOURCE

    monkeypatch.setattr(release, 'run', command)
    monkeypatch.setattr(release, 'verify_dist', lambda *args: None)
    with pytest.raises(ValueError):
        release.publish(root, handoff.UNIFIED, 'v' + VERSION, SOURCE, tmp_path / 'dist')
    assert calls == [('git', 'rev-parse', 'HEAD')]


@pytest.mark.parametrize('common', [False, True])
def test_application_reuses_original_wheel_source_checksums_and_qualified_host_graph(tmp_path, monkeypatch, common):
    original, host, github = original_application(tmp_path, common=common)
    before = {path.name: path.read_bytes() for path in original.iterdir()}
    before_host = {path.name: path.read_bytes() for path in host.iterdir()}
    work = tmp_path / 'work'; work.mkdir()
    dist, evidence = tmp_path / 'dist', tmp_path / 'qualified-host'
    value = selected(); value['application']['attempt'] = 2
    monkeypatch.setattr(handoff.subprocess, 'run', lambda *args, **kwargs: pytest.fail('Original reuse invoked a build or resolver'))
    proof = handoff.application(value, dist=dist, work=work, github=github, evidence=evidence)
    assert {path.name: path.read_bytes() for path in dist.iterdir()} == before
    assert {path.name: path.read_bytes() for path in evidence.iterdir()} == before_host
    assert proof['distributions'] == {name: handoff.sha(original / name) for name in before}
    assert proof['hostEvidence'] == {name: handoff.sha(host / name) for name in before_host}
    assert proof['graphSha256'] == json.loads((host / 'resolution.json').read_text())['graphSha256']
    assert proof['source'] == SOURCE and proof['runId'] == '100' and proof['attempt'] == 2
    assert proof['hostResolution']['source'] == SOURCE
    assert proof['hostResolution']['runId'] == '100' and proof['hostResolution']['attempt'] == 2
    assert [request[3] for request in github.reads] == ['release-distributions', 'host-source-resolution']
    assert all(request[:2] == (handoff.UNIFIED, value['application']) for request in github.reads)
    assert {path.name: path.read_bytes() for path in original.iterdir()} == before
    assert {path.name: path.read_bytes() for path in host.iterdir()} == before_host


@pytest.mark.parametrize('change', ['checksum', 'source', 'wheel', 'member', 'missing', 'extra'])
def test_common_application_handoff_binds_archive_to_original_wheel_and_source(tmp_path, change):
    from test_consumer_composition import application as make_application
    original, _, github = original_application(tmp_path, common=True)
    archive = original / f'amplifier-application-{VERSION}.zip'
    if change == 'source':
        alternate = tmp_path / 'alternate'; alternate.mkdir()
        replacement, _ = make_application(alternate, VERSION, 'b' * 40)
        shutil.copyfile(replacement, archive)
        shutil.copyfile(alternate / f'amplifier_unified-{VERSION}-py3-none-any.whl',
                        original / f'amplifier_unified-{VERSION}-py3-none-any.whl')
    elif change == 'wheel':
        alternate = tmp_path / 'alternate'; alternate.mkdir()
        replacement, _ = make_application(alternate, VERSION, SOURCE, requires=('different==1.0.0',))
        shutil.copyfile(replacement, archive)
    elif change == 'member':
        with zipfile.ZipFile(archive) as package:
            entries = [(entry, package.read(entry)) for entry in package.infolist()]
        with zipfile.ZipFile(archive, 'w') as package:
            for entry, body in entries:
                package.writestr(entry, b'changed application' if entry.filename == 'amplifier_web/cli.py' else body)
    elif change == 'missing':
        archive.unlink()
    elif change == 'extra':
        (original / 'unselected.zip').write_bytes(archive.read_bytes())
    if change not in {'checksum', 'missing'}:
        (original / 'SHA256SUMS').write_text(''.join(
            f'{handoff.sha(path)}  {path.name}\n' for path in sorted(original.iterdir()) if path.name != 'SHA256SUMS'))
    elif change == 'checksum':
        (original / 'SHA256SUMS').write_text('unbound checksums\n')
    before = {path.name: path.read_bytes() for path in original.iterdir()}
    work = tmp_path / 'work'; work.mkdir()
    dist = tmp_path / 'dist'
    with pytest.raises(ValueError):
        handoff.application(selected(), dist=dist, work=work, github=github)
    assert not dist.exists()
    assert {path.name: path.read_bytes() for path in original.iterdir()} == before


@pytest.mark.parametrize('change', ['wheel', 'source-archive', 'checksums', 'extra-file',
                                    'missing-host-file', 'graph-digest', 'graph-contents', 'overrides'])
def test_application_handoff_refuses_changed_originals_and_host_resolution(tmp_path, change):
    original, evidence, github = original_application(tmp_path)
    if change == 'wheel':
        (original / f'amplifier_unified-{VERSION}-py3-none-any.whl').write_bytes(b'rebuilt same-version wheel')
    elif change == 'source-archive':
        (original / f'amplifier_unified-{VERSION}.tar.gz').write_bytes(b'different source archive')
    elif change == 'checksums':
        (original / 'SHA256SUMS').write_text('unbound checksums\n')
    elif change == 'extra-file':
        (original / 'unexpected.whl').write_bytes(b'another application')
    elif change == 'missing-host-file':
        (evidence / 'development.lock').unlink()
    elif change == 'overrides':
        (evidence / 'qualified-overrides.txt').write_text('amplifier-core==9.9.9\n')
    else:
        path = evidence / 'resolution.json'; report = json.loads(path.read_text())
        if change == 'graph-digest': report['graphSha256'] = 'd' * 64
        else: report['resolved'][0]['version'] = '9.9.9'
        path.write_text(json.dumps(report))
    before = {path.name: path.read_bytes() for path in original.iterdir()}
    work = tmp_path / 'work'; work.mkdir()
    with pytest.raises(ValueError):
        handoff.application(selected(), dist=tmp_path / 'dist', work=work, github=github)
    assert {path.name: path.read_bytes() for path in original.iterdir()} == before


def test_application_handoff_never_replaces_an_existing_distribution_set(tmp_path):
    _, _, github = original_application(tmp_path)
    dist = tmp_path / 'dist'; dist.mkdir()
    existing = dist / f'amplifier_unified-{VERSION}-py3-none-any.whl'
    existing.write_bytes(b'already selected wheel')
    work = tmp_path / 'work'; work.mkdir()
    with pytest.raises(ValueError, match='empty destination'):
        handoff.application(selected(), dist=dist, work=work, github=github)
    assert list(dist.iterdir()) == [existing]
    assert existing.read_bytes() == b'already selected wheel'


def test_workflow_reuses_originals_and_checks_package_receipts_before_native_assembly():
    workflow = yaml.load((ROOT / '.github/workflows/release.yml').read_text(), Loader=yaml.BaseLoader)
    inputs = workflow['on']['workflow_dispatch']['inputs']
    assert inputs['consumer_selection']['type'] == 'string'
    assert inputs['prepare_only']['type'] == 'boolean' and inputs['prepare_only']['default'] == 'false'
    jobs = workflow['jobs']
    assert set(jobs) == {'prepare', 'windows-consumer', 'release', 'platform'}
    assert jobs['windows-consumer']['if'] == "inputs.prepare_only != true && needs.prepare.outputs.windows_complete != 'true' && needs.prepare.outputs.independent != 'true'"
    assert jobs['release']['if'] == "always() && inputs.prepare_only != true && inputs.platform_only != true && needs.prepare.result == 'success' && (needs.windows-consumer.result == 'success' || needs.prepare.outputs.windows_complete == 'true' || needs.prepare.outputs.independent == 'true')"
    assert jobs['prepare']['permissions'] == {'contents': 'read', 'actions': 'read'}
    prepare = jobs['prepare']['steps']
    original = next(step for step in prepare if step.get('id') == 'native-inputs')
    assert original['if'] == 'inputs.prepare_only != true'
    assert 'consumer_release_handoff.py application' in original['run']
    assert original['env']['CONSUMER_SELECTION'] == '${{ inputs.consumer_selection }}'
    resolve = next(step for step in prepare if 'qualify_host_dependencies.py --evidence' in step.get('run', ''))
    assert prepare.index(original) < prepare.index(resolve)
    assert resolve['if'] == "steps.native-inputs.outputs.enabled != 'true'"
    reused = next(step for step in prepare if step.get('name') == 'Install the original native producer host graph without refreshing it')
    assert reused['if'] == "steps.native-inputs.outputs.enabled == 'true'"
    assert '--overrides "$RUNNER_TEMP/host-resolution/qualified-overrides.txt"' in reused['run']
    assert 'qualify_host_dependencies.py --verify' in reused['run']
    build = next(step for step in prepare if step.get('name') == 'Build and verify distributions')
    assert build['env']['ORIGINAL_NATIVE_INPUTS'] == '${{ steps.native-inputs.outputs.enabled }}'
    commands = build['run']
    assert (commands.index('if test "$ORIGINAL_NATIVE_INPUTS" != true; then')
            < commands.index('stage-source') < commands.index('uv build')
            < commands.index('\nfi\n') < commands.index('release.py" verify --version'))
    release = jobs['release']['steps']
    checked = next(i for i, step in enumerate(release) if 'verify-receipts' in step.get('run', ''))
    native = next(i for i, step in enumerate(release) if 'consumer_release_handoff.py assets' in step.get('run', ''))
    publish = next(i for i, step in enumerate(release) if '"$operation" --tag' in step.get('run', ''))
    assert checked < native < publish
    assert release[publish]['run'].splitlines()[:2] == [
        'operation=publish',
        'if test -f amplifier_web/consumer_composition.py; then operation=publish-assets; fi']
    assert '--application-proof "$RUNNER_TEMP/native-application/handoff.json"' in release[native]['run']
    assert '--evidence "$RUNNER_TEMP/host-resolution"' in release[native]['run']
    assert release[publish]['env']['GH_TOKEN'] == '${{ github.token }}'


def test_original_host_graph_constrains_windows_without_installing_linux_packages():
    workflow = yaml.load((ROOT / '.github/workflows/release.yml').read_text(), Loader=yaml.BaseLoader)
    jobs = workflow['jobs']
    windows = jobs['windows-consumer']['steps']
    download = next(s for s in windows if s.get('with', {}).get('name') == 'host-source-resolution')
    assert download['if'] == "needs.prepare.outputs.native == 'true'"
    install = next(s for s in windows if s.get('name') == 'Install original wheel and produce bound unsigned consumer entry')
    assert install['env']['ORIGINAL_NATIVE_INPUTS'] == '${{ needs.prepare.outputs.native }}'
    assert "$originalHost = @('--overrides', (Join-Path $env:RUNNER_TEMP 'host-resolution/qualified-overrides.txt'))" in install['run']
    assert 'uv pip install --python $python @originalHost $wheel[0].FullName' in install['run']
    assert "'-r'" not in install['run'] and '--requirement' not in install['run']
    runtime = next(s for s in jobs['prepare']['steps'] if s.get('name') == 'Resolve fresh runtime sources before selecting any build cache')
    assert runtime['env']['ORIGINAL_NATIVE_INPUTS'] == '${{ steps.native-inputs.outputs.enabled }}'
    assert 'original_host=(--evidence "$RUNNER_TEMP/host-resolution")' in runtime['run']
    assert 'runtime-project --runtime "$RUNNER_TEMP/surface-runtime" "${original_host[@]}"' in runtime['run']


def linux_setup_original(folder, archive, manifest, *, embedded_host=None, embedded_selection=None):
    from package_consumer_linux import header
    target, version, source = (manifest[key] for key in ('target', 'version', 'source'))
    names = handoff.linux_setup_names(version, target)
    delivery = {'target': target,
        'url': f'https://github.com/microsoft/amplifier-unified/releases/download/v{version}/{archive.name}',
        'sha256': handoff.sha(archive),
        'manifestSha256': handoff.sha(archive.with_suffix('.manifest.json'))}
    selected = {'schemaVersion': 1, 'version': version, 'revision': source, 'target': target, 'delivery': delivery}
    folder.mkdir()
    payload = folder / 'fixture.tar.gz'
    with tarfile.open(payload, 'w:gz') as tar:
        for name, raw in [('host.zip', archive.read_bytes() if embedded_host is None else embedded_host),
                          ('delivery.json', json.dumps(selected if embedded_selection is None else embedded_selection).encode())]:
            info = tarfile.TarInfo(name); info.size = len(raw)
            tar.addfile(info, io.BytesIO(raw))
    installer = folder / names['installer']
    installer.write_bytes(header(target, handoff.sha(payload)) + payload.read_bytes())
    payload.unlink()
    receipt = {**selected, 'kind': 'linux-user-installer', 'installer': installer.name,
        'sha256': handoff.sha(installer), 'hostArchiveUnchanged': True,
        'bootstrap': manifest['build_inputs']['python'],
        'pythonSupportRevision': manifest['build_inputs']['python_support_revision'],
        'published': False, 'nativeInstallQualified': False}
    receipt_path = folder / 'linux-installer.json'
    receipt_path.write_text(json.dumps(receipt))
    return {'installer': installer, 'receipt': receipt_path}, delivery


@pytest.mark.parametrize('target', ['linux-x86_64', 'linux-aarch64'])
@pytest.mark.parametrize('common', [False, True])
def test_linux_original_archive_and_frozen_graph_reach_platform_handoff(tmp_path, target, monkeypatch, common):
    from test_consumer_release_assets import candidate
    dist, app, github = application(tmp_path, common=common)
    root = policy(tmp_path / 'source', [target])
    worker = root / 'amplifier_web/runtime_deps/pyproject.toml'
    worker.parent.mkdir(parents=True); worker.write_text('original worker declaration')
    inputs_root = tmp_path / 'linux-original'; inputs_root.mkdir()
    _, original, _, _ = candidate(inputs_root, dist=dist, source=SOURCE)
    manifest = json.loads((inputs_root/'payload/bundle.json').read_bytes());manifest['target']=target
    manifest['build_inputs'].update(python={'version':'fixture-only'}, python_support_revision='c'*40)
    (inputs_root/'payload/bundle.json').write_text(json.dumps(manifest))
    producer = tmp_path/'producer';(producer/'archive').mkdir(parents=True)
    archive = producer/'archive'/f'amplifier-unified-{VERSION}-{target}.zip'
    with zipfile.ZipFile(archive,'w') as z:
        for path in (inputs_root/'payload').rglob('*'):
            if path.is_file():z.write(path,path.relative_to(inputs_root/'payload').as_posix())
    from test_consumer_native_qualification import input_fixture, application_qualification
    _, native = input_fixture(producer, manifest)
    (producer/'candidate.json').write_text(json.dumps({'source':SOURCE,'version':VERSION,'target':target,
        'sha256':handoff.sha(archive),'manifestSha256':native['manifestSha256'], 'qualification':native}))
    setup_paths, _ = linux_setup_original(producer/'linux-setup', archive, manifest)
    frozen=tmp_path/'frozen';frozen.mkdir()
    (frozen/'frozen-sources.json').write_text('{}');(frozen/'runtime-seed.lock').write_text('original lock')
    inputs={'schema_version':1,'source':SOURCE,
        'appWheelSha256':app['distributions'][f'amplifier_unified-{VERSION}-py3-none-any.whl'],
        'hostGraphSha256':app['graphSha256'],'workerDeclarationSha256':handoff.sha(worker),
        'runtimeLockSha256':'c'*64,'frozenSourcesSha256':handoff.sha(frozen/'frozen-sources.json'),
        'sharedRuntimeLockSha256':handoff.sha(frozen/'runtime-seed.lock')}
    (frozen/'producer-inputs.json').write_text(json.dumps(inputs))
    (producer/'producer-inputs.json').write_text(json.dumps({**inputs,'target':target}))
    github.originals.update({'consumer-host-'+target:producer,'consumer-frozen-sources':frozen})
    value=selected();value['hosts']=[{'target':target,'host':{'runId':'101','source':'b'*40}}]
    assert handoff.selection(json.dumps(value),root=root,version=VERSION,source=SOURCE)==value
    work=tmp_path/'handoff';work.mkdir()
    qualification = application_qualification(root, tmp_path/'app-work/host-resolution', SOURCE, VERSION, monkeypatch)
    result=handoff.assemble(value,root=root,dist=dist,work=work,github=github,application_proof=app,
                            evidence=tmp_path/'app-work/host-resolution', qualification=qualification)
    assert (dist/archive.name).read_bytes()==archive.read_bytes()
    names = handoff.linux_setup_names(VERSION, target)
    assert result['nativeDelivery']['assets'] == [
        {'name': name, 'sha256': handoff.sha(setup_paths[key]), 'target': target, 'kind': 'linux-setup-'+key}
        for key, name in names.items()]
    assert all((dist/name).read_bytes() == setup_paths[key].read_bytes() for key, name in names.items())
    assert json.loads((dist/names['receipt']).read_bytes())['nativeInstallQualified'] is False
    assert set(handoff.verify_delivery(dist,result,root=root)) == {dist/name for name in names.values()}
    assert result['nativeDelivery']['producers'][0]['host']['source']=='b'*40
    assert not any(item[0]==handoff.MAC for item in github.reads)
    if common:
        common_path = dist / f'amplifier-application-{VERSION}.zip'
        original_common = common_path.read_bytes()
        common_path.write_bytes(b'changed after original handoff')
        with pytest.raises(ValueError, match='original application/host-resolution binding'):
            handoff.verify_delivery(dist, result, root=root)
        common_path.write_bytes(original_common)
    proof=copy.deepcopy(result);proof['nativeDelivery']['producers'][0]['inputs']['frozenSourcesSha256']='e'*64
    with pytest.raises(ValueError,match='frozen inputs changed'):handoff.verify_delivery(dist,proof,root=root)
    (dist / handoff.NATIVE_QUALIFICATION_DIR / target / 'uv.lock').write_text('changed')
    with pytest.raises(ValueError, match='inputs changed after assembly'):
        handoff.verify_delivery(dist, result, root=root)


@pytest.mark.parametrize('change', ['source', 'target', 'archive-hash', 'bootstrap', 'python-source',
                                  'installer', 'header', 'embedded-host', 'embedded-selection', 'missing', 'symlink'])
def test_linux_setup_refuses_changed_original_identity_and_embedded_payload(tmp_path, change, monkeypatch):
    archive = tmp_path/'amplifier-unified-1.2.3-linux-aarch64.zip'; archive.write_bytes(b'original host archive')
    manifest = {'source': SOURCE, 'version': VERSION, 'target': 'linux-aarch64',
                'build_inputs': {'python': {'version':'fixture-only'}, 'python_support_revision':'c'*40}}
    archive.with_suffix('.manifest.json').write_text(json.dumps(manifest))
    paths, host = linux_setup_original(tmp_path/'setup', archive, manifest,
        embedded_host=b'other archive' if change=='embedded-host' else None,
        embedded_selection={} if change=='embedded-selection' else None)
    value = json.loads(paths['receipt'].read_bytes())
    if change == 'source': value['revision'] = 'd'*40
    elif change == 'target': value['target'] = 'linux-x86_64'
    elif change == 'archive-hash': value['delivery']['sha256'] = 'd'*64
    elif change == 'bootstrap': value['bootstrap'] = {'version':'other'}
    elif change == 'python-source': value['pythonSupportRevision'] = 'd'*40
    elif change == 'installer': paths['installer'].write_bytes(b'replaced')
    elif change == 'header':
        paths['installer'].write_bytes(paths['installer'].read_bytes().replace(b'#!/bin/sh', b'#!/bin/xx', 1))
        value['sha256'] = handoff.sha(paths['installer'])
    elif change == 'missing': paths['installer'].unlink()
    elif change == 'symlink':
        saved=tmp_path/'original.run'; paths['installer'].rename(saved)
        try: paths['installer'].symlink_to(saved)
        except OSError: pytest.skip('This runner cannot create symlinks')
    paths['receipt'].write_text(json.dumps(value))
    monkeypatch.setattr(handoff.subprocess, 'run', lambda *args, **kwargs: pytest.fail('Installer verification must not execute anything'))
    with pytest.raises(ValueError):
        handoff.verify_linux_setup(paths,host=host,manifest=manifest,source=SOURCE,version=VERSION,target='linux-aarch64')


@pytest.mark.parametrize('target', sorted(handoff.DELIVERY_TARGETS))
def test_frozen_artifact_selection_is_target_bound_and_legacy_is_explicit(target):
    expected = 'consumer-frozen-sources-windows' if target.startswith('windows-') else 'consumer-frozen-sources'
    assert handoff.frozen_artifact(target) == expected
    assert handoff.frozen_artifact(target, 'consumer-frozen-sources') == 'consumer-frozen-sources'
    wrong = ['consumer-frozen-sources-linux', 'unrelated', '', ['consumer-frozen-sources', expected]]
    if not target.startswith('windows-'):
        wrong.append('consumer-frozen-sources-windows')
    for name in wrong:
        with pytest.raises(ValueError, match='does not belong'):
            handoff.frozen_artifact(target, name)


def test_selection_rejects_wrong_target_frozen_artifact_before_download(tmp_path):
    value = selected()
    value['hosts'][0]['frozenArtifact'] = 'consumer-frozen-sources-windows'
    with pytest.raises(ValueError, match='does not belong'):
        handoff.selection(json.dumps(value), root=policy(tmp_path), version=VERSION, source=SOURCE)
