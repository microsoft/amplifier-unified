"""Registry Core updates retain exact candidate versions and wheel-only policy."""
import copy
import hashlib
import json
import os
from pathlib import Path
import subprocess
from types import SimpleNamespace
import tomllib
import threading
from unittest.mock import AsyncMock

import pytest

from amplifier_web import runtime_environment as environments, runtime_registry_updates as registry
from amplifier_web import runtime_qualification as qualification
from amplifier_web.updates import UpdateManager
from amplifier_web.service import AppService
from test_service import Runtime


BASE = b'''[project]
name="amplifier-web-runtime"
version="1"
dependencies=["amplifier-core>=2.0.2"]
[tool.uv]
no-build-package=["amplifier-core"]
[[tool.uv.index]]
url="https://pypi.org/simple"
default=true
'''


def lock(version='2.0.2', source=None):
    return ('version=1\n[[package]]\nname="amplifier-core"\nversion=' + json.dumps(version) +
            '\nsource=' + environments.toml_value(source or {'registry': registry.INDEX}) + '\n')


@pytest.fixture
def worker(tmp_path, monkeypatch):
    manifest = tmp_path / 'manifest.toml'
    manifest.write_bytes(BASE)
    monkeypatch.setattr(environments, 'manifest_path', lambda: manifest)
    home = tmp_path / 'app'
    generation = 'a' * 32
    receipt = environments.receipt_directory(home, generation)
    receipt.mkdir(parents=True)
    for name in ('runtime-base.toml', 'runtime.toml'):
        (receipt / name).write_bytes(BASE)
    (receipt / 'runtime.lock').write_text(lock())
    (home / 'updates/active.json').write_text(json.dumps({'current': generation}))
    project = environments.prepare_project(home, generation)
    graph = [{'name': 'amplifier-core', 'version': '2.0.2'}]
    (receipt / 'runtime-installed.json').write_text(json.dumps(graph))
    monkeypatch.setattr(qualification, 'installed_graph', lambda _: copy.deepcopy(graph))
    return SimpleNamespace(home=home, generation=generation, receipt=receipt, project=project,
                           graph=graph, manifest=manifest)


def core(worker):
    return next(row for row in environments.inventory(worker.home) if row.get('package') == registry.CORE)


def test_app_managed_registry_core_is_eligible_in_included_inventory(worker):
    from amplifier_web.update_sequence import classify
    row = core(worker)
    assert row['eligible'] and row['status'] == 'not_checked'
    assert row['registryManaged'] and row['registry'] == registry.INDEX
    assert row['current'] == '2.0.2' and not row.get('override')
    assert classify(worker.home, [row])[0]['updateTier'] == 'included'


@pytest.fixture
def offline_core(worker, tmp_path):
    # The actual Windows uv find-links shape has no local lock hash or PEP610
    # direct URL. Authority must come from the previous official lock instead.
    folder = tmp_path / 'wheelhouse'; folder.mkdir()
    filename = 'amplifier_core-2.0.2-cp311-abi3-win_amd64.whl'
    artifact = folder / filename
    artifact.write_bytes(b'fixture for exact original official Core wheel bytes')
    digest = hashlib.sha256(artifact.read_bytes()).hexdigest()
    url = 'https://files.pythonhosted.org/packages/original/' + filename
    original = lock() + 'wheels = ' + environments.toml_value([
        {'url': url, 'hash': 'sha256:' + digest}]) + '\n'
    (worker.receipt / 'runtime.lock').write_text(original)
    (worker.project / 'uv.lock').write_text(original)
    row = core(worker)
    policy = registry.prepare_manifest(BASE, [row], [])[1]
    local = lock(source={'registry': str(folder)}) + 'wheels = ' + environments.toml_value([
        {'path': str(artifact)}]) + '\n'
    return SimpleNamespace(folder=folder, artifact=artifact, original=original, local=local,
                           policy=policy, row=row, digest=digest)


def test_offline_candidate_carries_prior_official_identity_and_revalidates_bytes(worker, offline_core):
    policy = offline_core.policy[registry.CORE]
    assert policy['registry'] == registry.INDEX and policy['version'] == '2.0.2'
    assert policy['officialArtifacts'] == [{'filename': offline_core.artifact.name,
        'sha256': offline_core.digest, 'url': 'https://files.pythonhosted.org/packages/original/' + offline_core.artifact.name}]
    (worker.project / 'uv.lock').write_text(offline_core.local)
    registry.verify_candidate(worker.project, offline_core.policy, graph=worker.graph)
    # The candidate's missing hash cannot create its own authority.
    with pytest.raises(ValueError, match='resolved Core wheel'):
        registry.verify_candidate(worker.project, {registry.CORE: {'version': '2.0.2', 'registry': registry.INDEX}})
    offline_core.artifact.write_bytes(b'same name/version but modified after locking')
    with pytest.raises(ValueError, match='resolved Core wheel'):
        registry.verify_candidate(worker.project, offline_core.policy, graph=worker.graph)


@pytest.mark.parametrize('change', ['other-file', 'outside-directory', 'relative-path', 'sdist', 'untrusted-hash',
                                   'foreign-url', 'wrong-version'])
def test_local_registry_substitution_never_qualifies(worker, offline_core, tmp_path, change):
    data = tomllib.loads(offline_core.local)
    row = data['package'][0]
    policy = copy.deepcopy(offline_core.policy)
    if change == 'other-file':
        other = offline_core.folder / 'amplifier_core-2.0.2-py3-none-any.whl'
        other.write_bytes(offline_core.artifact.read_bytes())
        row['wheels'][0]['path'] = str(other)
    elif change == 'outside-directory':
        outside = tmp_path / offline_core.artifact.name
        outside.write_bytes(offline_core.artifact.read_bytes())
        row['wheels'][0]['path'] = str(outside)
    elif change == 'relative-path':
        row['wheels'][0]['path'] = offline_core.artifact.name
    elif change == 'sdist':
        row['sdist'] = {'path': 'core.tar.gz'}
    elif change == 'untrusted-hash':
        policy[registry.CORE]['officialArtifacts'][0]['sha256'] = '0' * 64
    elif change == 'foreign-url':
        policy[registry.CORE]['officialArtifacts'][0]['url'] = 'https://other.invalid/' + offline_core.artifact.name
    elif change == 'wrong-version':
        policy[registry.CORE]['version'] = '2.0.3'
    (worker.project / 'uv.lock').write_text('\n'.join(json.dumps(k) + '=' + environments.toml_value(v) for k, v in data.items()))
    with pytest.raises(ValueError):
        registry.verify_candidate(worker.project, policy)


def test_official_local_wheel_accepts_directory_alias_and_rejects_changed_target(worker, offline_core, tmp_path):
    # Real symlink ancestors model macOS /var -> /private/var. Windows uses a
    # directory junction, which does not require a symlink privilege grant.
    alias = tmp_path / 'directory-alias'
    if os.name == 'nt':
        subprocess.run(['cmd', '/c', 'mklink', '/J', str(alias), str(offline_core.folder)],
                       check=True, capture_output=True)
    else:
        alias.symlink_to(offline_core.folder, target_is_directory=True)
    data = tomllib.loads(offline_core.local)
    row = data['package'][0]
    row['source']['registry'] = str(alias)
    row['wheels'][0]['path'] = str(alias / offline_core.artifact.name)
    (worker.project / 'uv.lock').write_text('\n'.join(json.dumps(k) + '=' + environments.toml_value(v) for k, v in data.items()))
    registry.verify_candidate(worker.project, offline_core.policy, graph=worker.graph)
    # Mixed canonical/alias spellings still designate the same wheelhouse.
    row['wheels'][0]['path'] = str(offline_core.artifact)
    (worker.project / 'uv.lock').write_text('\n'.join(json.dumps(k) + '=' + environments.toml_value(v) for k, v in data.items()))
    registry.verify_candidate(worker.project, offline_core.policy, graph=worker.graph)
    offline_core.artifact.write_bytes(b'changed alias target bytes')
    with pytest.raises(ValueError, match='resolved Core wheel'):
        registry.verify_candidate(worker.project, offline_core.policy, graph=worker.graph)


@pytest.mark.parametrize('source', ['editable', 'git', 'archive'])
def test_offline_installed_projection_still_rejects_direct_substitution(worker, offline_core, source):
    (worker.project / 'uv.lock').write_text(offline_core.local)
    record = copy.deepcopy(worker.graph[0])
    record['directUrl'] = {'url': offline_core.artifact.as_uri(),
        {'editable': 'dir_info', 'git': 'vcs_info', 'archive': 'archive_info'}[source]: {}}
    with pytest.raises(ValueError, match='installed Core wheel'):
        registry.verify_candidate(worker.project, offline_core.policy, graph=[record])


def test_candidate_local_lock_cannot_supply_official_authority(worker, offline_core):
    (worker.project / 'uv.lock').write_text(offline_core.local)
    (worker.receipt / 'runtime.lock').write_text(offline_core.local)
    # Even putting a URL/hash in the candidate's local source is not a prior
    # accepted official registry record.
    with (worker.project / 'uv.lock').open('a') as stream:
        stream.write('claimed-official-hash = ' + json.dumps(offline_core.digest) + '\n')
    assert registry.managed_source(worker.project, worker.receipt, BASE, worker.graph, BASE) is None


def test_newer_local_version_cannot_borrow_previous_official_hash(worker, offline_core):
    chosen = {**offline_core.row, 'latest': '2.0.3', 'status': 'update'}
    policy = registry.prepare_manifest(BASE, [offline_core.row], [chosen])[1]
    assert 'officialArtifacts' not in policy[registry.CORE]
    (worker.project / 'uv.lock').write_text(offline_core.local.replace('version="2.0.2"', 'version="2.0.3"'))
    with pytest.raises(ValueError, match='resolved Core wheel'):
        registry.verify_candidate(worker.project, policy)


async def test_offline_stage_freeze_inventory_and_next_generation_keep_official_origin(worker, offline_core, monkeypatch):
    async def resolver(*args, **kwargs):
        project = Path(args[args.index('--project') + 1])
        (project / 'uv.lock').write_text(offline_core.local)
        return ''
    monkeypatch.setattr('amplifier_web.updates.process', resolver)
    monkeypatch.setattr(environments.shutil, 'which', lambda _: '/fixture/uv')
    class Diagnostics:
        async def run(self, name, fn, *args, **kwargs): return await fn(*args, **kwargs)
        def record(self, *args, **kwargs): pass
    manager = SimpleNamespace(home=worker.home, diagnostics=Diagnostics())
    generation = 'e' * 32
    receipt = environments.receipt_directory(worker.home, generation); receipt.mkdir()
    before = {p.name: p.read_bytes() for p in worker.receipt.iterdir()}
    project = await environments.stage(manager, generation, [{'kind': 'bundle', 'updateTier': 'other'}], finalize=False)
    assert json.loads((receipt / registry.RECEIPT).read_text()) == offline_core.policy
    final = await qualification.freeze(manager, generation, project)
    qualification.verify_recorded(final, receipt)
    (worker.home / 'updates/active.json').write_text(json.dumps({'current': generation}))
    current = core(worker)
    assert current['registryManaged'] and current['registry'] == registry.INDEX
    assert current['provenance'] == 'app-managed PyPI wheel'
    assert current['officialArtifacts'] == offline_core.row['officialArtifacts']
    assert registry.prepare_manifest(BASE, [current], [])[1] == offline_core.policy
    assert before == {p.name: p.read_bytes() for p in worker.receipt.iterdir()}


async def test_offline_tampering_after_stage_is_rejected_before_freeze(worker, offline_core, monkeypatch):
    receipt = environments.receipt_directory(worker.home, 'f' * 32); receipt.mkdir()
    project = environments.prepare_project(worker.home, 'f' * 32)
    (project / 'uv.lock').write_text(offline_core.local)
    (receipt / registry.RECEIPT).write_text(json.dumps(offline_core.policy))
    registry.verify_candidate(project, offline_core.policy)
    offline_core.artifact.write_bytes(b'changed between lock and sync')
    manager = SimpleNamespace(home=worker.home)
    with pytest.raises(ValueError, match='resolved Core wheel'):
        await qualification.freeze(manager, 'f' * 32, project)
    assert not (receipt / 'runtime.lock').exists() and not (receipt / 'runtime-installed.json').exists()


async def test_offline_inventory_hashes_off_event_loop(worker, offline_core, monkeypatch):
    (worker.project / 'uv.lock').write_text(offline_core.local)
    (worker.receipt / 'runtime.lock').write_text(offline_core.local)
    (worker.receipt / registry.RECEIPT).write_text(json.dumps(offline_core.policy))
    loop_thread = threading.get_ident()
    original = hashlib.file_digest
    hashed = []
    def digest(stream, algorithm):
        assert threading.get_ident() != loop_thread
        hashed.append(Path(stream.name))
        return original(stream, algorithm)
    monkeypatch.setattr(registry.hashlib, 'file_digest', digest)
    rows = await environments.update_inventory(worker.home)
    assert hashed == [offline_core.artifact]
    current = next(row for row in rows if row.get('package') == registry.CORE)
    assert current['registryManaged'] and current['officialArtifacts'] == offline_core.row['officialArtifacts']


@pytest.mark.parametrize('change', ['fixed', 'upper-bound', 'override', 'constraint', 'git', 'local',
    'extra-pin', 'optional-pin', 'custom-index', 'installed-version', 'recorded-version', 'lock-version', 'lock-git', 'project-edit'])
def test_explicit_or_unexplained_core_policy_is_not_reclassified(worker, change):
    if change in {'fixed', 'upper-bound'}:
        replacement = b'amplifier-core==2.0.2' if change == 'fixed' else b'amplifier-core>=2.0.2,<3'
        (worker.receipt / 'runtime-base.toml').write_bytes(BASE.replace(b'amplifier-core>=2.0.2', replacement))
    elif change in {'override', 'constraint'}:
        policy = BASE.replace(b'[tool.uv]\n', ('[tool.uv]\n' + change + '-dependencies=["amplifier-core==2.0.2"]\n').encode())
        (worker.receipt / 'runtime-base.toml').write_bytes(policy)
    elif change in {'extra-pin', 'optional-pin'}:
        table = 'dependency-groups' if change == 'extra-pin' else 'project.optional-dependencies'
        (worker.receipt / 'runtime-base.toml').write_bytes(BASE + ('\n[' + table + ']\ncustom=["amplifier-core==2.0.2"]\n').encode())
    elif change == 'custom-index':
        (worker.project / 'uv.lock').write_text(lock(source={'registry': 'https://custom.invalid/simple'}))
    elif change == 'installed-version':
        worker.graph[0]['version'] = '2.0.3'
    elif change == 'recorded-version':
        (worker.receipt / 'runtime-installed.json').write_text('[{"name":"amplifier-core","version":"1.0.0"}]')
    elif change == 'lock-version':
        (worker.project / 'uv.lock').write_text(lock('2.0.3'))
    elif change == 'lock-git':
        (worker.project / 'uv.lock').write_text(lock(source={'git': 'https://example.invalid/core?rev=main#' + 'b'*40}))
    elif change == 'project-edit':
        (worker.project / 'pyproject.toml').write_bytes(BASE.replace(b'amplifier-core>=2.0.2', b'amplifier-core==2.0.2'))
    elif change == 'git':
        worker.graph[0]['directUrl'] = {'url': 'https://example.invalid/core', 'vcs_info': {'vcs': 'git', 'requested_revision': 'b'*40, 'commit_id': 'b'*40}}
    else:
        worker.graph[0]['directUrl'] = {'url': 'file:///private/core', 'dir_info': {'editable': True}}
    row = core(worker)
    assert not row.get('registryManaged')
    assert not row['eligible']
    if row.get('override'):
        with pytest.raises(environments.ProtectedRuntimeSource):
            environments.augmented_manifest(BASE, [row])


@pytest.mark.parametrize('latest,status', [('2.0.3', 'update'), ('2.0.2', 'current'), ('2.0.1', 'failed'), ('2.1.0rc1', 'failed')])
async def test_registry_check_uses_latest_without_downgrading(worker, monkeypatch, latest, status):
    row = core(worker)
    loader = AsyncMock(return_value=latest)
    monkeypatch.setattr('amplifier_web.app_component_graph.index_latest', loader)
    if status == 'failed':
        with pytest.raises(ValueError):
            await registry.check(row)
    else:
        await registry.check(row)
        assert row['latest'] == latest and row['status'] == status
    loader.assert_awaited_once_with('amplifier-core')


async def test_manager_check_uses_cached_registry_route_and_reports_failure(worker, monkeypatch):
    service = AppService(worker.home, Runtime(), workspace=worker.home.parent)
    manager = UpdateManager(service)
    service.update_manager = manager
    row = core(worker)
    row['updateTier'] = 'included'
    # The real inventory stamps every row with the checked app selection.
    from amplifier_web.update_sequence import app_selection
    row['appSelection'] = app_selection(manager.home)['witness']
    monkeypatch.setattr(manager, 'inventory_sources', AsyncMock(side_effect=lambda **kwargs: [dict(row)]))
    index = AsyncMock(return_value='2.0.3')
    monkeypatch.setattr(manager.check_cache, 'index', index)
    monkeypatch.setattr('amplifier_web.update_checks.git_revision', AsyncMock(side_effect=AssertionError('Core is not a Git lookup')))
    try:
        await manager.check(tier='included')
        checked = next(item for item in manager.inventory if item.get('package') == registry.CORE)
        assert checked['status'] == 'update' and checked['latest'] == '2.0.3'
        index.assert_awaited_once_with(registry.CORE)
        # A unique marker: saved release notes are part of this state and can
        # contain ordinary words such as "private failure".
        index.side_effect = ValueError('MARKER-registry-error-7c1e')
        await manager.check(tier='included')
        assert manager.inventory[0]['status'] == 'check_failed'
        assert service.state['updates']['phase'] == 'error'
        assert 'MARKER-registry-error-7c1e' not in json.dumps(service.state['updates'])
    finally:
        await service.close()


async def stage_fixture(worker, monkeypatch, *, chosen=True, resolved='2.0.3', drift=None):
    row = core(worker)
    selected = {**row, 'latest': '2.0.3', 'status': 'update', 'updateTier': 'included'}
    if drift:
        selected.update(drift)
    commands = []
    async def resolver(*args, **kwargs):
        commands.append(args)
        project = Path(args[args.index('--project') + 1])
        (project / 'uv.lock').write_text(lock(resolved))
        return ''
    monkeypatch.setattr('amplifier_web.updates.process', resolver)
    monkeypatch.setattr(environments.shutil, 'which', lambda _: '/fixture/uv')
    class Diagnostics:
        async def run(self, name, fn, *args, **kwargs):
            return await fn(*args, **kwargs)
        def record(self, *args, **kwargs):
            pass
    manager = SimpleNamespace(home=worker.home, diagnostics=Diagnostics())
    generation = 'b'*32
    receipt = environments.receipt_directory(worker.home, generation)
    receipt.mkdir(parents=True)
    before = {path.name: path.read_bytes() for path in worker.receipt.iterdir()}
    candidates = [selected] if chosen else [{'kind': 'bundle', 'updateTier': 'other'}]
    project = await environments.stage(manager, generation, candidates, finalize=False)
    assert before == {path.name: path.read_bytes() for path in worker.receipt.iterdir()}
    return manager, generation, receipt, project, commands


async def test_stage_pins_exact_checked_core_wheel_and_keeps_no_build(worker, monkeypatch):
    _, _, receipt, project, commands = await stage_fixture(worker, monkeypatch)
    data = tomllib.loads((project / 'pyproject.toml').read_text())
    assert data['tool']['uv']['no-build-package'] == ['amplifier-core']
    assert data['tool']['uv']['override-dependencies'] == ['amplifier-core==2.0.3']
    assert json.loads((receipt / registry.RECEIPT).read_text()) == {registry.CORE: {'version': '2.0.3', 'registry': registry.INDEX}}
    assert commands[0].count('--upgrade-package') == 1
    assert not json.loads((receipt / 'runtime-sources.json').read_text())


async def test_other_tier_retains_existing_registry_version(worker, monkeypatch):
    _, _, receipt, project, commands = await stage_fixture(worker, monkeypatch, chosen=False, resolved='2.0.2')
    assert 'amplifier-core==2.0.2' in (project / 'pyproject.toml').read_text()
    assert '--upgrade-package' not in commands[0]
    assert json.loads((receipt / registry.RECEIPT).read_text())[registry.CORE]['version'] == '2.0.2'


@pytest.mark.parametrize('drift', [{'current': '1.0.0'}, {'registry': 'https://custom.invalid/simple'}, {'minimumVersion': '1.0.0'}])
async def test_staging_rechecks_core_policy_before_resolution(worker, monkeypatch, drift):
    with pytest.raises(ValueError, match='changed since checking'):
        await stage_fixture(worker, monkeypatch, drift=drift)


async def test_resolver_moving_after_check_cannot_qualify(worker, monkeypatch):
    with pytest.raises(ValueError, match='resolved Core wheel'):
        await stage_fixture(worker, monkeypatch, resolved='2.0.4')
    receipt = environments.receipt_directory(worker.home, 'b'*32)
    assert not (receipt / 'runtime.lock').exists()
    assert not (receipt / registry.RECEIPT).exists()


@pytest.mark.parametrize('substitution', ['version', 'local', 'git'])
async def test_dynamic_installer_cannot_replace_checked_core_before_freeze(worker, monkeypatch, substitution):
    manager, generation, receipt, project, _ = await stage_fixture(worker, monkeypatch)
    worker.graph[0]['version'] = '2.0.3'
    if substitution == 'version':
        worker.graph[0]['version'] = '2.0.4'
    elif substitution == 'local':
        worker.graph[0]['directUrl'] = {'url': 'file:///private/core', 'dir_info': {}}
    else:
        worker.graph[0]['directUrl'] = {'url': 'https://example.invalid/core', 'vcs_info': {'vcs': 'git', 'commit_id': 'd'*40}}
    with pytest.raises(ValueError, match='installed Core wheel'):
        await qualification.freeze(manager, generation, project)
    assert not (receipt / 'runtime.lock').exists()
    assert not (receipt / 'runtime-installed.json').exists()


async def test_qualified_registry_generation_retains_future_update_policy_and_exact_revalidation(worker, monkeypatch):
    manager, generation, receipt, project, commands = await stage_fixture(worker, monkeypatch)
    worker.graph[0]['version'] = '2.0.3'
    final = await qualification.freeze(manager, generation, project)
    qualification.verify_recorded(final, receipt)
    (worker.home / 'updates/active.json').write_text(json.dumps({'current': generation}))
    current = core(worker)
    assert current['eligible'] and current['registryManaged'] and current['current'] == '2.0.3'
    assert registry.open_policy((receipt / 'runtime-base.toml').read_bytes()) == '2.0.2'
    before = {path.name: path.read_bytes() for path in receipt.iterdir()}
    commands.clear()
    restored = await environments.stage(manager, generation, [{**current, 'status': 'update', 'latest': '2.0.4'}])
    assert restored == final and '--locked' in commands[0] and '--upgrade-package' not in commands[0]
    assert before == {path.name: path.read_bytes() for path in receipt.iterdir()}


async def test_a_newer_installed_core_is_not_offered_a_downgrade(worker, monkeypatch):
    row = {**core(worker), 'current': '2.1.0'}
    monkeypatch.setattr('amplifier_web.app_component_graph.index_latest', AsyncMock(return_value='2.0.3'))
    await registry.check(row)
    assert row['status'] == 'current'


@pytest.mark.parametrize('setting', [
    'extra-index-url=["https://custom.invalid/simple"]',
    'index-url="https://custom.invalid/simple"',
    'find-links=["https://custom.invalid/wheels"]',
    'no-index=true',
    'index-strategy="unsafe-best-match"',
])
async def test_matching_recorded_alternate_resolver_policy_stays_protected(worker, monkeypatch, setting):
    # Core currently came from PyPI; a configured alternative still owns future resolution.
    policy = BASE.replace(b'[tool.uv]\n', ('[tool.uv]\n' + setting + '\n').encode())
    worker.manifest.write_bytes(policy)
    (worker.project / 'pyproject.toml').write_bytes(policy)
    for name in ('runtime-base.toml', 'runtime.toml'):
        (worker.receipt / name).write_bytes(policy)
    assert registry.open_policy(policy) is None
    row = core(worker)
    assert not row.get('registryManaged') and not row['eligible']
    before = {path.name: path.read_bytes() for path in worker.receipt.iterdir()}
    with pytest.raises(environments.ProtectedRuntimeSource):
        await stage_fixture(worker, monkeypatch)
    assert before == {path.name: path.read_bytes() for path in worker.receipt.iterdir()}
    assert (worker.project / 'pyproject.toml').read_bytes() == policy


@pytest.mark.parametrize('linked', [False, True])
async def test_separate_uv_config_stays_protected(worker, monkeypatch, linked):
    path = worker.project / 'uv.toml'
    if linked:
        path.symlink_to(worker.home / 'user-owned-uv.toml')
    else:
        path.write_text('extra-index-url=["https://custom.invalid/simple"]\n')
    row = core(worker)
    assert not row.get('registryManaged') and not row['eligible']
    with pytest.raises(environments.ProtectedRuntimeSource):
        await stage_fixture(worker, monkeypatch)
    assert path.is_symlink() if linked else path.read_text().startswith('extra-index-url')
