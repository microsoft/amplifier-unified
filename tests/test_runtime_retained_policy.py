"""A managed build's temporary lock representation cannot erase checked policy."""
import json
from pathlib import Path

import pytest

from amplifier_web import runtime_environment as environments, runtime_qualification as qualification
from amplifier_web import runtime_source_policy as policy
from test_runtime_ref_identity import ROW, REVISION, normalized_runtime, source  # noqa: F401


@pytest.fixture
def managed_runtime(normalized_runtime, monkeypatch):
    manager, generation, receipt, graph = normalized_runtime
    path = manager.home / 'source-store/builds/fixture/module'
    path.mkdir(parents=True)
    (path.parent / '.amplifier_cache_meta.json').write_text(json.dumps({'buildInput': True}))
    binding = receipt / 'foundation/cache/.source-bindings/fixture.json'
    binding.parent.mkdir(parents=True)
    binding.write_text(json.dumps({'git_url': ROW['url'], 'ref': 'main', 'commit': REVISION}))
    graph[:] = [{'name': ROW['package'], 'version': '1', 'path': str(path),
                 'directUrl': {'url': path.as_uri(), 'dir_info': {'editable': False}},
                 'cacheSource': {'url': ROW['url'], 'ref': REVISION, 'revision': REVISION,
                                 'subdirectory': 'module', 'dirty': False,
                                 'trackedContentSha256': 'f' * 64}}]
    observed = {**ROW, 'current': REVISION, 'cacheManaged': True,
                'provenance': 'installed Foundation cache module'}
    observed['policyOrigin'] = policy.origin({**observed, 'revision': REVISION},
                                            'selected-declaration', manifestSha256='e' * 64)

    async def manifest(_):
        return [observed], environments.manifest_path().read_bytes()

    monkeypatch.setattr(environments, 'update_manifest', manifest)
    return manager, generation, receipt, graph, observed


@pytest.mark.parametrize('temporary_source', ['directory', 'newer-git'])
@pytest.mark.parametrize('ref', ['main', REVISION])
async def test_managed_module_keeps_exact_prior_policy_across_stage_and_freeze(
        managed_runtime, monkeypatch, temporary_source, ref):
    manager, generation, receipt, graph, observed = managed_runtime
    observed['ref'] = ref
    observed['policyOrigin'] = policy.origin({**observed, 'revision': REVISION},
        'selected-declaration' if ref == 'main' else 'tag-reference', originalRef='release')
    manifest = environments.manifest_path()
    manifest.write_bytes(manifest.read_bytes().replace(b'rev="main"', ('rev="' + ref + '"').encode()))
    queries = []

    async def resolve(*args, **kwargs):
        if args[0] == 'git':
            queries.append(args)
            return 'b' * 40 + '\trefs/heads/main'
        if args[1] == 'lock':
            project = Path(args[args.index('--project') + 1])
            value = ({'directory': graph[0]['path']} if temporary_source == 'directory' else
                     {'git': source({'rev': 'b' * 40, 'subdirectory': 'module'}, revision='b' * 40).geturl()})
            (project / 'uv.lock').write_text('version=1\n[[package]]\nname="fixture-component"\n'
                'version="1"\nsource=' + environments.toml_value(value) + '\n')
        return ''

    monkeypatch.setattr('amplifier_web.updates.process', resolve)
    # Another tier changed. Foundation preparation keeps the same clean module
    # even though its temporary lock is a directory or resolved a newer Git tip.
    prepared = await environments.stage(manager, generation,
        [{'kind': 'bundle', 'updateTier': 'other'}], finalize=False)
    checked = json.loads((receipt / 'runtime-sources.json').read_text())[ROW['package']]
    assert checked['ref'] == ref and checked['revision'] == REVISION
    assert checked['policyOrigin'] == observed['policyOrigin']
    final = await qualification.freeze(manager, generation, prepared)
    qualification.verify_recorded(final, receipt)
    saved = json.loads((receipt / 'runtime-sources.json').read_text())[ROW['package']]
    assert saved == checked
    assert not queries  # Existing branch authority is not re-inferred at its moved tip.
    (manager.home / 'updates/active.json').write_text(json.dumps({'current': generation}))
    row = next(row for row in environments.inventory(manager.home) if row.get('package') == ROW['package'])
    assert (row['ref'], row['current'], row['eligible']) == (ref, REVISION, ref == 'main')


@pytest.mark.parametrize('change', ['repository', 'revision', 'subdirectory', 'manifest-ref',
                                  'override', 'ordinary-local', 'no-origin'])
async def test_managed_policy_is_not_invented_or_applied_to_changed_source(managed_runtime, monkeypatch, change):
    manager, generation, receipt, graph, observed = managed_runtime
    if change == 'repository':
        observed['url'] = 'https://example.invalid/fork'
    elif change == 'revision':
        observed['current'] = 'c' * 40
    elif change == 'subdirectory':
        observed['subdirectory'] = 'different'
    elif change == 'manifest-ref':
        path = environments.manifest_path()
        path.write_bytes(path.read_bytes().replace(b'rev="main"', b'rev="fixed"'))
    elif change == 'override':
        observed['override'] = True
    elif change == 'ordinary-local':
        observed.pop('cacheManaged')
    else:
        observed.pop('policyOrigin')
    # A directory lock contributes no Git authority to any of these cases.
    async def resolve(*args, **kwargs):
        if args[1] == 'lock':
            path = Path(args[args.index('--project') + 1]) / 'uv.lock'
            path.write_text('version=1\n[[package]]\nname="fixture-component"\nversion="1"\n'
                            'source={directory=' + json.dumps(graph[0]['path']) + '}\n')
        return ''
    monkeypatch.setattr('amplifier_web.updates.process', resolve)
    await environments.stage(manager, generation, [{'kind': 'bundle', 'updateTier': 'other'}], finalize=False)
    assert ROW['package'] not in json.loads((receipt / 'runtime-sources.json').read_text())


@pytest.mark.parametrize('change', ['repository', 'revision', 'subdirectory', 'dirty'])
async def test_carried_managed_policy_still_requires_exact_final_install(managed_runtime, change):
    manager, generation, receipt, graph, observed = managed_runtime
    prepared = await environments.stage(manager, generation,
        [{'kind': 'bundle', 'updateTier': 'other'}], finalize=False)
    cached = graph[0]['cacheSource']
    if change == 'repository':
        cached['url'] = 'https://example.invalid/fork'
    elif change == 'revision':
        cached['revision'] = 'c' * 40
    elif change == 'subdirectory':
        cached['subdirectory'] = 'different'
    else:
        cached['dirty'] = True
    with pytest.raises(ValueError, match='installed worker differs from its checked source policy'):
        await qualification.freeze(manager, generation, prepared)
    assert not (receipt / 'runtime.lock').exists()


async def test_selected_managed_update_requires_checked_latest(managed_runtime):
    manager, generation, receipt, graph, observed = managed_runtime
    # The controlled resolver returns REVISION, so a separately checked newer
    # commit must fail before carrying an unchanged module's prior policy.
    with pytest.raises(ValueError, match='resolved differently after checking'):
        await environments.stage(manager, generation, [{**observed, 'latest': 'b' * 40}], finalize=False)
    assert not (receipt / 'runtime-sources.json').exists()


async def test_real_managed_build_retains_branch_when_upstream_moves(tmp_path, monkeypatch):
    """Real local Git, shared build, uv installs and immutable freeze; no index."""
    import shutil
    import sys
    from types import SimpleNamespace

    from amplifier_foundation.sources.shared import SharedSourceStore, build_view
    from amplifier_web import updates
    from amplifier_web.runtime_policy_reconciliation import legacy_candidates
    from test_runtime_source_policy_resolver import BACKEND, Diagnostics, git

    uv = shutil.which('uv')
    assert uv, 'The retained policy regression requires the ordinary native uv runner.'
    for name in ('UV_CONFIG_FILE', 'UV_OVERRIDE', 'UV_CONSTRAINT', 'UV_BUILD_CONSTRAINT', 'UV_OFFLINE'):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv('UV_NO_INDEX', '1')
    monkeypatch.setenv('UV_PYTHON_DOWNLOADS', 'never')
    monkeypatch.setenv('UV_CACHE_DIR', str(tmp_path / 'uv-cache'))
    monkeypatch.setenv('PYTHONDONTWRITEBYTECODE', '1')
    home = tmp_path / 'app'
    monkeypatch.setenv('AMPLIFIER_SOURCE_STORE', str(home / 'source-store'))
    repo = tmp_path / 'repo'
    module = repo / 'module'
    module.mkdir(parents=True)
    git(repo, 'init', '-b', 'main')
    git(repo, 'config', 'user.name', 'Fixture')
    git(repo, 'config', 'user.email', 'fixture@example.invalid')
    (module / 'pyproject.toml').write_text('[project]\nname="fixture-component"\nversion="1.0"\n'
        '[build-system]\nrequires=[]\nbuild-backend="backend"\nbackend-path=["."]\n')
    (module / 'backend.py').write_text(BACKEND)
    git(repo, 'add', '.')
    git(repo, 'commit', '-m', 'original')
    revision = git(repo, 'rev-parse', 'HEAD')
    url = repo.as_uri()
    old, new = 'a' * 32, 'b' * 32
    store = SharedSourceStore(home / 'source-store')
    first_receipt = environments.receipt_directory(home, old)
    source = await store.bind(first_receipt / 'foundation/cache', url, 'main', revision, existing=repo)
    build, _ = build_view(source)
    base = tmp_path / 'authored.toml'
    base.write_text('[project]\nname="worker"\nversion="1"\ndependencies=[]\n')
    monkeypatch.setattr(environments, 'manifest_path', lambda: base)
    owned_manifest = ('[project]\nname="worker"\nversion="1"\ndependencies=[' +
                      json.dumps('fixture-component @ ' + (build / 'module').as_uri()) + ']\n').encode()
    manager = SimpleNamespace(home=home, diagnostics=Diagnostics())
    prepared = environments.prepare_project(home, old, content=owned_manifest)
    await updates.process(uv, 'sync', '--project', str(prepared), '--python', sys.executable, timeout=90)
    checked = policy.with_origin({'url': url, 'ref': 'main', 'revision': revision, 'subdirectory': 'module'},
                                 'selected-declaration', manifestSha256='e' * 64)
    (first_receipt / 'runtime-sources.json').write_text(json.dumps({'fixture-component': checked}))
    await qualification.freeze(manager, old, prepared)
    (home / 'updates/active.json').write_text(json.dumps({'current': old}))
    original = {p.name: p.read_bytes() for p in first_receipt.iterdir() if p.is_file()}
    (repo / 'new.txt').write_text('upstream moved\n')
    git(repo, 'add', '.')
    git(repo, 'commit', '-m', 'advance main')
    latest = git(repo, 'rev-parse', 'HEAD')
    assert latest != revision
    prepared = await environments.stage(manager, new, [{'kind': 'bundle', 'updateTier': 'other'}], finalize=False)
    # The temporary Git solve may advance, but ordinary Foundation preparation
    # installs this unselected module from its retained exact shared binding.
    assert environments.locked_sources(prepared)['fixture-component'].fragment == latest
    second_receipt = environments.receipt_directory(home, new)
    assert json.loads((second_receipt / 'runtime-sources.json').read_text())['fixture-component'] == checked
    await store.bind(second_receipt / 'foundation/cache', url, 'main', revision)
    (prepared / 'pyproject.toml').write_bytes(owned_manifest)
    await updates.process(uv, 'sync', '--project', str(prepared), '--python', sys.executable, timeout=90)
    graph = qualification.installed_graph(prepared)
    assert graph[0]['cacheSource']['revision'] == revision and not graph[0]['cacheSource']['dirty']
    final = await qualification.freeze(manager, new, prepared)
    qualification.verify_recorded(final, second_receipt)
    assert json.loads((second_receipt / 'runtime-sources.json').read_text())['fixture-component'] == checked
    (home / 'updates/active.json').write_text(json.dumps({'current': new}))
    rows = environments.inventory(home)
    row = next(r for r in rows if r.get('package') == 'fixture-component')
    assert (row['ref'], row['current'], row['eligible']) == ('main', revision, True)
    assert 'fixture-component' not in legacy_candidates(rows)
    assert original == {p.name: p.read_bytes() for p in first_receipt.iterdir() if p.is_file()}
